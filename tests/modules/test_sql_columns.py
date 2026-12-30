"""The SQL in the bot names only tables and columns that the migrations create.

A static check, no server: the test suite mocks the database, so a column that
exists only in production (or nowhere) passed every test (the `event` table,
2026-12). It reads the string literals of main.py, modules/ and cogs/.

Limits: a statement that also reads another program's table is checked only for
its `alias.column` references; SQL glued together from variables is not seen.
"""

import ast
import re
from pathlib import Path

from modules.migrations import MIGRATIONS_DIR, split_statements

REPO = Path(__file__).resolve().parents[2]

# Tables this repository does not create: the scanner's, Poracle's and the
# site's. A new name here must really belong to one of those.
EXTERNAL_TABLES = {
    # Golbat, Dragonite
    "account",
    "gym",
    "pokemon",
    "pokemon_area_stats",
    "pokemon_shiny_stats",
    "pokemon_stats",
    "pokestop",
    "raid_stats",
    "quest_pause_history",
    "area",
    "route",
    "spawnpoint",
    "station",
    # Poracle
    "humans",
    "monsters",
    "profiles",
    # PoGoLeiria site (the migrations only add columns to trade_player)
    "collection_entry",
    "page_view",
    "trade_entry",
    "trade_player",
    "webstats_access",
    # MariaDB
    "columns",
}

# Columns the code uses and the migrations lack. Delete an entry when fixed.
KNOWN_GAPS = {
    # DB-02: 010 and 013 create these tables without costume_id.
    ("trade_notice", "costume_id"),
    ("trade_dm_notice", "costume_id"),
}

_KEYWORDS = set("""
    all and as asc between binary by case char collate convert cross current_date
    current_timestamp date datetime day default delete desc distinct div dual
    duplicate else end exists false for from group having hour if ignore in inner
    insert interval into is join key left like limit lock microsecond minute mod
    month not null offset on or order outer over partition recursive replace right
    second select separator set share signed skip locked unsigned then true union
    update using utc_timestamp values when where window with xor year week
    """.split())
_SQL_START = re.compile(r"^\s*\(?\s*(SELECT|INSERT|UPDATE|DELETE|REPLACE|WITH)\s")
_TABLE = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:(?:\w+|\?)\.)?`?(\w+)`?(?![\w(.])"
    r"(?:\s+(?:AS\s+)?"
    r"(?!(?:JOIN|LEFT|INNER|CROSS|ON|SET|WHERE|GROUP|ORDER|LIMIT)\b)(\w+))?",
    re.I,
)


def _columns_of_create(statement):
    body = statement[statement.index("(") + 1 :]
    return {
        name.lower()
        for name in re.findall(r"(?:^|\n|,)\s*`?(\w+)`?\s+[A-Za-z]", body)
        if name.upper() not in {"PRIMARY", "UNIQUE", "KEY", "INDEX", "CONSTRAINT"}
    }


def _split_top(text):
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    return parts + [text[start:]]


def _columns_of_view(statement):
    """Output names of the view's first SELECT."""
    select = re.search(r"\bSELECT\b(.*?)\bFROM\b", statement, re.I | re.S).group(1)
    return {re.findall(r"\w+", part)[-1].lower() for part in _split_top(select)}


def schema():
    """{table: columns} as the migrations leave an empty database."""
    tables = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        for statement in split_statements(path.read_text()):
            statement = re.sub(r"--[^\n]*", "", statement)
            created = re.match(
                r"CREATE (?:TABLE IF NOT EXISTS|OR REPLACE VIEW) (?:\w+\.)?(\w+)",
                statement,
                re.I,
            )
            if created:
                read = (
                    _columns_of_view
                    if "VIEW" in created.group(0).upper()
                    else _columns_of_create
                )
                tables.setdefault(created.group(1).lower(), set()).update(
                    read(statement)
                )
                continue
            altered = re.match(r"ALTER TABLE (?:\w+\.)?(\w+)", statement, re.I)
            if altered and altered.group(1).lower() in tables:
                columns = tables[altered.group(1).lower()]
                for name in re.findall(r"ADD COLUMN IF NOT EXISTS\s+(\w+)", statement):
                    columns.add(name.lower())
                for name in re.findall(r"DROP COLUMN IF EXISTS\s+(\w+)", statement):
                    columns.discard(name.lower())
    return tables


def sql_strings(source):
    """(line, text) of every literal that starts like SQL; `?` for f-fields."""
    tree = ast.parse(source)
    inside_fstring = {
        id(part)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for part in node.values
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value if isinstance(part, ast.Constant) else "?"
                for part in node.values
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in inside_fstring:
                continue
            text = node.value
        else:
            continue
        if _SQL_START.match(text):
            yield node.lineno, text


def missing(sql, tables):
    """(table or None, name) for everything `sql` names that does not exist."""
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"'(?:[^'\\]|\\.|'')*'|\"[^\"]*\"", " 0 ", sql)
    sql = re.sub(r"%\(\w+\)s|%s|@\w+", " 0 ", sql)
    sql = re.sub(r"ON\s+DUPLICATE\s+KEY\s+UPDATE", " , ", sql, flags=re.I)
    sql = re.sub(r"\bFOR\s+UPDATE\b|\bSEPARATOR\b", " ", sql, flags=re.I)
    local = {
        name.lower() for name in re.findall(r"(\w+)\s+AS\s*\(\s*SELECT", sql, re.I)
    }

    aliases, used, problems = {}, set(), set()
    for match in _TABLE.finditer(sql):
        table, alias = match.group(1).lower(), (match.group(2) or "").lower()
        if table in {"dual", "select"} or table in local:
            continue
        used.add(table)
        aliases[table] = table
        if alias and alias not in _KEYWORDS:
            aliases[alias] = table
    for table in used - set(tables) - EXTERNAL_TABLES:
        problems.add((None, table))

    # Without the table references, `schema.table` is not read as alias.column.
    rest = _TABLE.sub(" ", sql)
    for alias, column in re.findall(r"\b([a-z_]\w*)\.`?([a-z_]\w*)", rest, re.I):
        table = aliases.get(alias.lower())
        if table in tables and column.lower() not in tables[table]:
            problems.add((table, column.lower()))

    if not used or not used <= set(tables) or local:
        return problems
    known = set().union(*(tables[table] for table in used))
    # Names the statement gives: `AS x`, and `expression) x`.
    given = {
        name.lower()
        for pattern in (r"\bAS\s+`?([a-z_]\w*)", r"\)\s*`?([a-z_]\w*)")
        for name in re.findall(pattern, sql, re.I)
    }
    rest = re.sub(r"\b\w+\.`?\w+`?", " ", rest)
    for word in re.findall(r"(?<![\w?])[a-z_]\w*(?!\w|\s*\()", rest, re.I):
        name = word.lower()
        if name in known or name in given or name in aliases:
            continue
        if name in _KEYWORDS:
            continue
        problems.add((", ".join(sorted(used)), name))

    # `end` and `date` are keywords too: check them where only a column can
    # stand.
    for columns in re.findall(r"\bINTO\s+[\w.?]+\s*\(([^)]*)\)", sql, re.I):
        for name in re.findall(r"\w+", columns):
            if name.lower() not in known:
                problems.add((", ".join(sorted(used)), name.lower()))
    return problems


def test_bot_sql_names_only_what_the_migrations_create():
    tables = schema()
    paths = [
        REPO / "main.py",
        *sorted((REPO / "modules").glob("*.py")),
        *sorted((REPO / "cogs").glob("*.py")),
    ]
    found, offenders = set(), []
    for path in paths:
        for line, sql in sql_strings(path.read_text()):
            for table, name in missing(sql, tables):
                found.add((table, name))
                if (table, name) not in KNOWN_GAPS:
                    what = f"column {table}: {name}" if table else f"table {name}"
                    offenders.append(f"{path.relative_to(REPO)}:{line} {what}")
    assert not offenders, "Not in migrations/:\n" + "\n".join(sorted(offenders))
    assert KNOWN_GAPS <= found, f"Fixed, remove from KNOWN_GAPS: {KNOWN_GAPS - found}"


def test_the_check_sees_missing_columns_and_tables():
    tables = {"event": {"name", "start"}, "other": {"type"}}
    assert missing("SELECT name, image FROM event", tables) == {("event", "image")}
    assert missing("UPDATE event SET link = %s", tables) == {("event", "link")}
    assert missing("INSERT INTO event (name, end) VALUES (%s, %s)", tables) == {
        ("event", "end")
    }
    assert missing(
        "SELECT e.image FROM event e JOIN pokestop p ON p.x = e.name", tables
    ) == {("event", "image")}
    assert missing("SELECT 1 FROM nowhere", tables) == {(None, "nowhere")}
    assert missing(
        "UPDATE event JOIN other ON type = event.kind SET start = %s", tables
    ) == {("event", "kind")}
    assert not missing(
        "SELECT name, COUNT(*) total FROM ?.event WHERE start > NOW() "
        "- INTERVAL %s DAY GROUP BY name ORDER BY total DESC",
        tables,
    )
