"""Validate routing, delivery transitions and authenticated webhook handling."""

import copy
import json
import socket
import stat
import time
from http.client import HTTPConnection
from http.server import HTTPServer, ThreadingHTTPServer
from threading import Thread

import pytest

from scripts import monitoring_discord_relay as relay


def payload(status="firing", host="pogoleiria.pt", fingerprint="abc"):
    return {
        "alerts": [
            {
                "status": status,
                "fingerprint": fingerprint,
                "labels": {"host": host, "alertname": "SiteUnavailable"},
                "annotations": {
                    "summary": "Serviço indisponível",
                    "description": "Sem resposta",
                },
            }
        ]
    }


def test_only_delivered_transitions_send_and_state_is_private(tmp_path):
    state = tmp_path / "state.json"
    sent = []

    def run(status):
        return relay.process_alerts(payload(status), send=sent.append, state_path=state)

    assert run("resolved") == 0
    assert run("firing") == 1
    assert run("firing") == 0
    assert run("resolved") == 1
    assert run("resolved") == 0
    assert run("firing") == 1
    assert len(sent) == 3
    assert "Problema detetado" in sent[0]["description"]
    assert "Recuperado" in sent[1]["description"]
    assert stat.S_IMODE(state.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "host",
    [
        "evil.pt",
        "pogoleiria.pt.evil.test",
        "notpogoleiria.pt",
        "",
        "https://user@pogoleiria.pt",
        "pogoleiria.pt:bad",
    ],
)
def test_rejects_entire_batch_before_delivery(tmp_path, host):
    body = payload()
    body["alerts"] += payload(host=host)["alerts"]
    sent = []
    with pytest.raises(ValueError):
        relay.process_alerts(body, send=sent.append, state_path=tmp_path / "state")
    assert sent == []


@pytest.mark.parametrize(
    "host", ["pogoleiria.pt", "mapa.pogoleiria.pt", "https://POGOLEIRIA.PT:443/status"]
)
def test_accepts_project_hosts_and_stable_fingerprint_fallback(tmp_path, host):
    body = payload(host=host)
    del body["alerts"][0]["fingerprint"]
    state = tmp_path / "state"
    sent = []
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 1
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 0


def test_delivery_failure_remains_retryable_and_partial_success_dedupes(tmp_path):
    body = payload()
    body["alerts"] += payload(fingerprint="paired")["alerts"]
    body["alerts"] += payload(host="mapa.pogoleiria.pt", fingerprint="second")["alerts"]
    body["alerts"][-1]["labels"]["alertname"] = "SlowResponses"
    state = tmp_path / "state"
    sent = []

    def send(embed):
        if sent:
            raise OSError("unavailable")
        sent.append(embed)

    with pytest.raises(OSError):
        relay.process_alerts(body, send=send, state_path=state)
    assert len(json.loads(state.read_text())) == 2
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 1
    assert len(sent) == 2


def test_failed_first_send_does_not_record_delivery(tmp_path):
    state = tmp_path / "state"

    def fail(_body):
        raise OSError("unavailable")

    with pytest.raises(OSError):
        relay.process_alerts(payload(), send=fail, state_path=state)
    assert not state.exists()


def test_clips_discord_embed(tmp_path):
    body = payload(host="sub.pogoleiria.pt")
    body["alerts"][0]["annotations"] = {
        "summary": "x" * 10000,
        "description": "y" * 10000,
    }
    sent = []
    relay.process_alerts(body, send=sent.append, state_path=tmp_path / "state")
    assert len(sent[0]["title"]) <= 256
    assert len(sent[0]["description"]) <= 4096
    assert "Serviço" in sent[0]["description"]


def test_prunes_expired_entries_and_skips_historical_recovery(tmp_path):
    state = tmp_path / "state"
    relay.process_alerts(payload(), send=lambda _: None, state_path=state, now=0)
    assert (
        relay.process_alerts(
            payload("resolved"),
            send=lambda _: pytest.fail("historical"),
            state_path=state,
            now=relay.RETENTION + 1,
        )
        == 0
    )
    assert json.loads(state.read_text()) == {}


def test_caps_retained_state(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "MAX_STATE", 2)
    state = tmp_path / "state"
    for i in range(3):
        relay.process_alerts(
            payload(fingerprint=str(i)), send=lambda _: None, state_path=state, now=i
        )
    assert len(json.loads(state.read_text())) == 2


def test_discord_rest_is_private_and_disables_mentions(monkeypatch):
    monkeypatch.setattr(
        relay.dm_owner,
        "read_env",
        lambda _: {"DISCORD_API_KEY": "secret", "MY_ID": "owner"},
    )
    calls = []

    def post(path, token, body):
        calls.append((path, token, body))
        return {"id": "dm-channel"}

    monkeypatch.setattr(relay.dm_owner, "post", post)
    relay.send_discord({"description": "@everyone"})
    assert calls[0][2] == {"recipient_id": "owner"}
    assert calls[1][0] == "/channels/dm-channel/messages"
    assert calls[1][2]["allowed_mentions"] == {"parse": []}


@pytest.fixture
def webhook(tmp_path):
    sent = []
    server = HTTPServer(
        ("127.0.0.1", 0),
        relay.make_handler(
            "test-secret", "127.0.0.1", send=sent.append, state_path=tmp_path / "state"
        ),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, sent
    server.shutdown()
    thread.join()
    server.server_close()


def request(server, body=None, token="test-secret", path="/alerts", headers=None):
    connection = HTTPConnection(*server.server_address, timeout=3)
    raw = json.dumps(body or payload()).encode()
    request_headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }
    request_headers.update(headers or {})
    connection.request("POST", path, body=raw, headers=request_headers)
    response = connection.getresponse()
    status = response.status
    response.read()
    connection.close()
    return status


def test_webhook_auth_size_routing_and_duplicates(webhook):
    server, sent = webhook
    assert request(server, token="wrong") == 401
    assert request(server, path="/bad") == 404
    assert request(server, headers={"Content-Length": str(relay.MAX_BODY + 1)}) == 413
    assert request(server, payload(host="home.test")) == 400
    assert request(server) == 200
    assert request(server) == 200
    assert len(sent) == 1


def test_webhook_delivery_failure_returns_retryable_status(tmp_path):
    def fail(_):
        raise OSError("failed")

    server = HTTPServer(
        ("127.0.0.1", 0),
        relay.make_handler(
            "test-secret", "127.0.0.1", send=fail, state_path=tmp_path / "state"
        ),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert request(server) == 503
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_an_idle_connection_does_not_stop_the_alerts(monkeypatch):
    started = []

    class Server(ThreadingHTTPServer):
        def serve_forever(self):
            started.append(self)
            super().serve_forever()

    monkeypatch.setattr(relay, "ThreadingHTTPServer", Server)
    monkeypatch.setenv("MONITORING_RELAY_TOKEN", "t" * 32)
    monkeypatch.setenv("MONITORING_RELAY_BIND", "127.0.0.1")
    monkeypatch.setenv("MONITORING_RELAY_PORT", "0")
    monkeypatch.setenv("MONITORING_RELAY_ALLOWED_IP", "127.0.0.1")
    thread = Thread(target=relay.main, daemon=True)
    thread.start()
    while not started:
        time.sleep(0.01)
    server = started[0]
    try:
        with socket.create_connection(server.server_address):
            time.sleep(0.1)
            assert request(server, token="wrong") == 401
        assert server.RequestHandlerClass.timeout == 15
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_two_requests_at_once_send_one_message(tmp_path):
    sent = []

    def slow_send(body):
        time.sleep(0.2)
        sent.append(body)

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        relay.make_handler(
            "test-secret", "127.0.0.1", send=slow_send, state_path=tmp_path / "state"
        ),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        requests = [Thread(target=request, args=(server,)) for _ in range(2)]
        for item in requests:
            item.start()
        for item in requests:
            item.join()
        assert len(sent) == 1
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_webhook_source_ip_allowlist(tmp_path):
    server = HTTPServer(
        ("127.0.0.1", 0),
        relay.make_handler("test-secret", "192.0.2.1", state_path=tmp_path / "state"),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert request(server) == 403
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(alerts=[]),
        lambda b: b["alerts"][0].update(status="unknown"),
        lambda b: b["alerts"][0].update(annotations=[]),
        lambda b: b["alerts"][0].update(fingerprint=3),
    ],
)
def test_invalid_structure_is_rejected(tmp_path, mutate):
    body = copy.deepcopy(payload())
    mutate(body)
    with pytest.raises(ValueError):
        relay.process_alerts(
            body, send=lambda _: pytest.fail("sent"), state_path=tmp_path / "state"
        )


def test_related_vantages_send_once_with_distinct_safe_endpoints(tmp_path):
    body = payload()
    first = body["alerts"][0]
    first["labels"].update(vantage="public", instance="https://pogoleiria.pt/")
    second = copy.deepcopy(first)
    second["fingerprint"] = "origin"
    second["labels"].update(
        vantage="origin",
        instance="http://user:password@192.168.1.253:1080/pokedex/procurar?token=secret#private",
        token="never-show-this",
    )
    body["alerts"] += [second, copy.deepcopy(second)]
    state = tmp_path / "state"
    sent = []
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 1
    assert len(json.loads(state.read_text())) == 2
    text = sent[0]["description"]
    assert "vantage=public" in text and "vantage=origin" in text
    assert "192.168.1.253:1080/pokedex/procurar" in text
    for secret in ("password", "token=secret", "private", "never-show-this"):
        assert secret not in text
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 0
    for alert in body["alerts"]:
        alert["status"] = "resolved"
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 1


def test_failed_group_preserves_all_transitions_for_retry(tmp_path):
    body = payload()
    body["alerts"] += payload(fingerprint="second")["alerts"]
    state = tmp_path / "state"

    def fail(_):
        raise OSError("unavailable")

    with pytest.raises(OSError):
        relay.process_alerts(body, send=fail, state_path=state)
    assert not state.exists()
    sent = []
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 1
    assert len(json.loads(state.read_text())) == 2


def test_historical_recovery_is_excluded_from_delivered_group(tmp_path):
    state = tmp_path / "state"
    relay.process_alerts(payload(), send=lambda _: None, state_path=state)
    body = payload("resolved")
    body["alerts"] += payload("resolved", fingerprint="historical")["alerts"]
    sent = []
    assert relay.process_alerts(body, send=sent.append, state_path=state) == 1
    assert "**Verificações:** 1" in sent[0]["description"]
    assert len(json.loads(state.read_text())) == 1


def test_large_group_fits_one_discord_embed(tmp_path):
    body = {"alerts": []}
    for i in range(100):
        alert = payload(fingerprint=str(i))["alerts"][0]
        alert["labels"].update(vantage="origin", check=str(i) + "x" * 1000)
        alert["annotations"]["description"] = "y" * 1000
        body["alerts"].append(alert)
    sent = []
    assert (
        relay.process_alerts(body, send=sent.append, state_path=tmp_path / "state") == 1
    )
    assert len(sent[0]["description"]) <= 4096
    assert sent[0]["description"].count("• ") == 100


def test_distinct_alert_types_are_delivered_separately(tmp_path):
    body = payload()
    other = payload(fingerprint="second")["alerts"][0]
    other["labels"]["alertname"] = "CertificateExpiring"
    body["alerts"].append(other)
    sent = []
    assert (
        relay.process_alerts(body, send=sent.append, state_path=tmp_path / "state") == 2
    )


def test_one_message_per_incident_edited_until_it_recovers(tmp_path):
    # Owner, 2026-11-15: quick to tell, but one message per incident; a new
    # check or the recovery edits it instead of sending another DM.
    state = tmp_path / "state"
    sent, edits = [], []

    def send(body):
        sent.append(body)
        return {"channel": "dm", "id": str(len(sent))}

    def edit(message, body):
        edits.append((message, body))

    run = lambda body, now: relay.process_alerts(  # noqa: E731
        body, send=send, edit=edit, state_path=state, now=now
    )
    assert run(payload(), 0) == 1
    assert run(payload(host="tileserver.pogoleiria.pt", fingerprint="tiles"), 60) == 1
    assert len(sent) == 1 and len(edits) == 1
    assert "tileserver.pogoleiria.pt" in edits[-1][1]["description"]
    both = payload("resolved")
    both["alerts"] += payload("resolved", "tileserver.pogoleiria.pt", "tiles")["alerts"]
    assert run(both, 600) == 1
    message, body = edits[-1]
    assert message == {"channel": "dm", "id": "1"}
    assert "Recuperado" in body["description"]
    assert "**Duração:** 10 min" in body["description"]
    assert body["color"] == relay.RECOVERED_COLOR
    # The next incident is a new message again.
    assert run(payload(), 900) == 1
    assert len(sent) == 2


def test_edit_failure_falls_back_to_a_new_message(tmp_path):
    state = tmp_path / "state"
    sent = []

    def send(body):
        sent.append(body)
        return {"channel": "dm", "id": "1"}

    def edit(message, body):
        raise OSError("deleted")

    relay.process_alerts(payload(), send=send, edit=edit, state_path=state)
    relay.process_alerts(payload("resolved"), send=send, edit=edit, state_path=state)
    assert len(sent) == 2 and "Recuperado" in sent[1]["description"]


def test_map_data_probe_is_left_to_the_map_alert(tmp_path):
    body = payload()
    body["alerts"][0]["labels"].update(
        vantage="origin", instance="http://192.168.1.253:1080/mapa-data/pokemon"
    )
    sent = []
    assert relay.process_alerts(body, send=sent.append, state_path=tmp_path / "s") == 0
    assert sent == []


def test_a_check_that_never_resolved_does_not_keep_the_incident_open(tmp_path):
    sent, edits = [], []

    def send(body):
        sent.append(body)
        return {"channel": "dm", "id": str(len(sent))}

    def run(status, fingerprint, days):
        return relay.process_alerts(
            payload(status, fingerprint=fingerprint),
            send=send,
            edit=lambda message, body: edits.append(body),
            state_path=tmp_path / "state",
            now=days * 86400,
        )

    run("firing", "lost", 1)  # its "resolved" never arrives
    assert run("firing", "new", 91) == 1
    assert len(sent) == 2 and edits == []
    assert "**Verificações:** 1" in sent[-1]["description"]
    run("resolved", "new", 92)
    run("firing", "third", 121)
    assert len(sent) == 3 and len(edits) == 1
