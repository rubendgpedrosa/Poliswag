"""The daily limit of the AI runs that Poliswag starts for the community.

A run is one question to Hermiswag: a tag, a follow-up, an open question or a
learning batch. The owner's own questions never wait for the community's: they
are not counted and not refused. The owner's private Hermes and Claude DMs do
not come through here.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from modules.state_store import StateFile

# The busiest day since 2026-11-11 had 45 runs, and a normal day has 6.
RUNS_PER_DAY = 150
LIMIT_REPLY = (
    "Poli-poli! 💧 Hoje já respondi a tantas perguntas que cheguei ao meu "
    "limite diário. Pergunta-me outra vez amanhã!"
)
_LISBON = ZoneInfo("Europe/Lisbon")


class DailyRuns:
    def __init__(self, log):
        self._log = log
        self._file = StateFile("ai-runs", log)
        self._state = self._file.load()

    def take(self, owner=False):
        """Count one run. False when today's runs are used up."""
        if owner:
            return True
        today = datetime.now(_LISBON).date().isoformat()
        if self._state.get("day") != today:
            self._state = {"day": today, "runs": 0}
        if self._state["runs"] >= RUNS_PER_DAY:
            return False
        self._state["runs"] += 1
        if self._state["runs"] == RUNS_PER_DAY:
            # ERROR: the owner reads it in the daily error digest.
            self._log(f"AI runs: the limit of {RUNS_PER_DAY} for {today}", "ERROR")
        self._file.save(self._state)
        return True
