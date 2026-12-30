"""TradeStats.collect: the !stats aggregates over the shared trades tables."""

import pytest

from modules.trade_stats import TradeStats, summarize_hundo
from tests.fakes import FakeHandle


def collect_db(fetchone=None, fetchall=None):
    handle = FakeHandle()
    cursor = handle.cursor
    cursor.fetchone.return_value = fetchone
    cursor.fetchall.return_value = fetchall
    return handle, cursor


class TestCollect:
    async def test_counts_entries_users_and_sides(self):
        db, cursor = collect_db(
            {
                "entries": 10,
                "users": 4,
                "have_entries": 6,
                "want_entries": 4,
                "have_users": 3,
                "want_users": 2,
            }
        )
        assert await TradeStats(db).collect("s", "u") == {
            "entries": 10,
            "users": 4,
            "have_entries": 6,
            "want_entries": 4,
            "have_users": 3,
            "want_users": 2,
        }
        assert cursor.execute.call_args_list[0].args[0] == (
            "SET SESSION max_statement_time = 5"
        )
        assert cursor.execute.call_args_list[1].args[1] == ("s", "u")
        # One unit, with the old connect(dict_rows=True) options: the defaults.
        ((_work, args, options),) = db.units
        assert args == ("s", "u")
        assert options == {}

    async def test_nulls_read_as_zero(self):
        db, _ = collect_db({})
        assert await TradeStats(db).collect("s", "u") == {
            "entries": 0,
            "users": 0,
            "have_entries": 0,
            "want_entries": 0,
            "have_users": 0,
            "want_users": 0,
        }

    async def test_a_read_failure_reaches_the_caller(self):
        # The unit closes the connection; the error still reaches !stats.
        db, cursor = collect_db()
        cursor.execute.side_effect = RuntimeError("down")
        with pytest.raises(RuntimeError):
            await TradeStats(db).collect("s", "u")


class TestCollectHundo:
    async def test_an_empty_room_has_no_alerts(self):
        db, cursor = collect_db(fetchall=[])
        assert await TradeStats(db).collect_hundo() == {
            "active": 0,
            "areas": {"leiria": 0, "marinha": 0},
            "waiting": 0,
            "dms_closed": 0,
            "unhealthy": 0,
        }
        ((_work, args, options),) = db.units
        assert options == {}


class TestCollectHundoActiveRow:
    async def test_an_active_row_counts_areas(self):
        db, cursor = collect_db(
            fetchall=[
                {
                    "collecting": "hundo",
                    "left_at": None,
                    "hundo_dms": 1,
                    "hundo_areas": "leiria",
                    "hundo_settings_revision": 2,
                    "hundo_confirmed_revision": 2,
                    "hundo_dm_refused_revision": 0,
                    "hundo_confirmed_setting": 1,
                    "hundo_health_revision": 0,
                    "hundo_health_state": "ready",
                }
            ]
        )
        assert await TradeStats(db).collect_hundo() == {
            "active": 1,
            "areas": {"leiria": 1, "marinha": 0},
            "waiting": 0,
            "dms_closed": 0,
            "unhealthy": 0,
        }


def _hundo_row(**over):
    row = {
        "collecting": "hundo",
        "left_at": None,
        "hundo_dms": 1,
        "hundo_areas": "leiria,marinha",
        "hundo_settings_revision": 2,
        "hundo_confirmed_revision": 2,
        "hundo_dm_refused_revision": 0,
        "hundo_confirmed_setting": 3,
        "hundo_health_revision": 2,
        "hundo_health_state": "ready",
    }
    row.update(over)
    return row


def test_a_change_undone_before_its_dm_stays_active():
    # Same settings as confirmed again: hundo_alerts.settled_back.
    assert summarize_hundo([_hundo_row(hundo_settings_revision=3)])["active"] == 1


def test_counts_active_players_per_area():
    out = summarize_hundo(
        [_hundo_row(), _hundo_row(hundo_areas="leiria", hundo_confirmed_setting=1)]
    )
    assert (out["active"], out["areas"]["leiria"], out["areas"]["marinha"]) == (
        2,
        2,
        1,
    )


def test_unconfirmed_is_waiting_and_a_refused_dm_is_dms_closed():
    out = summarize_hundo(
        [
            # Switched to Leiria only; the DM confirming it hasn't gone out.
            _hundo_row(hundo_settings_revision=3, hundo_areas="leiria"),
            _hundo_row(
                hundo_settings_revision=3,
                hundo_areas="leiria",
                hundo_dm_refused_revision=3,
            ),
        ]
    )
    assert out["active"] == 0
    assert (out["waiting"], out["dms_closed"]) == (1, 1)


def test_left_or_not_collecting_counts_nowhere():
    out = summarize_hundo(
        [_hundo_row(left_at="2026-09-01"), _hundo_row(collecting="shiny")]
    )
    assert (out["active"], out["waiting"], out["dms_closed"]) == (0, 0, 0)


def test_only_current_revision_health_counts_as_a_problem():
    out = summarize_hundo(
        [
            _hundo_row(hundo_health_state="stopped"),
            _hundo_row(hundo_health_state="error", hundo_health_revision=1),  # stale
        ]
    )
    assert out["active"] == 2 and out["unhealthy"] == 1
