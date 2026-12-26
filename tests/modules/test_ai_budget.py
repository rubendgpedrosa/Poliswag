from datetime import datetime
from unittest.mock import MagicMock

from modules import ai_budget
from modules.ai_budget import DailyRuns


def test_the_limit_survives_a_restart_spares_the_owner_and_ends_at_midnight(
    monkeypatch,
):
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 12, 26, 23, 59)
    monkeypatch.setattr(ai_budget, "datetime", clock)
    monkeypatch.setattr(ai_budget, "RUNS_PER_DAY", 2)
    log = MagicMock()
    assert DailyRuns(log).take()
    log.assert_not_called()

    runs = DailyRuns(log)
    assert runs.take(owner=True)
    assert runs.take()
    log.assert_called_once()
    assert log.call_args.args[1] == "ERROR"
    assert not runs.take()
    assert runs.take(owner=True)
    log.assert_called_once()

    clock.now.return_value = datetime(2026, 12, 27, 0, 0)
    assert runs.take()
