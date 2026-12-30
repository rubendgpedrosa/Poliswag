import asyncio
import json
import os
import re
import time
from pathlib import Path

import discord

from modules.cached_bool_setting import CachedBoolSetting
from modules.config import Config
from modules.embeds import status_embed
from modules.http_client import fetch_data
from modules.logging_mixin import LoggingMixin
from modules.owner_alert import (
    log_delivery_failure,
    log_delivery_ok,
    notify_owner,
    outbox_for,
)
from modules.scanner_notice import post_scanner_status
from modules.state_store import StateFile, still_running
from modules.utility import describe_error


class StackRecovery(LoggingMixin):
    """Recovery for a map that stopped scanning, aimed at what actually broke.

    Every tick sorts the scanner into one problem (see _diagnose), and each
    gets its own answer:

    - phone: no workers in rotom-ng and the phone says it's broken (the
      PoliSnatch loader or Pokémon GO not running). Bring the game, or the
      loader, to the front.
    - game_updated: the installed Pokémon GO is not the build the phone last
      scanned with (a Play Store update the PoliSnatch release doesn't support
      yet, 2026-11-09). Nothing to restart: the mods and the owner are told
      at once.
    - stack: Dragonite or rotom-ng doesn't answer. Recreate them, then
      restart the phone's apps so they reconnect to the fresh rotom-ng.
    - link: no workers in rotom-ng but the phone is healthy. The loader
      reconnects by itself (2026-09-28: back within a minute), so only the
      last rung acts.
    - no_data: workers connected but nothing scanning (accounts, the game's
      servers). A restart can't fix that: tell the mods and wait.
    - unreachable: adb can't reach the phone. Nothing can be restarted
      remotely: tell the mods.

    Rungs are timed from the start of the episode (5 and 15 min), each used
    at most once. The whole of it — recreate + phone apps — is the last
    rung for anything restartable. After that it only waits; no device
    reboot is ever triggered. db/golbat/map containers are left alone.
    """

    # Seconds into an episode before each rung — ordered, one each.
    RECOVERY_LADDER = (300, 900)
    # A Dragonite or rotom-ng silent this long is recreated on its own.
    DEAD_AFTER = 900
    # 0 workers in rotom-ng this long: Dragonite's "in use" count is stale.
    STALE_USE_AFTER = 1800
    # Extra waits for a recreated service to answer before the phone's apps.
    SETTLE_CHECKS = 3
    # Lets rotom-ng come up before the phone's apps try to reach it.
    DEVICE_AFTER_CONTAINERS = 15
    # docker compose can take a while pulling/recreating; don't hang the loop.
    RECREATE_TIMEOUT = 180

    # What each problem gets at each rung: "apps" restarts the phone's apps,
    # "full" recreates the containers and then restarts the apps, None waits.
    ACTIONS = {
        "phone": ("apps", "full"),
        "stack": ("full", "full"),
        "link": (None, "full"),
        "no_data": (None, None),
        "unreachable": (None, None),
        # A Play Store update to a game build PoliSnatch doesn't support yet:
        # nothing to restart; the owner is told at once (_announce_game_update).
        "game_updated": (None, None),
    }
    # Why the map is down, for the mods: the state, not the mechanics.
    CAUSES = {
        "phone": "o jogo ou o PoliSnatch parou no telemóvel",
        "stack": "o scanner deixou de responder",
        "link": "o telemóvel não volta a ligar ao scanner",
    }

    def __init__(self, poliswag):
        self.poliswag = poliswag
        self._red_since: float | None = None
        # Rungs used in the current episode (0..len(RECOVERY_LADDER)).
        self._recovery_attempts: int = 0
        # A "waiting" notice (no_data / unreachable) went out this episode.
        self._wait_announced: bool = False
        self._session_wait_announced = False
        self._session_guard_deferred = False
        # Since when each service gave no answer / rotom-ng had no worker.
        self._silent_since: dict[str, float] = {}
        self._no_workers_since: float | None = None
        # Only True while no Pokemon reach the database: the timed exceptions
        # below never restart a map that is still scanning.
        self._data_stale = False
        self._dead_services: list[str] = []
        self._unreadable = False
        self._game_update_reason = ""
        self._game_update_announced = False
        self._game_update_owner_told = False
        self._auto_recreate_setting = CachedBoolSetting(
            poliswag, "auto_recreate_enabled"
        )
        # The episode survives a restart: without it a deploy in the middle
        # of an outage started the ladder again from zero, ran its rungs a
        # second time and told the mods "em baixo há 5 min" once more.
        self._state = StateFile("stack-recovery", self._log)
        saved = self._state.load()
        if saved.get("red_since") and still_running(saved):
            self._red_since = float(saved["red_since"])
            self._recovery_attempts = int(saved.get("attempts") or 0)
            self._wait_announced = bool(saved.get("wait_announced"))
            self._session_wait_announced = bool(saved.get("session_wait_announced"))
            self._game_update_announced = bool(saved.get("game_update_announced"))
            self._game_update_owner_told = bool(
                saved.get("game_update_owner_told", self._game_update_announced)
            )
            self._game_update_reason = str(saved.get("game_update_reason") or "")

    def _remember(self) -> None:
        """Write the episode down (nothing while the map scans)."""
        if self._red_since is None:
            self._state.save({})
            return
        self._state.save(
            {
                "red_since": self._red_since,
                "attempts": self._recovery_attempts,
                "wait_announced": self._wait_announced,
                "session_wait_announced": self._session_wait_announced,
                "game_update_announced": self._game_update_announced,
                "game_update_owner_told": self._game_update_owner_told,
                "game_update_reason": self._game_update_reason,
                "seen_at": time.time(),
            }
        )

    async def get_auto_recreate_enabled(self) -> bool:
        return await self._auto_recreate_setting.get()

    async def observe(
        self,
        all_red: bool | None,
        workers: int | None,
        data_stale: bool = False,
    ) -> bool:
        """Advance the recovery ladder one tick.

        ``all_red`` is Dragonite's view (every worker down; None when it
        didn't answer), ``workers`` the phone's workers in rotom-ng (None when
        it didn't answer). ``data_stale`` says no Pokemon reach the database.
        Returns True when a rung ran and succeeded.
        """
        self._data_stale = data_stale
        try:
            return await self._observe(all_red, workers)
        finally:
            self._remember()

    async def _observe(self, all_red: bool | None, workers: int | None) -> bool:
        now = time.time()
        self._track(now, all_red, workers)
        problem = await self._diagnose(all_red, workers)

        if problem is None:
            # Mods saw a post about it, so they hear it came back too;
            # otherwise the last word in the channel is "em baixo".
            if self._red_since is not None and (
                self._recovery_attempts
                or self._wait_announced
                or self._session_wait_announced
                or self._game_update_announced
                # A notice still on its way counts: the recovery follows it.
                or outbox_for(self.poliswag).pending(f"stack:{self._red_since}:")
            ):
                await self._announce_recovered(now - self._red_since)
            self._red_since = None
            self._recovery_attempts = 0
            self._wait_announced = False
            self._session_wait_announced = False
            self._game_update_announced = False
            self._game_update_owner_told = False
            if workers:
                await self.poliswag.device_manager.remember_working_version()
            return False

        if self._red_since is None:
            self._red_since = now

        if problem == "game_updated" and not (
            self._game_update_announced and self._game_update_owner_told
        ):
            await self._announce_game_update()

        if not await self.get_auto_recreate_enabled():
            return False

        elapsed = now - self._red_since
        due = sum(1 for t in self.RECOVERY_LADDER if elapsed >= t)
        if due <= self._recovery_attempts:
            return False

        action = self.ACTIONS[problem][due - 1]
        if action is None:
            if problem in ("no_data", "unreachable") and not self._wait_announced:
                if await self._announce_waiting(problem, elapsed):
                    self._wait_announced = True
            return False

        # Rungs whose time has passed are spent, so a late first action
        # (e.g. at 15 min) doesn't fire the next rung on the following tick.
        self._log(
            f"Map down for {int(elapsed // 60)} min ({problem}) — running "
            f"'{action}' recovery (rung {due}/{len(self.RECOVERY_LADDER)})",
            "INFO",
        )
        ok = await self._recover(action)
        if self._session_guard_deferred:
            # An account guard is a deferral, not a spent recovery attempt.
            # Recheck on the next tick so a genuine empty window can be used.
            return False
        self._recovery_attempts = due
        await self._announce(problem, elapsed, ok)
        return ok

    def _track(self, now: float, all_red: bool | None, workers: int | None) -> None:
        for service, silent in (
            ("dragonite", all_red is None),
            ("rotom-ng", workers is None),
        ):
            if silent:
                self._silent_since.setdefault(service, now)
            else:
                self._silent_since.pop(service, None)
        if workers != 0:
            self._no_workers_since = None
        elif self._no_workers_since is None:
            self._no_workers_since = now

    async def _diagnose(self, all_red: bool | None, workers: int | None):
        """The current problem (see the class docstring), or None if scanning."""
        if all_red is None or workers is None:
            return "stack"
        if workers == 0:
            # Only now is the phone asked: it's the one case where the answer
            # decides between restarting its apps and waiting.
            state, reason = await self.poliswag.device_manager.phone_health()
            self._log(f"No workers in rotom-ng; phone {state}: {reason}", "INFO")
            if state == "game_updated":
                self._game_update_reason = reason
            return {
                "broken": "phone",
                "unreachable": "unreachable",
                "game_updated": "game_updated",
            }.get(state, "link")
        if all_red:
            return "no_data"
        return None

    async def _recover(self, action: str) -> bool:
        """'apps' restarts the phone's apps; 'full' recreates the containers
        first (only the dead one, when one stopped answering). The phone runs
        even if the containers failed."""
        self._session_guard_deferred = False
        self._dead_services = []
        if Config.IS_PRODUCTION and not await self._sessions_allow_reset(
            phone_only=action == "apps"
        ):
            self._session_guard_deferred = True
            return False
        containers_ok = True
        if action == "full":
            containers_ok = await self.recreate_services(self._dead_services or None)
            await asyncio.sleep(self.DEVICE_AFTER_CONTAINERS)
            # The restarted controller may already have logged accounts in
            # during those 15s. Do not then reset their phone apps as well.
            if Config.IS_PRODUCTION and not await self._sessions_after_recreate():
                return containers_ok
        device_ok = await self.poliswag.device_manager.restart_scanner_apps()
        return containers_ok and device_ok

    async def _sessions_after_recreate(self) -> bool:
        """The second check, silent: wait (bounded) for the recreated services
        to answer before deciding about the phone."""
        for _ in range(self.SETTLE_CHECKS):
            if await self._sessions_allow_reset(announce=False):
                return True
            if not self._unreadable:
                return False
            await asyncio.sleep(self.DEVICE_AFTER_CONTAINERS)
        return await self._sessions_allow_reset(announce=False)

    async def _sessions_allow_reset(
        self, phone_only: bool = False, announce: bool = True
    ) -> bool:
        """Fresh direct counts; an unavailable endpoint is never a zero.

        `phone_only` (the "apps" rung, which never touches Dragonite): with no
        Rotom worker in use there is no live session on the phone to protect,
        whatever Dragonite still counts as in use. On 2026-11-09 Dragonite
        held 87 accounts waiting for a worker that no longer existed, and the
        guard deferred every phone action for five hours.

        Two exceptions, both timed: a service silent for DEAD_AFTER may be
        recreated alone if what the other one says is zero (self._dead_services),
        and a count left over after STALE_USE_AFTER without any worker in
        rotom-ng no longer blocks."""
        self._unreadable = False
        try:
            accounts = await fetch_data("account_status", log_fn=self._log, timeout=5)
            devices = await fetch_data("device_status", log_fn=self._log, timeout=5)
            count = accounts.get("in_use") if isinstance(accounts, dict) else None
            rows = devices.get("devices") if isinstance(devices, dict) else None
            if type(count) is not int or count < 0:
                count = None
            worker_counts = None
            if isinstance(rows, list):
                worker_counts = [row.get("worker_in_use_count") for row in rows]
                if any(type(n) is not int or n < 0 for n in worker_counts):
                    worker_counts = None
            if count is None or worker_counts is None:
                self._unreadable = True
                dead = self._dead_for_long(accounts, devices)
                # Only a silent service is excused; one that answers must say 0.
                if (
                    not phone_only
                    and dead
                    and ("dragonite" in dead or count == 0)
                    and ("rotom-ng" in dead or worker_counts is not None)
                    and (worker_counts is None or sum(worker_counts) == 0)
                ):
                    self._dead_services = dead
                    return True
                raise ValueError(
                    "account or device usage is unavailable"
                    if count is None
                    else "Rotom worker usage is unavailable"
                )
            if sum(worker_counts) == 0:
                if count == 0 or phone_only:
                    return True
                since = self._no_workers_since
                if (
                    self._data_stale
                    and since is not None
                    and time.time() - since >= self.STALE_USE_AFTER
                ):
                    self._log(
                        f"Ignoring {count} account(s) in use: no worker in rotom-ng "
                        f"for {int((time.time() - since) // 60)} min",
                        "INFO",
                    )
                    return True
            else:
                self._no_workers_since = None
            reason = f"{count} account(s), {sum(worker_counts)} worker(s) still in use"
        except Exception as error:
            self._unreadable = self._unreadable or not isinstance(error, ValueError)
            reason = str(error)
        if not announce:
            return False
        self._log(
            f"Scanner reset deferred to preserve account sessions: {reason}", "INFO"
        )
        if not self._session_wait_announced:
            episode = self._red_since

            def told():
                if self._red_since == episode:
                    self._session_wait_announced = True

            if await self._notify(
                "🟠 Reinício do scanner adiado",
                "Ainda há contas em utilização ou não consegui confirmar que "
                "todas as sessões terminaram. O reinício fica adiado para evitar "
                "novas autenticações. Vou voltar a verificar.",
                discord.Color.orange(),
                key="deferred",
                on_sent=told,
            ):
                told()
        return False

    def _dead_for_long(self, accounts, devices) -> list[str]:
        """The services that gave no answer now nor for DEAD_AFTER before.

        None while Pokemon still arrive (or their age is unknown): an API the
        bot cannot read is not a dead scanner."""
        if not self._data_stale:
            return []
        now = time.time()
        return [
            service
            for service, answer in (("dragonite", accounts), ("rotom-ng", devices))
            if answer is None
            and now - self._silent_since.get(service, now) >= self.DEAD_AFTER
            and service in Config.RECREATE_SERVICES.split()
        ]

    async def _announce(self, problem: str, elapsed: float, ok: bool) -> None:
        title = f"🔴 Mapa em baixo há {int(elapsed // 60)} min"
        cause = f"Causa: {self.CAUSES[problem]}.\n"
        attempt = self._recovery_attempts
        if attempt >= len(self.RECOVERY_LADDER):
            description = (
                "Última tentativa de recuperação automática feita. "
                "Se não voltar, é preciso intervir manualmente."
            )
        else:
            minutes = max(0, int((self.RECOVERY_LADDER[attempt] - elapsed) // 60))
            description = (
                "Tentativa de recuperação automática feita. "
                f"Se não voltar, nova tentativa daqui a **{minutes} min**."
            )
        if not ok:
            description = f"A recuperação automática deu erro.\n{description}"
        await self._notify(
            title,
            cause + description,
            discord.Color.orange() if ok else discord.Color.red(),
            key=f"rung{attempt}",
        )

    async def _announce_game_update(self) -> None:
        """Right away, to the mods and the owner, once each: the cause and
        the fix. What Discord refused is sent again on the next pass."""
        text = (
            f"{self._game_update_reason}.\n"
            "A Play Store atualizou o Pokémon GO e a release do PoliSnatch ainda "
            'não suporta esta versão (o loader mostra "Unsupported"). Reiniciar '
            "não resolve: é preciso publicar uma release do PoliSnatch para esta "
            "versão, ou repor a versão anterior no telemóvel."
        )
        episode = self._red_since

        def mods_told():
            if self._red_since == episode:
                self._game_update_announced = True

        if not self._game_update_announced and await self._notify(
            "🔴 Mapa em baixo: o jogo foi atualizado",
            text,
            discord.Color.red(),
            key="game",
            on_sent=mods_told,
        ):
            mods_told()
        if self._game_update_owner_told:
            return

        async def send():
            try:
                sent = await notify_owner(
                    self.poliswag,
                    text,
                    title="🔴 Scanner: jogo atualizado",
                    tag="game-update",
                )
            except Exception as error:
                self._log(f"Owner game-update alert failed: {describe_error(error)}")
                return False
            if sent and self._red_since == episode:
                self._game_update_owner_told = True
                self._remember()
            return sent

        await outbox_for(self.poliswag).deliver(
            "owner", f"stack:{episode}:owner-game", send
        )

    async def _announce_waiting(self, problem: str, elapsed: float) -> bool:
        minutes = int(elapsed // 60)
        episode = self._red_since

        def told():
            if self._red_since == episode:
                self._wait_announced = True

        if problem == "no_data":
            return await self._notify(
                f"🟠 Mapa sem dados há {minutes} min",
                "O telemóvel está ligado ao scanner, mas não chegam dados "
                "(contas ou servidores do jogo). Reiniciar não resolve; "
                "fico à espera.",
                discord.Color.orange(),
                key="wait",
                on_sent=told,
            )
        return await self._notify(
            f"🔴 Mapa em baixo há {minutes} min",
            "Não consigo chegar ao telemóvel (desligado ou sem rede). "
            "É preciso intervir manualmente.",
            discord.Color.red(),
            key="wait",
            on_sent=told,
        )

    async def _announce_recovered(self, red_duration: float) -> None:
        await self._notify(
            "🟢 Mapa de volta",
            f"Voltou ao normal após **{int(red_duration // 60)} min** em baixo.",
            discord.Color.green(),
            key="recovered",
        )

    async def recreate_services(self, only: list[str] | None = None) -> bool:
        """Run docker compose up -d --force-recreate on the scanner services
        (`only`: just these)."""
        services = only or Config.RECREATE_SERVICES.split()
        cmd = [
            "docker-compose",
            "-f",
            Config.UNOWNHASH_COMPOSE_FILE,
        ]
        staged = Path(Config.UNOWNHASH_COMPOSE_FILE).with_name(
            "scanner-updates.staged.json"
        )
        try:
            if staged.exists():
                images = json.loads(staged.read_text())["services"]
                # Root-owned file contains only immutable image references.
                # Invalid staging must not prevent ordinary guarded recovery.
                if (
                    isinstance(images, dict)
                    and images
                    and all(
                        name in {"dragonite", "admin", "golbat", "rotom-ng"}
                        and isinstance(options, dict)
                        and set(options) == {"image"}
                        and isinstance(options["image"], str)
                        and re.search(r"@sha256:[0-9a-f]{64}$", options["image"])
                        for name, options in images.items()
                    )
                ):
                    cmd += ["-f", str(staged)]
        except (OSError, ValueError, KeyError, TypeError):
            self._log("Ignoring invalid scanner update staging file", "INFO")
        cmd += [
            "up",
            "-d",
            "--force-recreate",
            # Only these services: compose otherwise also recreates any
            # dependency whose config drifted, and on 2026-09-26 that
            # recreated the database (db) with a new port binding mid-recovery.
            "--no-deps",
            # Images were downloaded beforehand. Recovery never discovers an
            # unreviewed mutable-tag build while bringing the scanner back.
            "--pull",
            "never",
        ] + services

        if not Config.IS_PRODUCTION:
            self._log(f"[DEV] Would run: {' '.join(cmd)}", "INFO")
            return True

        # The stack's compose file interpolates ${PWD} in its bind-mount
        # sources. cwd alone doesn't update the PWD env var for a subprocess,
        # so set both — otherwise a recreate mounts blank paths and dragonite
        # comes up without its config.
        stack_dir = os.path.dirname(Config.UNOWNHASH_COMPOSE_FILE)
        env = {**os.environ, "PWD": stack_dir}

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=stack_dir,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=self.RECREATE_TIMEOUT
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                self._log(f"Recreate timed out after {self.RECREATE_TIMEOUT}s")
                return False
            output = stdout.decode().strip()
            if proc.returncode != 0:
                self._log(f"Recreate failed (rc={proc.returncode}): {output[-500:]}")
                return False
            self._log(f"Recreated services: {' '.join(services)}", "INFO")
            return True
        except Exception as e:
            self._log(f"Error recreating services: {e}")
            return False

    async def _notify(
        self,
        title: str,
        description: str,
        color: discord.Color,
        *,
        key: str | None = None,
        on_sent=None,
    ) -> bool:
        """True once the mod channel has the notice. A slow send goes on in
        the background (see Outbox) and calls `on_sent` when it lands."""

        async def send():
            try:
                channel = self.poliswag.MOD_CHANNEL
                if not channel:
                    return False
                embed = status_embed(title, description, color=color)
                await post_scanner_status(self.poliswag, channel, embed)
            except Exception as e:
                log_delivery_failure(
                    self.poliswag,
                    "Scanner notice",
                    f'Failed to send stack recovery notification "{title}"',
                    e,
                )
                return False
            log_delivery_ok(self.poliswag, "Scanner notice")
            if on_sent:
                on_sent()
                self._remember()
            return True

        return bool(
            await outbox_for(self.poliswag).deliver(
                "card", f"stack:{self._red_since}:{key or title}", send
            )
        )
