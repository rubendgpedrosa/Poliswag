"""Authenticated Grafana alerts to private owner Discord DMs (stdlib only)."""

import hashlib
import hmac
import json
import logging
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from scripts import dm_owner

# One batch at a time: each one reads and writes the state files.
_STATE_LOCK = threading.Lock()
MAX_BODY = 256 * 1024
MAX_STATE = 10000
RETENTION = 30 * 86400
STATE_PATH = (
    Path(__file__).resolve().parent.parent / "state/monitoring-discord-relay.json"
)
# Checks another alert already covers, so one incident is not reported twice:
# the origin map-data probe goes stale exactly when Poliswag's own
# "Mapa sem dados" (newest Pokémon row in the scanner database) fires.
COVERED_ELSEWHERE = ("/mapa-data/pokemon",)


def _host(labels):
    value = labels.get("host", labels.get("instance", ""))
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ValueError("missing host")
    try:
        parsed = urlsplit(value if "://" in value else "//" + value)
        host = (parsed.hostname or "").lower().rstrip(".")
        parsed.port  # Reject malformed port specifications.
    except ValueError:
        raise ValueError("invalid host") from None
    if (
        parsed.username
        or parsed.password
        or not (host == "pogoleiria.pt" or host.endswith(".pogoleiria.pt"))
    ):
        raise ValueError("host outside Pokemon GO route")
    return host


def _alerts(payload):
    if not isinstance(payload, dict):
        raise ValueError("expected object")
    alerts = payload.get("alerts")
    if not isinstance(alerts, list) or not 0 < len(alerts) <= 100:
        raise ValueError("expected 1 to 100 alerts")
    result = []
    for alert in alerts:
        if not isinstance(alert, dict) or alert.get("status") not in (
            "firing",
            "resolved",
        ):
            raise ValueError("invalid alert status")
        labels, annotations = alert.get("labels"), alert.get("annotations", {})
        if not isinstance(labels, dict) or not isinstance(annotations, dict):
            raise ValueError("invalid labels or annotations")
        if not all(
            isinstance(k, str) and isinstance(v, str) for k, v in labels.items()
        ):
            raise ValueError("invalid labels")
        if not all(
            isinstance(k, str) and isinstance(v, str) for k, v in annotations.items()
        ):
            raise ValueError("invalid annotations")
        host = _host(labels)
        fingerprint = alert.get("fingerprint")
        if fingerprint is not None and (
            not isinstance(fingerprint, str)
            or not fingerprint
            or len(fingerprint) > 1024
        ):
            raise ValueError("invalid fingerprint")
        identity = fingerprint or json.dumps(labels, sort_keys=True)
        key = hashlib.sha256((host + "|" + identity).encode()).hexdigest()
        result.append(
            {
                "key": key,
                "status": alert["status"],
                "host": host,
                "alertname": labels.get("alertname", "Alerta operacional"),
                "labels": labels,
                "annotations": annotations,
            }
        )
    return result


def _check_endpoint(value):
    """Show the probe endpoint without URL credentials, query or fragment."""
    try:
        parsed = urlsplit(value if "://" in value else "//" + value)
        host = parsed.hostname
        if not host:
            return ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{host}{port}{parsed.path}"[:200]
    except ValueError:
        return ""


def _duration(seconds):
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def _group_embed(alerts, opened=None, now=None):
    """Only display selected diagnostic labels, never arbitrary webhook fields.

    One embed per incident: firing checks are "• " lines, recovered ones
    "✅ " lines; the incident is recovered once every check is.
    """
    first = alerts[0]
    firing = any(alert["status"] == "firing" for alert in alerts)
    status = "Problema detetado" if firing else "Recuperado"
    hosts = ", ".join(sorted({alert["host"][:253] for alert in alerts}))
    header = (
        f"**Estado:** {status}\n**Serviço:** {hosts[:600]}\n"
        f"**Alerta:** {first['alertname'][:256]}\n"
        f"**Verificações:** {len(alerts)}\n"
    )
    if not firing and opened is not None and now is not None:
        header += f"**Duração:** {_duration(now - opened)}\n"
    # Reserve equal space for every affected check, even in a 100-alert batch.
    budget = (4096 - len(header) - len(alerts)) // len(alerts)
    lines = []
    for alert in alerts:
        labels = alert["labels"]
        details = [
            f"{name}={labels[name][:160]}"
            for name in ("vantage", "service", "check", "probe", "module")
            if labels.get(name)
        ]
        endpoint = _check_endpoint(labels.get("instance", ""))
        if endpoint:
            details.append(f"endpoint={endpoint}")
        summary = alert["annotations"].get("summary", "")
        description = alert["annotations"].get("description", "")
        detail = " · ".join(details + [v for v in (summary, description) if v])
        detail = detail or alert["alertname"]
        # A check is one line; escape newlines in values to keep the list readable.
        mark = "• " if alert["status"] == "firing" else "✅ "
        line = mark + " ".join(detail.split())
        lines.append(line if len(line) <= budget else line[: budget - 1] + "…")
    body = dm_owner.embed(header + "\n".join(lines), "PoGoLeiria — Monitorização")
    if not firing:
        body["color"] = RECOVERED_COLOR
    return body


RECOVERED_COLOR = 0x2ECC71


def _save(state_path, state):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".monitoring-relay-", dir=state_path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(state, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, state_path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _incidents_path(state_path):
    return state_path.with_name(state_path.stem + "-incidents.json")


def process_alerts(payload, *, send, state_path=STATE_PATH, now=None, edit=None):
    """Validate the full batch, deliver transitions, then atomically record each success.

    One Discord message per incident (an alert type, across services): the
    first firing check sends it, later checks and the recovery edit it
    (owner, 2026-11-15) when ``send`` returned a message reference and
    ``edit`` is given; otherwise each change goes out as a new message.
    ValueError means a rejected request; other exceptions mean retryable failure.
    The HTTP handler calls it under a lock to avoid concurrent state updates.
    """
    alerts = [
        alert
        for alert in _alerts(payload)
        if not any(
            path in _check_endpoint(alert["labels"].get("instance", ""))
            for path in COVERED_ELSEWHERE
        )
    ]
    now = time.time() if now is None else now
    state_path = Path(state_path)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not isinstance(state, dict) or any(
        not isinstance(v, dict)
        or v.get("status") not in ("firing", "resolved")
        or not isinstance(v.get("updated"), (int, float))
        for v in state.values()
    ):
        raise RuntimeError("invalid relay state")
    state = {k: v for k, v in state.items() if v["updated"] >= now - RETENTION}
    incidents_path = _incidents_path(state_path)
    try:
        incidents = json.loads(incidents_path.read_text())
        if not isinstance(incidents, dict):
            incidents = {}
    except (OSError, ValueError):
        incidents = {}
    changes = {}
    seen = set()
    for alert in alerts:
        key, status = alert["key"], alert["status"]
        if (key, status) in seen:
            continue
        seen.add((key, status))
        previous = state.get(key)
        if previous and previous["status"] == status:
            # Retain active alerts across long incidents without sending reminders.
            state[key]["updated"] = now
            continue
        if status == "resolved" and previous is None:
            continue
        changes.setdefault(alert["alertname"], []).append(alert)

    sent = 0
    for name, changed in changes.items():
        incident = incidents.get(name)
        if incident is not None:
            # A check whose "resolved" never arrived expires with its state
            # entry. With none left firing, this is a new incident (and DM).
            incident["checks"] = {
                k: v for k, v in incident["checks"].items() if k in state
            }
            if not any(c["status"] == "firing" for c in incident["checks"].values()):
                incident = None
        if incident is None:
            incident = {"opened": now, "message": None, "checks": {}}
        for alert in changed:
            incident["checks"][alert["key"]] = alert
        shown = list(incident["checks"].values())
        body = _group_embed(shown, incident.get("opened"), now)
        message = incident.get("message")
        if message and edit is not None:
            try:
                edit(message, body)
            except ValueError:
                raise
            except Exception:
                # The old message is gone or not editable: say it anew.
                message = send(body)
        else:
            message = send(body)
        incident["message"] = message or None
        for alert in changed:
            state[alert["key"]] = {"status": alert["status"], "updated": now}
        if any(alert["status"] == "firing" for alert in shown):
            incidents[name] = incident
        else:
            incidents.pop(name, None)
        if len(state) > MAX_STATE:
            state = dict(
                sorted(state.items(), key=lambda item: item[1]["updated"])[-MAX_STATE:]
            )
        # Save the complete delivered incident before attempting the next DM.
        _save(state_path, state)
        _save(incidents_path, incidents)
        sent += 1
    _save(state_path, state)
    return sent


def send_discord(body):
    """Post the embed; returns where it went, so a later change can edit it."""
    env = dm_owner.read_env(dm_owner.ENV_FILE)
    token, owner = env["DISCORD_API_KEY"], env["MY_ID"]
    channel = dm_owner.post("/users/@me/channels", token, {"recipient_id": owner})
    message = dm_owner.post(
        f"/channels/{channel['id']}/messages",
        token,
        {"embeds": [body], "allowed_mentions": {"parse": []}},
    )
    if isinstance(message, dict) and message.get("id"):
        return {"channel": channel["id"], "id": message["id"]}
    return None


def edit_discord(message, body):
    """Replace the incident's embed in place (no new notification)."""
    env = dm_owner.read_env(dm_owner.ENV_FILE)
    dm_owner.post(
        f"/channels/{message['channel']}/messages/{message['id']}",
        env["DISCORD_API_KEY"],
        {"embeds": [body], "allowed_mentions": {"parse": []}},
        method="PATCH",
    )


def make_handler(
    token, allowed_ip, *, send=send_discord, state_path=STATE_PATH, edit=edit_discord
):
    class Handler(BaseHTTPRequestHandler):
        timeout = 15  # also for a connection that never sends its request

        def log_message(self, *_args):
            pass  # Never log attacker-controlled paths, payloads, or credentials.

        def reply(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path != "/alerts":
                return self.reply(404)
            if self.client_address[0] != allowed_ip:
                return self.reply(403)
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), ("Bearer " + token).encode()):
                return self.reply(401)
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                return self.reply(400)
            try:
                length = int(lengths[0])
            except ValueError:
                return self.reply(400)
            if not 0 < length <= MAX_BODY:
                return self.reply(413)
            try:
                raw = self.rfile.read(length)
                if len(raw) != length:
                    return self.reply(400)
                payload = json.loads(raw)
                _alerts(payload)
            except (ValueError, UnicodeError):
                return self.reply(400)
            except OSError:
                return self.reply(408)
            try:
                with _STATE_LOCK:
                    process_alerts(payload, send=send, state_path=state_path, edit=edit)
            except Exception:
                logging.error("Monitoring relay delivery/state failure; retry required")
                return self.reply(503)
            return self.reply(200)

    return Handler


def main():
    token = os.environ.get("MONITORING_RELAY_TOKEN", "")
    if len(token) < 32:
        raise SystemExit("MONITORING_RELAY_TOKEN must contain at least 32 characters")
    # Threads: one idle connection must not stop the alerts behind it.
    server = ThreadingHTTPServer(
        (
            os.environ.get("MONITORING_RELAY_BIND", "192.168.1.253"),
            int(os.environ.get("MONITORING_RELAY_PORT", "8990")),
        ),
        make_handler(
            token, os.environ.get("MONITORING_RELAY_ALLOWED_IP", "192.168.1.248")
        ),
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
