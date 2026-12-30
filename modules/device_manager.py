import asyncio
import json
import time
from pathlib import Path

from modules.cached_bool_setting import CachedBoolSetting
from modules.config import Config
from modules.embeds import status_embed
from modules.logging_mixin import LoggingMixin
from modules.owner_alert import log_delivery_failure, log_delivery_ok, outbox_for
from modules.scanner_notice import incident_open, post_scanner_status
from modules.state_store import StateFile, still_running


class DeviceManager(LoggingMixin):
    """Manages ADB interactions with the configured Android device."""

    # How long the device must be continuously offline before alerting.
    OFFLINE_BEFORE_ALERT = 900  # 15 minutes offline before acting

    # Wi-Fi watchdog. A wedged wlan reads as "connected" but passes no traffic
    # (2026-11-10: after a reboot the phone stayed associated to a stale BSSID
    # for ~2 h, "wificond: Scan is not started", no DNS, adb timeouts). The
    # heal is a radio toggle -- supplicant then re-associates to the best BSSID
    # -- never a reboot.
    WIFI_DEAD_AFTER = 3  # consecutive dead checks (~3 min at the 60 s tick)
    WIFI_OFF_SECONDS = 3  # radio off time inside the toggle
    WIFI_HEAL_SETTLE = 20  # seconds to wait after the toggle before re-checking
    # One command for the whole toggle, detached on the phone: adb comes in
    # over this same Wi-Fi, so nothing sent after "disable" can arrive. The
    # first second lets adb answer before the radio goes off.
    WIFI_TOGGLE = (
        "su -c 'setsid sh -c "
        f'"sleep 1; svc wifi disable; sleep {WIFI_OFF_SECONDS}; svc wifi enable" '
        "</dev/null >/dev/null 2>&1 &'"
    )

    POGO_PACKAGE = "com.nianticlabs.pokemongo"

    # PoliSnatch is the MITM since 2026-10-31 (Aegis retired): its loader
    # injects the release into a fresh game process and reconnects by
    # itself. A release supports one game build; a Play Store update to an
    # unsupported build leaves the loader showing "Unsupported" (2026-11-09).
    POLISNATCH_PACKAGE = "pt.leiria.deviceinfo"
    # Let the phone settle after bringing an app to the front.
    APP_RESTART_SETTLE = 5
    # How often a scanning phone's game version is re-read and remembered.
    VERSION_REMEMBER_EVERY = 3600

    def __init__(self, poliswag):
        self.poliswag = poliswag
        self._offline_since: float | None = None
        self._last_notification_time: float = 0
        self._auto_reboot_setting = CachedBoolSetting(poliswag, "auto_reboot_enabled")
        self._version_read_at: float = 0
        # True once ADB failed to answer in the health pass under way.
        self._adb_silent = False
        self._wifi_dead_streak = 0
        self._wifi_heal_announced = False
        self._wifi_episode = 0
        self._wifi_unreachable_logged = False
        # The scanner card says "ainda em baixo" and waits for the link.
        self._wifi_card_open = False
        # The offline episode survives a restart, so the 15 minutes before
        # the first alert are not counted again and the mods still hear the
        # phone came back.
        self._state = StateFile("device", self._log)
        saved = self._state.load()
        if still_running(saved):
            since = saved.get("offline_since")
            self._offline_since = float(since) if since else None
            self._last_notification_time = float(
                saved.get("last_notification_time") or 0
            )
            self._wifi_heal_announced = bool(saved.get("wifi_heal_announced"))
            self._wifi_card_open = bool(saved.get("wifi_card_open"))

    def _remember(self) -> None:
        """Write the open episode down (nothing while the phone is fine)."""
        if self._offline_since is None and not self._wifi_heal_announced:
            self._state.save({})
            return
        self._state.save(
            {
                "offline_since": self._offline_since,
                "last_notification_time": self._last_notification_time,
                "wifi_heal_announced": self._wifi_heal_announced,
                "wifi_card_open": self._wifi_card_open,
                "seen_at": time.time(),
            }
        )

    async def get_auto_reboot_enabled(self) -> bool:
        return await self._auto_reboot_setting.get()

    async def _adb(self, *args, timeout: int = 15) -> tuple[str, str, int]:
        """Run a raw ``adb`` invocation. Returns (stdout, stderr, returncode).

        Raises RuntimeError if the command exceeds ``timeout``.
        """
        proc = await asyncio.create_subprocess_exec(
            "adb",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"Comando ADB expirou após {timeout}s") from None
        return stdout.decode().strip(), stderr.decode().strip(), proc.returncode

    async def _device_state(self, device: str) -> str:
        """adb's reported state for ``device`` ('device', 'unauthorized',
        'offline'), or '' when it can't be determined. Never raises."""
        try:
            stdout, _, rc = await self._adb("-s", device, "get-state", timeout=8)
        except RuntimeError as e:
            self._log(f"Could not read ADB state for {device}: {e}")
            return ""
        return stdout if rc == 0 else ""

    async def _recover_session(self, device: str) -> None:
        """Clear a stale/unauthorized adb session and re-handshake.

        A device that flaps its connection commonly lingers as
        'unauthorized'/'offline'; a plain ``adb connect`` won't clear that, but
        the full ``disconnect → kill-server → start-server → connect`` cycle
        reliably promotes it back to 'device'. Best-effort: individual step
        failures are logged, not raised, so ``run`` can still attempt the
        command afterwards.
        """
        self._log(f"ADB session for {device} not ready — re-handshaking", "INFO")
        for cmd in (
            ("disconnect", device),
            ("kill-server",),
            ("start-server",),
            ("connect", device),
        ):
            try:
                await self._adb(*cmd, timeout=10)
            except RuntimeError as e:
                self._log(f"ADB recovery step '{' '.join(cmd)}' failed: {e}")

    def start_pass(self) -> None:
        """A new health pass: ADB gets another chance (see run)."""
        self._adb_silent = False

    async def run(self, *args, timeout: int = 15) -> tuple[str, str, int]:
        """Connect to the configured ADB device and run a command.

        Returns (stdout, stderr, returncode).
        Raises RuntimeError if ADB_DEVICE is not configured or adb is unavailable.

        If the device is reachable but its session is stale ('unauthorized' /
        'offline' — the usual aftermath of the device flapping its connection),
        a one-shot re-handshake is attempted before running the command, so a
        recoverable session never blocks a command that depends on it.

        After a command that timed out, the rest of the health pass gets an
        error at once: each wait is up to 78 s, and the map check that
        follows waits behind them.
        """
        device = Config.ADB_DEVICE
        if not device:
            raise RuntimeError("ADB_DEVICE não está configurado no .env")

        if self._adb_silent:
            raise RuntimeError("Comando ADB expirou antes, nesta passagem")

        try:
            # connect is idempotent — safe on every call
            await self._adb("connect", device, timeout=10)

            if await self._device_state(device) != "device":
                await self._recover_session(device)

            return await self._adb("-s", device, *args, timeout=timeout)
        except RuntimeError:
            self._adb_silent = True
            raise

    async def restart_scanner_apps(self) -> bool:
        """The phone rung for PoliSnatch: put the game in front, or start the
        loader when the game is gone.

        PoliSnatch's runbook (CURRENT-RUNTIME.md): a game killed in the
        background comes back by bringing it to the front, and the loader
        reconnects it; with no game at all, the loader (which reconnects
        automatically) starts it. The game is never force-stopped here: a
        Connect is the loader's job and parks every account.
        """
        try:
            stdout, _, rc = await self.run(
                "shell", f"pidof {self.POGO_PACKAGE}", timeout=15
            )
            package = self.POGO_PACKAGE if stdout.strip() else self.POLISNATCH_PACKAGE
            stdout, stderr, rc = await self.run(
                "shell",
                f"monkey -p {package} -c android.intent.category.LAUNCHER 1",
                timeout=20,
            )
            if rc != 0 or "aborted" in f"{stdout} {stderr}".lower():
                self._log(f"Bringing {package} to the front failed (rc={rc})")
                return False
            await asyncio.sleep(self.APP_RESTART_SETTLE)
            return True
        except RuntimeError as e:
            self._log(f"Scanner app restart failed: {e}")
            return False

    async def phone_health(self) -> tuple[str, str]:
        """('healthy' | 'broken' | 'game_updated' | 'unreachable', reason).

        'game_updated' means the installed Pokémon GO is not the build the
        phone last scanned with: the Play Store updated it and the PoliSnatch
        release does not support it yet. Restarting anything cannot help;
        a release for the new build (or the old build back) can.
        """
        command = (
            f"l=$(pidof {self.POLISNATCH_PACKAGE}); g=$(pidof {self.POGO_PACKAGE}); "
            'echo "loader=$l"; echo "pogo=$g"; '
            f"dumpsys package {self.POGO_PACKAGE} | grep -m1 versionName; true"
        )
        try:
            stdout, stderr, rc = await self.run("shell", command, timeout=20)
        except RuntimeError as e:
            return "unreachable", str(e)
        fields = {}
        for line in stdout.splitlines():
            key, _, value = line.strip().partition("=")
            if key in ("loader", "pogo", "versionName"):
                fields[key] = value.strip()
        if rc != 0 or "loader" not in fields:
            return "unreachable", (stderr or stdout or f"adb rc={rc}").strip()
        version = fields.get("versionName", "")
        known = self.working_game_version()
        if version and known and version != known:
            return (
                "game_updated",
                f"Pokémon GO {version} instalado; o scanner funcionava com {known}",
            )
        if not fields.get("loader"):
            return "broken", "PoliSnatch loader is not running"
        if not fields.get("pogo"):
            return "broken", "Pokémon GO is not running"
        return "healthy", f"PoliSnatch and Pokémon GO {version} running"

    def _version_file(self):
        return Path(Config.SCANNER_GAME_VERSION_FILE)

    def working_game_version(self) -> str:
        """The game build the phone last scanned with, or ''."""
        try:
            data = json.loads(self._version_file().read_text())
            return str(data.get("version") or "")
        except (OSError, ValueError, AttributeError):
            return ""

    async def remember_working_version(self) -> None:
        """While the map scans, record the phone's game build (hourly)."""
        now = time.time()
        if now - self._version_read_at < self.VERSION_REMEMBER_EVERY:
            return
        self._version_read_at = now
        try:
            stdout, _, rc = await self.run(
                "shell",
                f"dumpsys package {self.POGO_PACKAGE} | grep -m1 versionName",
                timeout=20,
            )
        except RuntimeError:
            return
        version = stdout.strip().partition("=")[2].strip()
        if rc != 0 or not version or version == self.working_game_version():
            return
        path = self._version_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": version, "at": int(now)}))
        self._log(f"Scanner game version recorded: {version}", "INFO")

    def _next_notify_interval(self, offline_duration: float) -> float:
        """Escalating gap between repeated offline notifications."""
        if offline_duration < 6 * 3600:
            return 3600  # every 1 h for the first 6 h offline
        return 6 * 3600  # every 6 h after that

    async def alert_if_offline(self) -> bool:
        """Alert when Rotom reports the device offline long enough.

        The red-map ladder (StackRecovery) is the primary self-healing path;
        this watchdog covers the case where the worker-status endpoint is
        unreachable (no red signal) but the device itself is gone. It never
        reboots automatically — it only raises an alert so a human can act.
        While Rotom itself does not answer, an episode neither starts nor ends.

        Notification cadence:
        - First alert at OFFLINE_BEFORE_ALERT (15 min).
        - Repeated every 1 h while offline < 6 h, then every 6 h.
        """
        try:
            return await self._alert_if_offline()
        finally:
            self._remember()

    async def _alert_if_offline(self) -> bool:
        if not Config.ADB_DEVICE or not await self.get_auto_reboot_enabled():
            return False

        device_alive = await self.poliswag.account_monitor.is_device_connected()
        if device_alive is None:
            return False  # Rotom did not answer: that says nothing of the phone
        now = time.time()

        if device_alive:
            # Only if mods were told it was offline: close that thread.
            since = self._offline_since
            told = self._last_notification_time or outbox_for(self.poliswag).pending(
                f"device:offline:{since}:"
            )
            if told and since is not None:

                def closed():
                    if self._offline_since == since:
                        self._offline_since = None
                        self._last_notification_time = 0

                if not await self._notify(
                    f"🟢 Telemóvel do scanner de volta online após "
                    f"**{int((now - since) // 60)} min** offline.",
                    key=f"online:{since}",
                    on_sent=closed,
                ):
                    return False  # try again next pass
            self._offline_since = None
            self._last_notification_time = 0
            return False

        if self._offline_since is None:
            self._offline_since = now
            return False

        offline_duration = now - self._offline_since

        if offline_duration < self.OFFLINE_BEFORE_ALERT:
            return False

        # Escalating throttle between repeated alerts (first one fires immediately).
        since_last_notify = now - self._last_notification_time
        if (
            self._last_notification_time > 0
            and since_last_notify < self._next_notify_interval(offline_duration)
        ):
            return False

        self._log("Device offline — no auto-reboot, alerting for manual action", "INFO")
        since = self._offline_since

        def told():
            if self._offline_since == since:
                self._last_notification_time = now

        if await self._notify(
            f"⚠️ Telemóvel do scanner offline há "
            f"**{int(offline_duration // 60)} min** — precisa de intervenção manual.",
            key=f"offline:{since}:{self._last_notification_time}",
            on_sent=told,
        ):
            told()
        return True

    async def wifi_link_ok(self) -> bool | None:
        """Whether the phone's wlan is up AND the gateway answers from it.

        None when adb can't reach the phone at all (left to alert_if_offline).
        An associated-but-wedged link passes "Wifi is connected" but fails the
        ping, which is exactly the dead-wifi case this watchdog exists for.
        """
        command = (
            'cmd wifi status 2>/dev/null | grep -q "Wifi is connected"'
            " && ping -c 1 -W 2 192.168.1.1 >/dev/null 2>&1"
            " && echo UP || echo DOWN"
        )
        try:
            stdout, _, rc = await self.run("shell", command, timeout=15)
        except RuntimeError as e:
            # Once per unreachable spell; the offline alert covers the phone.
            if not self._wifi_unreachable_logged:
                self._wifi_unreachable_logged = True
                self._log(f"Wi-Fi link check failed: {e}", "WARNING")
            return None
        if rc != 0:
            return None
        self._wifi_unreachable_logged = False
        return stdout.strip().endswith("UP")

    async def _heal_wifi(self) -> bool:
        """Toggle the radio so supplicant re-associates to the best BSSID.

        Root is needed for svc on this build (Magisk su is present), hence
        `su -c`. Returns whether the link is up again after settling.
        """
        self._log("Wi-Fi link dead — toggling the radio (svc wifi)", "WARNING")
        try:
            await self.run("shell", self.WIFI_TOGGLE, timeout=10)
            await asyncio.sleep(self.WIFI_OFF_SECONDS + self.WIFI_HEAL_SETTLE)
        except RuntimeError as e:
            self._log(f"Wi-Fi heal failed: {e}", "ERROR")
            return False
        return bool(await self.wifi_link_ok())

    async def ensure_wifi(self) -> None:
        """Per-tick Wi-Fi liveness watchdog for the scanning phone.

        After WIFI_DEAD_AFTER consecutive dead checks the radio is toggled
        once per episode and the mod channel hears about it; a reboot is
        never sent automatically. adb-unreachable is not handled here.
        """
        try:
            await self._ensure_wifi()
        finally:
            self._remember()

    async def _ensure_wifi(self) -> None:
        if not Config.ADB_DEVICE:
            return
        ok = await self.wifi_link_ok()
        if ok is None:
            self._wifi_dead_streak = 0  # only checks in a row count
            return
        if ok:
            self._wifi_dead_streak = 0
            self._wifi_heal_announced = False
            self._wifi_episode += 1
            if self._wifi_card_open:
                self._wifi_card_open = False
                if incident_open():  # "Mapa de volta" may have closed it
                    await self._announce_wifi_heal(True)
            return
        self._wifi_dead_streak += 1
        if self._wifi_dead_streak < self.WIFI_DEAD_AFTER:
            return
        healed = await self._heal_wifi()
        self._wifi_dead_streak = 0
        if not self._wifi_heal_announced:
            if await self._announce_wifi_heal(healed):
                self._wifi_heal_announced = True
                self._wifi_card_open = not healed
            elif outbox_for(self.poliswag).pending("device:wifi:"):
                self._wifi_card_open = not healed

    async def _announce_wifi_heal(self, healed: bool) -> bool:
        state = "recuperado" if healed else "ainda em baixo"
        episode = self._wifi_episode

        def told():
            if self._wifi_episode == episode:
                self._wifi_heal_announced = True

        return await self._notify(
            "📶 Wi-Fi do telemóvel do scanner morto — reiniciei o rádio Wi-Fi; "
            f"link {state}.",
            up=healed,
            key=f"wifi:{episode}:{healed}",
            on_sent=told,
        )

    async def _notify(
        self, message: str, *, key: str = "", up: bool | None = None, on_sent=None
    ) -> bool:
        """Post `message` as an embed in the mod channel; True once it is there.
        `up` True closes the scanner card's incident; None: a 🟢 message does.
        A slow send goes on in the background and calls `on_sent` when it lands.
        """

        async def send():
            try:
                channel = self.poliswag.MOD_CHANNEL
                if not channel:
                    return False
                await post_scanner_status(
                    self.poliswag,
                    channel,
                    status_embed("Telemóvel do scanner", message),
                    up=message.startswith("🟢") if up is None else up,
                )
            except Exception as e:
                log_delivery_failure(
                    self.poliswag,
                    "Scanner notice",
                    "Failed to send device notification",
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
                "card", f"device:{key or message}", send
            )
        )
