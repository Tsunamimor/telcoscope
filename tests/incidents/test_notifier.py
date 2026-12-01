"""Tests for webhook verification, against a local stub HTTP server."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from telcoscope.incidents import notifier, run
from telcoscope.incidents.notifier import WebhookVerificationError, notify, verify_endpoint

_REAL = {"X-Wh-Request-Id": "r1"}


@pytest.fixture
def stub(monkeypatch):
    """Serve a configurable response and record every POST body."""
    state = SimpleNamespace(status=200, headers={}, bodies=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(state.status)
            for name, value in state.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b"Hello, world!")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}/secret-path"
    monkeypatch.setattr(notifier, "_WEBHOOK_URL", state.url)
    monkeypatch.setattr(notifier, "_VERIFY_HEADER", "X-Wh-Request-Id")
    yield state
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture
def warnings():
    """Collect warning messages logged through loguru."""
    messages = []
    sink = notifier.logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    yield messages
    notifier.logger.remove(sink)


def test_real_endpoint_passes(stub):
    stub.headers = _REAL
    verify_endpoint()
    assert len(stub.bodies) == 1
    assert stub.bodies[0]["ping"] is True
    assert stub.bodies[0]["sentinel"]


@pytest.mark.parametrize(
    ("status", "headers", "match"),
    [
        (200, {}, "without a X-Wh-Request-Id"),  # the catch-all that caused BKL-006
        (200, {"X-Wh-Request-Id": ""}, "without a X-Wh-Request-Id"),
        (200, {**_REAL, "X-Wh-Created-Automatically": "1"}, "created by the ping"),
        (404, {}, "HTTP 404"),
        (302, {**_REAL, "Location": "/elsewhere"}, "HTTP 302"),
        (500, _REAL, "HTTP 500"),
    ],
)
def test_unverified_endpoint_is_rejected(stub, status, headers, match):
    stub.status, stub.headers = status, headers
    with pytest.raises(WebhookVerificationError, match=match) as exc:
        verify_endpoint()
    assert "secret-path" not in str(exc.value)


def test_unreachable_endpoint_is_rejected(monkeypatch, stub):
    monkeypatch.setattr(notifier.httpx, "post", MagicMock(side_effect=OSError("secret-path")))
    with pytest.raises(WebhookVerificationError, match="ping failed") as exc:
        verify_endpoint()
    assert "secret-path" not in str(exc.value)


def test_custom_header(monkeypatch, stub):
    monkeypatch.setattr(notifier, "_VERIFY_HEADER", "X-My-Service")
    stub.headers = _REAL
    with pytest.raises(WebhookVerificationError):
        verify_endpoint()
    stub.headers = {"x-my-service": "yes"}
    verify_endpoint()


def test_empty_header_opts_out_with_a_warning(monkeypatch, stub, warnings):
    monkeypatch.setattr(notifier, "_VERIFY_HEADER", "")
    verify_endpoint()
    assert stub.bodies == []
    assert any("not verified" in m for m in warnings)


@pytest.mark.parametrize("url", [None, ""])
def test_no_webhook_configured_sends_nothing(monkeypatch, stub, url):
    monkeypatch.setattr(notifier, "_WEBHOOK_URL", url)
    verify_endpoint()
    assert stub.bodies == []


def test_placeholder_url_warns(monkeypatch, stub, warnings):
    stub.headers = _REAL
    monkeypatch.setattr(notifier, "_WEBHOOK_URL", stub.url + "/ABC123def456")
    verify_endpoint()
    assert any("abc123" in m for m in warnings)
    assert not any("secret-path" in m for m in warnings)


_INCIDENT = {
    "incident_id": "i-1",
    "cell_id": 1,
    "severity": "minor",
    "ts_start": datetime(2026, 1, 1, tzinfo=UTC),
    "ts_end": datetime(2026, 1, 1, tzinfo=UTC),
    "detection_count": 1,
    "methods": ["statistical"],
    "dominant_kpi": "erab_setup_sr",
}


def test_notify_success(stub, warnings):
    assert notify(_INCIDENT) is True
    assert stub.bodies[0]["incident_id"] == "i-1"
    assert warnings == []


@pytest.mark.parametrize("status", [302, 404, 429, 500])
def test_notify_http_failure_does_not_log_the_url(stub, warnings, status):
    stub.status, stub.headers = status, {"Location": "/secret-path"}
    assert notify(_INCIDENT) is False
    assert warnings == [f"notifier.failed incident_id=i-1 error=HTTP {status}"]


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:9/secret-path", "secret-path", "ftp://h/secret-path", "http://[secret"],
)
def test_notify_unreachable_or_malformed_does_not_log_the_url(monkeypatch, warnings, url):
    monkeypatch.setattr(notifier, "_WEBHOOK_URL", url)
    assert notify(_INCIDENT) is False
    assert len(warnings) == 1
    assert "incident_id=i-1" in warnings[0]
    assert "secret" not in warnings[0]


def test_notify_exception_text_is_not_logged(monkeypatch, stub, warnings):
    monkeypatch.setattr(notifier.httpx, "post", MagicMock(side_effect=OSError(stub.url)))
    assert notify(_INCIDENT) is False
    assert warnings == ["notifier.failed incident_id=i-1 error=OSError"]


@pytest.fixture
def db(monkeypatch):
    """Replace run.py's database with a fake; returns its cursor."""
    cur = MagicMock()
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    monkeypatch.setattr(run.psycopg, "connect", MagicMock(return_value=conn))
    monkeypatch.setattr(run, "notify", MagicMock(return_value=True))
    monkeypatch.setattr(run.time, "sleep", MagicMock())
    return cur


def test_run_sends_and_marks_nothing_when_unverified(stub, db):
    db.fetchall.return_value = [{"incident_id": 1}]
    with pytest.raises(WebhookVerificationError):
        run.notify_unnotified("dsn")
    run.notify.assert_not_called()
    assert [c.args[0] for c in db.execute.call_args_list] == [run._QUERY_UNNOTIFIED]


def test_run_marks_after_verifying(stub, db):
    stub.headers = _REAL
    db.fetchall.return_value = [{"incident_id": 1}, {"incident_id": 2}]
    run.notify_unnotified("dsn")
    marks = [c for c in db.execute.call_args_list if c.args[0] == run._MARK_NOTIFIED]
    assert len(marks) == 2
    assert len(stub.bodies) == 1  # one ping, however many incidents


def test_run_does_not_ping_when_nothing_is_pending(stub, db):
    db.fetchall.return_value = []
    run.notify_unnotified("dsn")
    assert stub.bodies == []


def test_main_exits_nonzero_when_unverified(monkeypatch, stub, db):
    monkeypatch.setattr(run, "write_incidents", MagicMock(return_value=0))
    db.fetchall.side_effect = [[], [{"incident_id": 1}]]
    with pytest.raises(SystemExit) as exc:
        run.main()
    assert exc.value.code == 1
