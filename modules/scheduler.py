"""The scheduler's steps: each on its own interval, none able to hold up the rest.

A step is a coroutine function the scheduler calls again and again;
cogs/scheduled.py groups the steps into loops. The runner here gives every
call a budget: how long its loop waits for it. A step that outlasts the budget
is not cancelled -- cancelling half-way through a Discord send or a database
write is how a notice goes out twice -- it carries on in the background, the
loop moves to its next step, and the step is not started again until that run
has ended.

The runner also keeps what `!ticks` shows (how long each step took, failures,
steps still running) and the time the host watchdog's heartbeat carries.
"""

import asyncio
import socket
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import aiohttp
import discord

from modules.utility import FailureStreak, describe_error

# How long a loop waits for a step unless the step says otherwise: one pass.
DEFAULT_BUDGET = 60
# A step due "every 300 s" on a 60 s loop is offered at 0, 60, ... 300 s, give
# or take the loop's jitter. Without this slack a pass that lands at 299.9 s
# would skip it, and the step would run every six minutes instead of five.
DUE_SLACK = 5
# Network failures of one step in a row before one ERROR; until then WARNING.
NETWORK_ERROR_AFTER = 10
_NETWORK_ERRORS = (
    aiohttp.ClientError,
    TimeoutError,
    ConnectionError,
    socket.gaierror,
    discord.DiscordServerError,
)


@dataclass
class Step:
    """One job of the scheduler and what its last runs looked like.

    `every` is the least number of seconds between two starts (0: every
    pass). `budget` is how long the loop waits for a run before going on
    without it. A step waits for each step in `depends_on` to succeed; with
    `after_failure` it waits only while that step runs, then uses what an
    earlier run stored.
    """

    name: str
    run: Callable[[], Awaitable[None]]
    every: float = 0
    budget: float = DEFAULT_BUDGET
    depends_on: tuple[str, ...] = ()
    after_failure: bool = False
    runs: int = 0
    failures: int = 0
    overruns: int = 0
    # Wall-clock start of the latest run, and how long finished runs took.
    last_started: float | None = None
    last_duration: float | None = None
    longest: float = 0
    last_error: str = ""
    # True from the moment a run outlasts its budget until that run ends.
    overdue: bool = False
    _task: asyncio.Task | None = field(default=None, repr=False)
    _next_due: float = field(default=0, repr=False)
    _successes: int = field(default=0, repr=False)
    _seen: dict[str, int] = field(default_factory=dict, repr=False)
    blocked_by: str = ""
    network_failures: FailureStreak = field(
        default_factory=lambda: FailureStreak(NETWORK_ERROR_AFTER), repr=False
    )

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()


class StepRunner:
    def __init__(self, log, *, monotonic=time.monotonic, wall=time.time):
        self._log = log
        self._monotonic = monotonic
        self._wall = wall
        self.loops: dict[str, list[Step]] = {}
        # Loop -> wall-clock time its latest pass ended (its creation before
        # the first one, so a loop that never starts shows as stalled).
        self._passed: dict[str, float] = {}

    def add_loop(self, name: str, steps: list[Step]) -> None:
        steps = list(steps)
        names = [step.name for step in steps]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate scheduler step")
        for index, step in enumerate(steps):
            if any(dep not in names[:index] for dep in step.depends_on):
                raise ValueError(f"Invalid dependencies for {step.name}")
        self.loops[name] = steps
        self._passed[name] = self._wall()

    async def run_pass(self, name: str) -> None:
        """Offer every step of a loop its turn, in order."""
        steps = self.loops[name]
        by_name = {step.name: step for step in steps}
        for step in steps:
            step.blocked_by = ""
            for dep_name in step.depends_on:
                dep = by_name[dep_name]
                failed = not dep._successes or dep.last_error
                if dep.running or (failed and not step.after_failure):
                    step.blocked_by = dep_name
                    break
            if step.blocked_by:
                continue
            # Do not rewrite data while a reader is using it. After an
            # overrun, offer its result to the reader before starting again.
            readers = [other for other in steps if step.name in other.depends_on]
            if any(
                reader.running
                or (
                    not any(
                        by_name[other].last_error and not reader.after_failure
                        for other in reader.depends_on
                        if other != step.name
                    )
                    and step._successes > reader._seen.get(step.name, 0)
                    and not step.last_error
                )
                for reader in readers
            ):
                continue
            if not step.running and (
                not step.every or self._monotonic() >= step._next_due
            ):
                for dep_name in step.depends_on:
                    step._seen[dep_name] = by_name[dep_name]._successes
            await self.run_step(step)
        self._passed[name] = self._wall()

    async def run_step(self, step: Step) -> None:
        """Start the step if it is due and wait for it, at most its budget."""
        if step.running:
            # Still busy from an earlier pass. That was logged when its
            # budget ran out; two runs of one step never overlap.
            return
        now = self._monotonic()
        if step.every and now < step._next_due:
            return
        step._next_due = now + step.every - DUE_SLACK
        step._task = asyncio.create_task(
            self._execute(step), name=f"scheduler:{step.name}"
        )
        done, _pending = await asyncio.wait({step._task}, timeout=step.budget)
        if not done:
            step.overruns += 1
            step.overdue = True
            self._log(
                f"Scheduler step {step.name} still running after "
                f"{step.budget:.0f}s; its loop goes on without it and starts "
                "it again only when this run ends",
                "ERROR",
            )

    async def _execute(self, step: Step) -> None:
        started = self._monotonic()
        step.last_started = self._wall()
        step.runs += 1
        step.last_error = ""
        try:
            await step.run()
            step._successes += 1
            streak = step.network_failures
            if streak.count >= streak.threshold:
                self._log(
                    f"Scheduler step {step.name} works again after "
                    f"{streak.count} network failures",
                    "INFO",
                )
            streak.reset()
        except Exception as error:
            # One step's bug or bad day never stops the others, least of all
            # the workers step, which feeds the map's self-healing.
            step.failures += 1
            step.last_error = f"{type(error).__name__}: {error}"[:200]
            if isinstance(error, _NETWORK_ERRORS):
                # Heals by itself: no traceback, and one ERROR per outage.
                lasting = step.network_failures.fail()
                detail = f" ({NETWORK_ERROR_AFTER} in a row)" if lasting else ""
                self._log(
                    f"Scheduler step {step.name} failed: "
                    f"{describe_error(error)}{detail}",
                    "ERROR" if lasting else "WARNING",
                )
                return
            print("CRASH ---", error)
            traceback.print_exc()
            # The daily digest shows the first line only, and a timeout has an
            # empty message.
            self._log(
                f"Scheduler step {step.name} failed: {describe_error(error)}\n"
                f"{traceback.format_exc()}",
                "CRASH",
            )
        finally:
            elapsed = self._monotonic() - started
            step.last_duration = elapsed
            step.longest = max(step.longest, elapsed)
            if step.overdue:
                step.overdue = False
                self._log(
                    f"Scheduler step {step.name} ended after {elapsed:.0f}s",
                    "WARNING",
                )

    def progress_at(self) -> float:
        """Wall-clock time of the oldest sign of life, for the heartbeat.

        The oldest of every loop's latest finished pass and the start of any
        run still going past its budget: a loop that stopped passing, or a
        step that hangs for good, makes this stand still, and the host
        watchdog restarts the bot when it is ten minutes old.
        """
        times = list(self._passed.values())
        times += [
            step.last_started
            for steps in self.loops.values()
            for step in steps
            if step.overdue and step.last_started is not None
        ]
        return min(times) if times else self._wall()

    async def finish_running(self, timeout: float) -> None:
        """Give runs in progress `timeout` seconds to end, then cancel them.

        A step stopped between its post and its marker write posts again after
        the restart.
        """
        tasks = {
            step._task
            for steps in self.loops.values()
            for step in steps
            if step.running
        }
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        self.cancel_running()

    def cancel_running(self) -> None:
        """Stop runs left in the background (the cog is being unloaded)."""
        for steps in self.loops.values():
            for step in steps:
                if step.running:
                    step._task.cancel()
