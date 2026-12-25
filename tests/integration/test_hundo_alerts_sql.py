"""The 100IV alerts' SQL against a real, disposable MariaDB.

The unit tests fake every connection, so they cannot show that MariaDB
accepts these statements, enforces the column types, or compares ids across
the pogoleiria (general_ci) and poracle (unicode_ci) collations. These run
the module's real helpers, unchanged, against the live DDL
(hundo_schema.sql). Every test drops and recreates the three schemas, so the
server must be a throwaway one:

    docker run -d --rm --name hundo-sql-test -p 127.0.0.1:33991:3306 \\
      -e MARIADB_ROOT_PASSWORD=disposable -e MARIADB_DATABASE=hundo_disposable \\
      mariadb:10.11 --character-set-server=utf8mb4 \\
      --collation-server=utf8mb4_unicode_ci
    HUNDO_SQL_TEST_PORT=33991 HUNDO_SQL_TEST_PASSWORD=disposable \\
      python3 -m pytest tests/integration -q --no-cov

Skipped when HUNDO_SQL_TEST_PORT is unset. Refuses any server without the
`hundo_disposable` marker schema or with a scanner schema on it.
"""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pymysql
import pytest

from modules import giveaways, hundo_alerts, trade_digest, trade_dm
from modules.config import Config
from modules.database_connector import DatabaseConnector
from modules.hundo_alerts import (
    RULE_COLUMNS,
    TEMPLATE,
    HundoAlerts,
    areas_json,
    confirmation_due,
    is_active,
    rule_row,
)
from modules.hundo_confirmation import _CLAIM, _FINISH, claim, finish
from modules.migrations import apply_migrations, split_statements
from modules.shiny_store import ShinyStore

# The conftest patches pymysql.connect for every test; keep the real one.
_REAL_CONNECT = pymysql.connect
_PORT = os.environ.get("HUNDO_SQL_TEST_PORT")
_SCHEMA = Path(__file__).with_name("hundo_schema.sql")
_MIGRATIONS = [
    Path(__file__).parents[2] / "migrations" / name
    for name in (
        "014_add_hundo_dms.sql",
        "015_add_hundo_confirmed_settings.sql",
        "016_hundo_delivery_recovery.sql",
        "040_add_scan_areas.sql",
        "046_add_maceira_area_keys.sql",
    )
]
_REFUSE = {"golbat", "dragonite", "reactmap", "koji", "stats", "fletchling"}

pytestmark = pytest.mark.skipif(
    not _PORT, reason="HUNDO_SQL_TEST_PORT unset: no disposable MariaDB"
)

# Settings writer and explicit retry, as the plan hands them to the site.
_SAVE_SQL = """
UPDATE trade_player
SET hundo_dms = %s, hundo_areas = %s,
    hundo_settings_revision = hundo_settings_revision + 1,
    hundo_settings_at = NOW(6)
WHERE discord_id = %s
  AND NOT (hundo_dms <=> %s AND hundo_areas <=> %s)
"""
_RETRY_SQL = """
UPDATE trade_player
SET hundo_settings_revision = hundo_settings_revision + 1,
    hundo_settings_at = NOW(6)
WHERE discord_id = %s AND left_at IS NULL
"""

FORMS = {19: 45, 132: 0}

run = asyncio.run


def _handle(schema):
    """A real handle for `schema`. unit() opens a real connection of its own
    for every call; the shared connection __init__ would open is not needed."""
    handle = DatabaseConnector.__new__(DatabaseConnector)
    handle.database = schema
    return handle


def _reader(schema):
    """A stand-in for a handle's single reads (the store takes nothing else)."""

    async def read(sql, params=None):
        return _run(sql, params, schema)[1]

    return SimpleNamespace(get_data_from_database=read)


def _alerts():
    return HundoAlerts(
        SimpleNamespace(site_db=_handle("pogoleiria"), poracle_db=_handle("poracle"))
    )


# claim/finish as send_once runs them: autocommit units on the site schema.
async def _claim(*args):
    return await _handle("pogoleiria").unit(claim, *args, **_CLAIM)


async def _finish(*args):
    return await _handle("pogoleiria").unit(finish, *args, **_FINISH)


def _root(database=None, **extra):
    return _REAL_CONNECT(
        host="127.0.0.1",
        port=int(_PORT),
        user="root",
        password=os.environ.get("HUNDO_SQL_TEST_PASSWORD", ""),
        database=database,
        autocommit=True,
        **extra,
    )


def _run(sql, params=None, database=None):
    db = _root(database, cursorclass=pymysql.cursors.DictCursor)
    try:
        with db.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.rowcount, list(cursor.fetchall())
    finally:
        db.close()


def _migrate(migrations=_MIGRATIONS):
    for migration in migrations:
        for statement in split_statements(migration.read_text()):
            # 040 and 046 also touch scan_area and shiny_link, both in
            # poliswag; qualified statements (pogoleiria.trade_player) are
            # unaffected by the default schema.
            _run(statement, database="poliswag")


def _migrations(*numbers):
    folder = Path(__file__).parents[2] / "migrations"
    return [path for n in numbers for path in folder.glob(f"{n}_*.sql")]


@pytest.fixture(autouse=True)
def disposable(monkeypatch):
    monkeypatch.setattr(pymysql, "connect", _REAL_CONNECT)
    _, schemas = _run("SELECT SCHEMA_NAME AS name FROM information_schema.SCHEMATA")
    names = {row["name"] for row in schemas}
    if "hundo_disposable" not in names or names & _REFUSE:
        pytest.fail(f"Not a disposable test server: schemas {sorted(names)}")
    for name in ("pogoleiria", "poliswag", "poracle"):
        _run(f"DROP DATABASE IF EXISTS {name}")
    db = _root()
    try:
        with db.cursor() as cursor:
            for statement in split_statements(_SCHEMA.read_text()):
                cursor.execute(statement)
    finally:
        db.close()
    monkeypatch.setattr(Config, "DB_HOST", "127.0.0.1")
    monkeypatch.setattr(Config, "DB_PORT", int(_PORT))
    monkeypatch.setattr(Config, "DB_USER", "root")
    monkeypatch.setattr(
        Config, "DB_PASSWORD", os.environ.get("HUNDO_SQL_TEST_PASSWORD", "")
    )
    monkeypatch.setattr(Config, "DB_POGOLEIRIA", "pogoleiria")


def add_player(discord_id, **columns):
    row = {
        "discord_id": discord_id,
        "username": f"u{discord_id}",
        "display_name": f"Player {discord_id}",
        "code_hash": f"{discord_id:064d}",
        "code_issued_at": "2026-09-01 00:00:00",
        "collecting": "hundo",
        **columns,
    }
    names = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    _run(
        f"INSERT INTO trade_player ({names}) VALUES ({marks})",
        tuple(row.values()),
        "pogoleiria",
    )


def activate(discord_id, areas="leiria,marinha"):
    """Opt in through the site's writer, then a delivered confirmation."""
    _run(_SAVE_SQL, (1, areas, discord_id, 1, areas), "pogoleiria")
    revision = settings(discord_id)["hundo_settings_revision"]
    assert run(_alerts()._record(discord_id, revision, delivered=True))


def add_human(discord_id, **columns):
    row = {
        "id": str(discord_id),
        "type": "discord:user",
        "name": f"Player {discord_id}",
        "area": "[]",
        "community_membership": "[]",
        **columns,
    }
    names = ", ".join(f"`{name}`" for name in row)
    marks = ", ".join(["%s"] * len(row))
    _run(
        f"INSERT INTO humans ({names}) VALUES ({marks})", tuple(row.values()), "poracle"
    )


def add_rule(discord_id, template=TEMPLATE, **patch):
    row = {**rule_row(discord_id, 19, 45, '["leiria"]', 1), "template": template}
    row.update(patch)
    names = ", ".join(f"`{name}`" for name in row)
    marks = ", ".join(["%s"] * len(row))
    _run(
        f"INSERT INTO monsters ({names}) VALUES ({marks})",
        tuple(row.values()),
        "poracle",
    )


def add_names(*tiles):
    for pokemon_id, form_id, costume in tiles:
        _run(
            "INSERT INTO pokemon_name (pokemon_id, form_id, name, is_costume)"
            " VALUES (%s, %s, %s, %s)",
            (pokemon_id, form_id, f"#{pokemon_id}", costume),
            "poliswag",
        )


def tick_off(discord_id, pokemon_id, form_id, costume_id=0, category="hundo"):
    _run(
        "INSERT INTO collection_entry"
        " (discord_id, category, pokemon_id, form_id, costume_id)"
        " VALUES (%s, %s, %s, %s, %s)",
        (discord_id, category, pokemon_id, form_id, costume_id),
        "pogoleiria",
    )


def settings(discord_id):
    return next(
        row for row in run(_alerts()._read_players()) if row["discord_id"] == discord_id
    )


def rules(discord_id=None, template=TEMPLATE):
    columns = ", ".join(f"`{column}`" for column in RULE_COLUMNS)
    sql = f"SELECT {columns} FROM monsters WHERE template <=> %s"
    params = [template]
    if discord_id is not None:
        sql += " AND id = %s"
        params.append(str(discord_id))
    return _run(sql + " ORDER BY id, pokemon_id, form", params, "poracle")[1]


def everything(table):
    return _run(f"SELECT * FROM {table} ORDER BY 1, 2", database="poracle")[1]


def test_migrations_replay_and_add_off_by_default_columns():
    _migrate()
    _migrate()
    _, columns = _run(
        "SELECT COLUMN_NAME AS name, COLUMN_TYPE AS type,"
        " COLUMN_DEFAULT AS dflt, IS_NULLABLE AS nullable"
        " FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = 'pogoleiria'"
        " AND TABLE_NAME = 'trade_player' AND COLUMN_NAME LIKE 'hundo%%'"
        " ORDER BY ORDINAL_POSITION"
    )
    assert {c["name"]: (c["type"], c["dflt"], c["nullable"]) for c in columns} == {
        "hundo_dms": ("tinyint(1)", "0", "NO"),
        "hundo_areas": (
            "set('leiria','marinha','batalha','portodemos','moita','maceira')",
            "'leiria,marinha'",
            "NO",
        ),
        "hundo_settings_revision": ("bigint(20) unsigned", "0", "NO"),
        "hundo_settings_at": ("datetime(6)", "NULL", "YES"),
        "hundo_confirmed_revision": ("bigint(20) unsigned", "0", "NO"),
        "hundo_confirmed_at": ("datetime(6)", "NULL", "YES"),
        "hundo_dm_refused_revision": ("bigint(20) unsigned", "0", "NO"),
        "hundo_dm_refused_at": ("datetime(6)", "NULL", "YES"),
        "hundo_confirmed_setting": ("tinyint(3) unsigned", "NULL", "YES"),
        "hundo_health_revision": ("bigint(20) unsigned", "0", "NO"),
        "hundo_health_state": ("varchar(24)", "NULL", "YES"),
        "hundo_health_at": ("datetime(6)", "NULL", "YES"),
    }
    _, shiny_columns = _run(
        "SELECT COLUMN_TYPE AS type, COLUMN_DEFAULT AS dflt"
        " FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = 'pogoleiria'"
        " AND TABLE_NAME = 'trade_player' AND COLUMN_NAME = 'shiny_areas'"
    )
    assert shiny_columns == [
        {
            "type": "set('leiria','marinha','batalha','portodemos','moita','maceira')",
            "dflt": "'leiria'",
        }
    ]


def test_replaying_every_migration_changes_no_data():
    """What each start of the bot does to the live tables: nothing."""

    async def execute(statement):
        _run(statement, database="poliswag")

    def replay():
        log = MagicMock()
        run(apply_migrations(SimpleNamespace(execute_query_to_database=execute), log))
        errors = [c.args[0] for c in log.call_args_list if c.args[1] == "ERROR"]
        # The scanner's schema is not on this server: only its view fails.
        assert len(errors) == 1 and "golbat." in errors[0], errors

    def data():
        _, tables = _run(
            "SELECT TABLE_SCHEMA AS db, TABLE_NAME AS name FROM"
            " information_schema.TABLES WHERE TABLE_TYPE = 'BASE TABLE'"
            " AND TABLE_SCHEMA IN ('poliswag', 'pogoleiria')"
        )
        return {
            (t["db"], t["name"]): _run(f"SELECT * FROM {t['db']}.{t['name']}")[1]
            for t in tables
        }

    replay()
    add_player(1, hundo_areas="leiria,maceira", shiny_areas="maceira")
    _run(
        "INSERT INTO shiny_link (discord_id, alert_leiria, alert_marinha, alert_areas)"
        " VALUES (1, 1, 1, 'leiria'), (2, 1, 0, 'marinha,maceira')",
        database="poliswag",
    )
    _run("UPDATE scan_area SET label = 'X', active = 0", database="poliswag")
    _run(
        "INSERT INTO tracked_quest_reward (target, creator) VALUES (NULL, 'a'),"
        " (NULL, 'b')",
        database="poliswag",
    )
    before = data()
    assert before["poliswag", "shiny_link"][1]["alert_areas"] == "marinha,maceira"
    replay()
    assert data() == before
    assert [row["id"] for row in before["poliswag", "tracked_quest_reward"]] == [1, 2]


def test_only_changes_and_explicit_retry_increment_the_revision():
    _migrate()
    add_player(1)
    save = (1, "leiria", 1, 1, "leiria")
    assert _run(_SAVE_SQL, save, "pogoleiria")[0] == 1
    assert _run(_SAVE_SQL, save, "pogoleiria")[0] == 0  # unchanged save
    assert settings(1)["hundo_settings_revision"] == 1
    assert _run(_RETRY_SQL, (1,), "pogoleiria")[0] == 1
    row = settings(1)
    assert row["hundo_settings_revision"] == 2
    assert (row["hundo_confirmed_revision"], row["hundo_dm_refused_revision"]) == (
        0,
        0,
    )


def test_outcome_for_a_superseded_revision_is_not_recorded():
    _migrate()
    add_player(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    _run(_SAVE_SQL, (1, "marinha", 1, 1, "marinha"), "pogoleiria")  # during DM
    assert not run(_alerts()._record(1, 1, delivered=True))
    row = settings(1)
    assert row["hundo_confirmed_revision"] == 0
    assert confirmation_due(row)


def test_successful_retry_in_the_same_second_activates_after_refusal():
    _migrate()
    add_player(1)
    _run(_SAVE_SQL, (1, "leiria,marinha", 1, 1, "leiria,marinha"), "pogoleiria")
    alerts = _alerts()
    assert run(alerts._record(1, 1, delivered=False))
    assert not is_active(settings(1)) and not confirmation_due(settings(1))
    _run(_RETRY_SQL, (1,), "pogoleiria")
    assert confirmation_due(settings(1))
    assert run(alerts._record(1, 2, delivered=True))
    assert not run(alerts._record(1, 2, delivered=True))  # already acknowledged
    assert is_active(settings(1))


@pytest.mark.parametrize(
    "show_costumes,expected",
    [(0, [(19, 45), (132, 0)]), (1, [(19, 45), (25, 99), (132, 0)])],
)
def test_missing_tiles_follow_ticks_forms_and_costumes(show_costumes, expected):
    _migrate()
    add_player(1, show_costumes=show_costumes)
    add_player(2)
    activate(1)
    # Ordinary Rattata missing, Alolan (46) ticked; Pikachu costume 99.
    add_names((19, 0, 0), (19, 46, 0), (25, 99, 1), (132, 0, 0), (1, 0, 0))
    tick_off(1, 19, 46)
    tick_off(1, 1, 0)
    tick_off(2, 132, 0)  # another player's tick is not theirs
    # The change marker counts this player's 100IV ticks only.
    assert settings(1)["hundo_ticks"] == 2 and settings(1)["hundo_ticked_at"]
    MANY = {**FORMS, 1: 163, 25: 0}
    assert run(_alerts()._sync_player(settings(1), MANY, 2))
    got = rules(1)
    assert [(r["pokemon_id"], r["form"]) for r in got] == expected
    assert all(r["profile_no"] == 2 and r["min_iv"] == 100 for r in got)
    assert all(r["override_areas"] == areas_json("leiria,marinha") for r in got)


def test_a_costume_tick_leaves_the_ordinary_pokemon_missing():
    _migrate()
    add_player(1)
    activate(1)
    add_names((1, 0, 0))
    tick_off(1, 1, 0, costume_id=11)
    assert run(_alerts()._sync_player(settings(1), {1: 163}, 2))
    assert [(r["pokemon_id"], r["form"]) for r in rules(1)] == [(1, 163)]
    before = settings(1)
    _run("UPDATE collection_entry SET costume_id = 0", database="pogoleiria")
    # The change marker sees the swap, so the rules are built again.
    assert hundo_alerts._signature(before, 1, None) != hundo_alerts._signature(
        settings(1), 1, None
    )


def test_an_owned_shiny_costume_is_not_the_ordinary_shiny():
    add_player(1)
    add_names((1, 0, 0))
    tick_off(1, 1, 0, costume_id=11, category="shiny")
    store = ShinyStore(_reader("poliswag"))
    assert not run(store.owns_shiny(1, 1, 163))
    assert not run(store.owns_shiny(1, 1, 163, 14))
    assert run(store.owns_shiny(1, 1, 163, 11))
    tick_off(1, 1, 0, category="shiny")
    assert run(store.owns_shiny(1, 1, 163, 14))


def test_a_giveaway_with_twenty_winners_can_be_published():
    _migrate(_migrations("042", "043", "044", "049"))
    winners = giveaways.dump([10**18 + i for i in range(20)])
    _run(
        "INSERT INTO giveaway (message_id, channel_id, guild_id, emoji, draw_at,"
        " created_by, status, awaiting_review, pending_ids, review_message_id)"
        " VALUES (1, 2, 3, 'x', NOW(), 4, 'drawn', 1, %s, 5)",
        (winners,),
        "poliswag",
    )
    before = _run(giveaways.SELECT_SQL, (1,), "poliswag")[1]
    _run(giveaways.PUBLISH_SQL, (winners, None, 1, 5, winners), "poliswag")
    (row,) = _run(giveaways.SELECT_SQL, (1,), "poliswag")[1]
    assert len(giveaways.winner_ids(row)) == 20 and not giveaways.in_review(row)
    # The public answer failed: the row is again what the review showed.
    _run(giveaways.UNPUBLISH_SQL, (None, None, winners, None, 1, 5), "poliswag")
    assert _run(giveaways.SELECT_SQL, (1,), "poliswag")[1] == before


def test_only_an_unsent_review_older_than_a_minute_is_sent_again():
    _migrate(_migrations("042", "043", "044", "049"))
    _run(
        "INSERT INTO giveaway (message_id, channel_id, guild_id, emoji, draw_at,"
        " created_by, status, awaiting_review, review_message_id, drawn_at) VALUES"
        " (1, 2, 3, 'x', NOW(), 4, 'drawn', 1, NULL, UTC_TIMESTAMP() - INTERVAL 2 MINUTE),"
        " (2, 2, 3, 'x', NOW(), 4, 'drawn', 1, NULL, UTC_TIMESTAMP()),"
        " (3, 2, 3, 'x', NOW(), 4, 'drawn', 1, 9, UTC_TIMESTAMP() - INTERVAL 2 MINUTE),"
        " (4, 2, 3, 'x', NOW(), 4, 'drawn', 0, NULL, UTC_TIMESTAMP() - INTERVAL 2 MINUTE)",
        database="poliswag",
    )
    rows = _run(giveaways.UNSENT_REVIEWS_SQL, database="poliswag")[1]
    assert [row["message_id"] for row in rows] == [1]


HOLDER, RECIPIENT = 1, 2
RATTATA, DITTO = (19, 45), (132, 0)


def _mutual_trade():
    """The holder has a new Rattata the recipient misses; the recipient has an
    older Ditto the holder misses."""
    _migrate(_migrations("035"))
    add_names((*RATTATA, 0), (*DITTO, 0))
    for discord_id, tile, created_at in (
        (HOLDER, RATTATA, "2026-11-02"),
        (RECIPIENT, DITTO, "2026-10-01"),
    ):
        add_player(discord_id)
        _run(
            "INSERT INTO trade_entry (discord_id, list, category, pokemon_id,"
            " form_id, created_at) VALUES (%s, 'have', 'hundo', %s, %s, %s)",
            (discord_id, *tile, created_at),
            "pogoleiria",
        )


@pytest.mark.parametrize(
    "change, told",
    [
        (None, [(HOLDER, RECIPIENT)]),
        ("UPDATE trade_player SET trade_dms = 0 WHERE discord_id = 2", []),
        ("UPDATE trade_player SET left_at = NOW() WHERE discord_id = 2", []),
        ("UPDATE trade_player SET left_at = NOW() WHERE discord_id = 1", []),
        # The recipient already has the Rattata; the holder already has the Ditto.
        (
            "INSERT INTO collection_entry (discord_id, category, pokemon_id, form_id)"
            " VALUES (2, 'hundo', 19, 45)",
            [],
        ),
        (
            "INSERT INTO collection_entry (discord_id, category, pokemon_id, form_id)"
            " VALUES (1, 'hundo', 132, 0)",
            [],
        ),
        (
            "INSERT INTO trade_dm_notice (recipient_id, holder_id, pokemon_id,"
            " form_id, category) VALUES (2, 1, 19, 45, 'hundo')",
            [],
        ),
    ],
)
def test_who_gets_a_trade_dm(change, told):
    _mutual_trade()
    if change:
        _run(change, database="pogoleiria")
    window = ("2026-11-01", "2026-11-30")
    rows = _run(trade_dm._NEW_MUTUALS_SQL, window, "pogoleiria")[1]
    assert [(row["holder_id"], row["recipient_id"]) for row in rows] == told


def test_the_trade_digest_leaves_out_players_who_left():
    _mutual_trade()
    _run(
        "INSERT INTO trade_entry (discord_id, list, category, pokemon_id, form_id,"
        " created_at) VALUES (2, 'want', 'hundo', 19, 45, '2026-11-03')",
        database="pogoleiria",
    )

    def digest():
        window = ("2026-11-01", "2026-11-30")
        rows = _run(trade_digest._ROWS_SQL, window, "pogoleiria")[1]
        return [(row["discord_id"], row["matched"]) for row in rows]

    assert digest() == [(HOLDER, 1), (RECIPIENT, 1)]
    _run(
        "UPDATE trade_player SET left_at = NOW() WHERE discord_id = 2",
        database="pogoleiria",
    )
    # Not listed, and no longer the "já tem par" of the one who stays.
    assert digest() == [(HOLDER, 0)]


def test_shiny_alerts_leave_out_players_who_left():
    _run("DROP TABLE shiny_link", database="poliswag")
    _run("CREATE TABLE poliswag (id INT)", database="poliswag")
    _migrate(
        _migrations(
            "014", "017", "018", "020", "022", "024", "026", "027", "029", "040"
        )
    )
    for discord_id in (1, 2):
        add_player(discord_id, shiny_map=1)
        _run(
            "INSERT INTO shiny_link (discord_id, discord_name, player_id, status,"
            " requested_at) VALUES (%s, 'x', 'p', 'linked', NOW())",
            (discord_id,),
            "poliswag",
        )
    store = ShinyStore(_reader("poliswag"))

    def told():
        return (
            sorted(row["discord_id"] for row in run(store.recipients([1, 2]))),
            [run(store.notifications_enabled(n)) for n in (1, 2)],
        )

    assert told() == ([1, 2], [True, True])
    _run(
        "UPDATE trade_player SET left_at = NOW() WHERE discord_id = 2",
        database="pogoleiria",
    )
    assert told() == ([1], [True, False])


@pytest.mark.parametrize(
    "state",
    ["off", "not_collecting", "departed", "pending", "refused", "no_human", "stopped"],
)
def test_cleanup_removes_only_inactive_players_managed_rules(state):
    _migrate()
    add_player(1)
    add_player(2)
    activate(1)
    activate(2)
    add_human(1)
    add_human(2)
    add_rule(1)
    add_rule(2)
    add_rule(1, template="other")
    add_rule(1, template=None)
    _run(
        "INSERT INTO profiles (id, profile_no, name, area) VALUES ('1', 1, 'p', '[]')",
        database="poracle",
    )
    if state == "off":
        _run(_SAVE_SQL, (0, "leiria,marinha", 1, 0, "leiria,marinha"), "pogoleiria")
    elif state == "not_collecting":
        _run(
            "UPDATE pogoleiria.trade_player SET collecting = 'shiny' WHERE discord_id = 1"
        )
    elif state == "departed":
        _run("UPDATE pogoleiria.trade_player SET left_at = NOW() WHERE discord_id = 1")
    elif state == "pending":
        _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    elif state == "refused":
        _run(_RETRY_SQL, (1,), "pogoleiria")
        run(_alerts()._record(1, 2, delivered=False))
    elif state == "no_human":
        _run("DELETE FROM humans WHERE id = '1'", database="poracle")
    elif state == "stopped":
        _run("UPDATE humans SET enabled = 0 WHERE id = '1'", database="poracle")
    humans, profiles = everything("humans"), everything("profiles")

    assert run(_alerts()._cleanup())
    assert rules(1) == []
    assert len(rules(2)) == 1
    assert len(rules(1, "other")) == 1 and len(rules(1, None)) == 1
    assert everything("humans") == humans and everything("profiles") == profiles
    assert not run(_alerts()._cleanup())  # nothing left to remove


def test_cleanup_keeps_active_rules_and_removes_all_when_nobody_is_eligible():
    _migrate()
    add_player(1)
    activate(1)
    add_human(1)
    add_rule(1)
    add_rule(99)  # rules of an id with no trade_player row
    assert run(_alerts()._cleanup())
    assert len(rules(1)) == 1 and rules(99) == []
    _run("UPDATE pogoleiria.trade_player SET hundo_dms = 0")
    assert run(_alerts()._cleanup())
    assert rules() == []


@pytest.mark.parametrize(
    "stale",
    [
        {"override_areas": '["marinhagrande"]'},
        {"profile_no": 1},
        {"min_iv": 0},
        {"costume": 0},
        "duplicate",
    ],
)
def test_rebuild_corrects_every_managed_value_then_is_a_no_op(stale):
    _migrate()
    add_player(1)
    activate(1, "leiria")
    add_names((19, 0, 0))
    alerts = _alerts()
    assert run(alerts._sync_player(settings(1), FORMS, 2))
    good = rules(1)
    if stale == "duplicate":
        add_rule(1, override_areas='["leiria"]', profile_no=2)
    else:
        column, value = next(iter(stale.items()))
        _run(
            f"UPDATE monsters SET `{column}` = %s WHERE id = '1'",
            (value,),
            "poracle",
        )
    assert run(alerts._sync_player(settings(1), FORMS, 2))
    assert rules(1) == good
    assert not run(alerts._sync_player(settings(1), FORMS, 2))


def test_failed_insert_restores_the_previous_rules():
    _migrate()
    add_player(1)
    add_player(2)
    activate(1)
    activate(2)
    add_names((19, 0, 0))
    alerts = _alerts()
    assert run(alerts._sync_player(settings(1), FORMS, 1))
    before = rules(1)
    # An out-of-range form is refused by MariaDB, after the DELETE ran.
    with pytest.raises(pymysql.err.DataError):
        run(alerts._sync_player(settings(1), {19: 2**40}, 1))
    assert rules(1) == before
    # One player's failure does not undo another's committed change.
    assert run(alerts._sync_player(settings(2), FORMS, 1))
    with pytest.raises(pymysql.err.DataError):
        run(alerts._sync_player(settings(1), {19: 2**40}, 3))
    assert len(rules(2)) == 1 and rules(1) == before


def test_human_lookup_reads_the_poracle_row():
    add_human(1, current_profile_no=3, admin_disable=1)
    assert run(_alerts()._human(1)) == {
        "id": "1",
        "type": "discord:user",
        "enabled": 1,
        "admin_disable": 1,
        "current_profile_no": 3,
    }
    assert run(_alerts()._human(2)) is None


def test_module_connects_to_the_disposable_server():
    assert hundo_alerts.Config.DB_PORT == int(_PORT)


def test_a_change_undone_before_its_dm_keeps_the_rules_and_is_settled():
    _migrate()
    add_player(1)
    add_human(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    assert run(_alerts()._record(1, 1, delivered=True, settings=(1, "leiria")))
    add_rule(1)
    # Add Marinha Grande, then take it away again, before any DM.
    _run(_SAVE_SQL, (1, "leiria,marinha", 1, 1, "leiria,marinha"), "pogoleiria")
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    row = settings(1)
    assert row["hundo_settings_revision"] == 3
    assert row["hundo_confirmed_setting"] == 1  # Leiria only
    assert confirmation_due(row) and hundo_alerts.settled_back(row) and is_active(row)
    assert not run(_alerts()._cleanup())  # the rules stay
    assert len(rules(1)) == 1
    # A real change is pending again: its rules pause until the DM.
    _run(_SAVE_SQL, (1, "leiria,marinha", 1, 1, "leiria,marinha"), "pogoleiria")
    assert run(_alerts()._cleanup())
    assert rules(1) == []


def test_quiet_period_flag_follows_the_database_clock():
    _migrate()
    add_player(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    assert settings(1)["hundo_settling"] == 1
    _run(
        "UPDATE trade_player SET hundo_settings_at = NOW(6) - INTERVAL 31 SECOND",
        database="pogoleiria",
    )
    assert settings(1)["hundo_settling"] == 0


def test_collection_marker_detects_same_second_tile_swap():
    _migrate()
    add_player(1)
    activate(1)
    tick_off(1, 19, 0)
    _run(
        "UPDATE collection_entry SET created_at = '2026-09-25 00:00:00'",
        database="pogoleiria",
    )
    before = settings(1)
    _run(
        "UPDATE collection_entry SET pokemon_id = 25 WHERE discord_id = 1",
        database="pogoleiria",
    )
    after = settings(1)
    assert before["hundo_ticks"] == after["hundo_ticks"]
    assert before["hundo_ticked_at"] == after["hundo_ticked_at"]
    assert hundo_alerts._signature(before, 1, None) != hundo_alerts._signature(
        after, 1, None
    )


def test_durable_confirmation_claim_survives_recreation_and_is_exclusive():
    _migrate()
    add_player(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    owned, notice = run(_claim(1, 1, 123))
    assert owned and notice["status"] == "sending"
    again, same = run(_claim(1, 1, 123))
    assert not again and same["nonce"] == notice["nonce"]
    run(_finish(1, 1, "sent", 987))
    assert run(_claim(1, 1, 123))[1]["message_id"] == 987
    # A late reconciler must never replace a known outcome with uncertain.
    run(_finish(1, 1, "uncertain"))
    assert run(_claim(1, 1, 123))[1]["status"] == "sent"
    # A stale settings snapshot cannot claim a new send.
    assert run(_claim(1, 99, 123)) == (False, None)


def test_health_write_cannot_acknowledge_a_newer_settings_revision():
    _migrate()
    add_player(1)
    activate(1)
    old = settings(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    alerts = _alerts()
    run(alerts._record_health(old, "ready"))
    _, rows = _run(
        "SELECT hundo_health_revision FROM trade_player WHERE discord_id=1",
        database="pogoleiria",
    )
    assert rows[0]["hundo_health_revision"] == 0
    run(alerts._record_health(settings(1), "stopped"))
    _, rows = _run(
        "SELECT hundo_health_revision, hundo_health_state, TIMESTAMPDIFF(SECOND, hundo_health_at, UTC_TIMESTAMP(6)) age FROM trade_player WHERE discord_id=1",
        database="pogoleiria",
    )
    assert rows[0]["hundo_health_revision"] == 2
    assert rows[0]["hundo_health_state"] == "stopped" and rows[0]["age"] < 5


def test_uncertain_confirmation_retry_is_atomic_and_waits_for_inflight_send():
    _migrate()
    add_player(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    run(_claim(1, 1, 123))
    retry = """UPDATE trade_player SET hundo_settings_revision = hundo_settings_revision + 1,
      hundo_settings_at = NOW(6) WHERE discord_id = 1 AND left_at IS NULL
      AND hundo_confirmed_revision < hundo_settings_revision
      AND (hundo_dm_refused_revision = hundo_settings_revision OR EXISTS
        (SELECT 1 FROM hundo_confirmation hc WHERE hc.discord_id = trade_player.discord_id
          AND hc.revision = trade_player.hundo_settings_revision AND hc.status IN ('sending','uncertain')
          AND hc.started_at < UTC_TIMESTAMP(6) - INTERVAL 120 SECOND))"""
    assert _run(retry, database="pogoleiria")[0] == 0
    _run(
        "UPDATE hundo_confirmation SET started_at=UTC_TIMESTAMP(6)-INTERVAL 3 MINUTE",
        database="pogoleiria",
    )
    assert _run(retry, database="pogoleiria")[0] == 1
    assert _run(retry, database="pogoleiria")[0] == 0


@pytest.mark.parametrize("change", ["left_at=NOW()", "collecting='shiny'"])
def test_confirmation_cannot_claim_after_eligibility_changes(change):
    _migrate()
    add_player(1)
    _run(_SAVE_SQL, (1, "leiria", 1, 1, "leiria"), "pogoleiria")
    _run(f"UPDATE trade_player SET {change} WHERE discord_id=1", database="pogoleiria")
    assert run(_claim(1, 1, 123)) == (False, None)
