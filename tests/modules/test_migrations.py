"""Tests for modules.migrations."""

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.migrations import MIGRATIONS_DIR, apply_migrations, split_statements


class TestSplitStatements:
    def test_drops_comment_lines_and_splits(self):
        sql = (
            "-- Migration 099; a comment with a semicolon\n"
            "ALTER TABLE t\n  ADD COLUMN IF NOT EXISTS a INT;\n\n"
            "CREATE TABLE IF NOT EXISTS u (id INT);\n"
        )
        assert split_statements(sql) == [
            "ALTER TABLE t\n  ADD COLUMN IF NOT EXISTS a INT",
            "CREATE TABLE IF NOT EXISTS u (id INT)",
        ]

    def test_comment_only_file_has_no_statements(self):
        assert split_statements("-- nothing here\n") == []


class TestApplyMigrations:
    async def test_runs_files_in_order(self, tmp_path):
        (tmp_path / "002_b.sql").write_text("SELECT 2;")
        (tmp_path / "001_a.sql").write_text("SELECT 1;\nSELECT 11;")
        db = MagicMock()
        db.execute_query_to_database = AsyncMock()
        failures = await apply_migrations(db, MagicMock(), tmp_path)
        ran = [c.args[0] for c in db.execute_query_to_database.call_args_list]
        assert ran == ["SELECT 1", "SELECT 11", "SELECT 2"]
        assert failures == 0

    async def test_failure_is_logged_and_the_rest_still_run(self, tmp_path):
        (tmp_path / "001_a.sql").write_text("BAD;")
        (tmp_path / "002_b.sql").write_text("GOOD;")
        db = MagicMock()
        db.execute_query_to_database = AsyncMock(
            side_effect=[RuntimeError("denied"), None]
        )
        log = MagicMock()
        failures = await apply_migrations(db, log, tmp_path)
        assert failures == 1
        assert db.execute_query_to_database.await_count == 2
        msg, level = log.call_args_list[0].args
        assert level == "ERROR" and "001_a.sql" in msg and "denied" in msg


# Every file is replayed on every start, so each statement must be a no-op
# the second time. Anything else needs a real migration-tracking table first.
def is_guarded_set_update(statement):
    """A data fix that appends a value to a SET column is safe to replay only
    when it skips rows that already hold the value."""
    match = re.fullmatch(
        r"UPDATE \S+\s+SET (\w+) = CONCAT_WS\(',', NULLIF\(\1, ''\), '(\w+)'\)\s+"
        r"WHERE .*FIND_IN_SET\('\2', \1\) = 0",
        statement,
        re.I | re.S,
    )
    return match is not None


def is_empty_table_seed(statement):
    """A first row for a table that has none; a replay finds the row."""
    match = re.fullmatch(
        r"INSERT INTO (\w+) \([^)]*\)\s+SELECT [^()]+ FROM DUAL\s+"
        r"WHERE NOT EXISTS \(SELECT 1 FROM \1\)",
        statement,
        re.I,
    )
    return match is not None


def is_known_modify(clause, known_columns):
    """MODIFY COLUMN is re-runnable only when an earlier migration already
    created that column; modifying an unknown column errors on replay."""
    match = re.match(r"MODIFY COLUMN\s+`?(\w+)`?\b", clause, re.I)
    return bool(match and match.group(1) in known_columns)


def is_retired_drop(clause, added_columns):
    """DROP COLUMN IF EXISTS is a no-op on replay, but only while no migration
    adds that column back: otherwise every start re-adds and drops it."""
    match = re.fullmatch(r"DROP COLUMN IF EXISTS\s+`?(\w+)`?", clause, re.I)
    return bool(match and match.group(1) not in added_columns)


def is_rerunnable(statement, known_columns=frozenset(), added_columns=frozenset()):
    if re.match(r"^CREATE OR REPLACE VIEW\b", statement, re.I):
        return True
    if re.match(r"^CREATE TABLE IF NOT EXISTS\b", statement, re.I):
        return True
    if re.match(r"^INSERT IGNORE INTO\b", statement, re.I):
        # A seed: the primary key makes a replay a no-op, and it must not
        # overwrite a row the owner has since activated or edited.
        return True
    if is_guarded_set_update(statement) or is_empty_table_seed(statement):
        return True
    match = re.fullmatch(r"ALTER TABLE \S+\s+(.+)", statement, re.I | re.S)
    if not match:
        return False
    text = match.group(1)
    clauses = []
    start = depth = index = 0
    quote = None
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in "'\"`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
        elif char == "," and depth == 0:
            clauses.append(text[start:index].strip())
            start = index + 1
        index += 1
    if quote or depth:
        return False
    clauses.append(text[start:].strip())
    return all(
        re.match(r"ADD COLUMN IF NOT EXISTS\b", clause, re.I)
        or is_known_modify(clause, known_columns)
        or is_retired_drop(clause, added_columns)
        for clause in clauses
    )


def known_columns_before(name=None):
    """Columns that AN ORDERED replay has already created before file `name`
    (every file when `name` is None)."""
    known = set()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if name is not None and path.name >= name:
            break
        for statement in split_statements(path.read_text()):
            known.update(
                re.findall(r"ADD COLUMN IF NOT EXISTS\s+`?(\w+)`?", statement, re.I)
            )
            if re.match(r"CREATE TABLE IF NOT EXISTS\b", statement, re.I):
                known.update(re.findall(r"^\s+`?(\w+)`?\s+\w", statement, re.M))
    return frozenset(known)


@pytest.mark.parametrize(
    "path", sorted(MIGRATIONS_DIR.glob("*.sql")), ids=lambda p: p.name
)
def test_every_migration_is_rerunnable(path):
    known = known_columns_before(path.name)
    added = known_columns_before()
    for statement in split_statements(path.read_text()):
        assert is_rerunnable(statement, known, added), (
            f"{path.name} has a statement that is not safe to replay on every "
            f"start:\n{statement}"
        )


def test_one_migration_alone_sets_the_type_of_a_column():
    """Every file runs again on each start: two MODIFYs of one column with
    different types would change it back and forth, and drop the values that
    only the later type has."""
    types = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        for statement in split_statements(path.read_text()):
            table = re.match(r"ALTER TABLE (?:\w+\.)?(\w+)", statement, re.I)
            for column, definition in re.findall(
                r"MODIFY COLUMN\s+(\w+)\s+([^;]+?)(?=,\s*\n|$)", statement, re.I
            ):
                types.setdefault((table.group(1), column), set()).add(
                    " ".join(definition.split())
                )
    assert types
    assert {key: found for key, found in types.items() if len(found) > 1} == {}


@pytest.mark.parametrize(
    "definition",
    [
        "areas SET('leiria','marinha') NOT NULL DEFAULT 'leiria,marinha'",
        "mode ENUM('on','off') DEFAULT 'off'",
        "label VARCHAR(64) DEFAULT 'a,b'",
        "label VARCHAR(64) DEFAULT 'can''t, split'",
        r"label VARCHAR(64) DEFAULT 'can\'t, split'",
        "`column,with,commas` INT DEFAULT 0",
    ],
)
def test_rerunnable_accepts_commas_inside_column_definitions(definition):
    sql = (
        f"ALTER TABLE t ADD COLUMN IF NOT EXISTS {definition},\n"
        "ADD COLUMN IF NOT EXISTS settings_at DATETIME(6) NULL"
    )
    assert is_rerunnable(sql)


def test_rerunnable_accepts_dropping_a_retired_column():
    sql = "ALTER TABLE t DROP COLUMN IF EXISTS old_a, DROP COLUMN IF EXISTS `old_b`"
    assert is_rerunnable(sql)
    # still added by some migration: dropping it would churn on every start
    assert not is_rerunnable(sql, added_columns=frozenset({"old_a"}))
    assert not is_rerunnable("ALTER TABLE t DROP COLUMN old_a")


def test_rerunnable_accepts_a_guarded_set_append():
    assert is_rerunnable(
        "UPDATE db.t SET collecting = CONCAT_WS(',', NULLIF(collecting, ''), 'shiny')\n"
        "WHERE on = 1 AND FIND_IN_SET('shiny', collecting) = 0"
    )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE db.t SET collecting = CONCAT_WS(',', NULLIF(collecting, ''), 'shiny') WHERE on = 1",
        "UPDATE db.t SET n = n + 1 WHERE FIND_IN_SET('shiny', collecting) = 0",
        "DELETE FROM db.t WHERE FIND_IN_SET('shiny', collecting) = 0",
        "INSERT INTO t (a) SELECT 0 FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM u)",
    ],
)
def test_rerunnable_rejects_unguarded_updates(statement):
    assert not is_rerunnable(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE t ADD COLUMN a INT",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT, DROP COLUMN b",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT, ADD COLUMN b INT",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT, MODIFY COLUMN b INT",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT,",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a SET('a','b'",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT)",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS a VARCHAR(64) DEFAULT 'unclosed",
        "CREATE TABLE t (id INT)",
        "DROP TABLE t",
    ],
)
def test_rerunnable_rejects_unsafe_or_unbalanced_statements(statement):
    assert not is_rerunnable(statement)
