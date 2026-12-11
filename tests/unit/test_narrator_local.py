"""Tests for the narrator's local mode (Ollama).

Every request goes to an ``httpx.MockTransport``: no test needs a running
Ollama, and a fixture fails any test that would build a real HTTP client.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from telcoscope.config import Settings
from telcoscope.narrate import llm, run
from telcoscope.narrate.llm import narrate

# The real factory, kept before the autouse fixture replaces it.
_REAL_HTTP_CLIENT = llm._http_client

_INCIDENT = {
    "incident": {"cell_id": 40, "severity": "major", "dominant_kpi": "rrc_conn_setup_sr"},
    "hypotheses": [{"rule_id": "rca_001", "confidence": 0.85, "evidence": {}}],
}


@pytest.fixture(autouse=True)
def no_real_http(monkeypatch):
    """Fail any test that would build a real HTTP client."""

    def refuse() -> Any:
        raise AssertionError("a test tried to build a real HTTP client")

    monkeypatch.setattr(llm, "_http_client", refuse)


class _Ollama:
    """A scripted Ollama: each request takes the next outcome."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _chat(text: str, **extra: Any) -> httpx.Response:
    return httpx.Response(200, json={"message": {"role": "assistant", "content": text}, **extra})


def _status(code: int, error: str = "boom", **headers: str) -> httpx.Response:
    return httpx.Response(code, json={"error": error}, headers=headers)


@pytest.fixture
def ollama(monkeypatch):
    """Point local mode at a scripted Ollama."""

    def install(outcomes: list[Any]) -> _Ollama:
        server = _Ollama(outcomes)
        client = httpx.Client(transport=httpx.MockTransport(server.handle))
        monkeypatch.setattr(llm, "_http_client", lambda: client)
        monkeypatch.setattr(llm.settings, "ollama_url", "http://ollama.test:11434/")
        monkeypatch.setattr(llm.settings, "ollama_model", "llama3.2:3b")
        return server

    return install


def _no_sleep(seconds: float) -> None:
    pass


# --- settings ---------------------------------------------------------------


def test_local_settings_defaults() -> None:
    fields = Settings.model_fields
    assert fields["ollama_url"].default == "http://localhost:11434"
    assert fields["ollama_model"].default == "llama3.2:3b"
    assert fields["narrator_mode"].default == "mock"


def test_local_settings_read_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_URL", "http://gpu-box:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "phi3:mini")
    monkeypatch.setenv("NARRATOR_MODE", "local")
    s = Settings(_env_file=None)
    assert (s.ollama_url, s.ollama_model, s.narrator_mode) == (
        "http://gpu-box:11434",
        "phi3:mini",
        "local",
    )


def test_local_client_timeouts() -> None:
    """Long enough for a CPU model; quick to notice nothing is listening."""
    client = _REAL_HTTP_CLIENT.__wrapped__()
    assert client.timeout.read == llm._LOCAL_READ_TIMEOUT_S == 300.0
    assert client.timeout.connect == llm._LOCAL_CONNECT_TIMEOUT_S == 5.0


# --- the request ------------------------------------------------------------


def test_local_request(ollama) -> None:
    server = ollama([_chat("  A paragraph.  ")])
    assert narrate(_INCIDENT, mode="local") == "A paragraph."
    (request,) = server.requests
    assert request.method == "POST"
    assert str(request.url) == "http://ollama.test:11434/api/chat"
    body = json.loads(request.content)
    assert body["model"] == "llama3.2:3b"
    assert body["stream"] is False
    assert body["options"] == {"temperature": 0, "seed": llm.LOCAL_SEED, "num_predict": 400}
    system, user = body["messages"]
    assert system == {"role": "system", "content": llm.SYSTEM_PROMPT}
    assert user["role"] == "user"
    assert user["content"] == llm._format_incident_for_prompt(llm._with_tiers(_INCIDENT))
    assert "rca_001" in user["content"]
    # SYSTEM_PROMPT words the cause by confidence_tier, so the prompt must carry it
    assert '"confidence_tier": "confident"' in user["content"]
    assert "confidence_tier" not in _INCIDENT["hypotheses"][0]


def test_settings_local_mode_is_used(monkeypatch, ollama) -> None:
    ollama([_chat("From settings.")])
    monkeypatch.setattr(llm.settings, "narrator_mode", "local")
    assert narrate(_INCIDENT) == "From settings."


def test_local_warns_when_cut_off(ollama) -> None:
    ollama([_chat("Half a sente", done_reason="length")])
    assert narrate(_INCIDENT, mode="local") == "Half a sente"


@pytest.mark.parametrize(
    "response",
    [
        _chat("   "),
        httpx.Response(200, json={"done": True}),
        httpx.Response(200, text="not json"),
    ],
)
def test_local_rejects_an_empty_or_malformed_reply(ollama, response) -> None:
    """Storing nothing would mark the incident narrated and hide the failure."""
    ollama([response])
    with pytest.raises(RuntimeError, match=r"empty narrative|unexpected response"):
        narrate(_INCIDENT, mode="local")


# --- failures ---------------------------------------------------------------


def test_local_fails_fast_when_ollama_is_not_running(ollama) -> None:
    server = ollama([httpx.ConnectError("connection refused"), _chat("unused")])
    with pytest.raises(RuntimeError, match=r"No Ollama answering at .*ollama serve"):
        narrate(_INCIDENT, mode="local")
    assert len(server.requests) == 1


def test_local_fails_fast_on_an_unknown_model(ollama) -> None:
    server = ollama([_status(404, "model 'llama3.2:3b' not found"), _chat("unused")])
    with pytest.raises(RuntimeError, match=r"ollama pull llama3\.2:3b") as e:
        narrate(_INCIDENT, mode="local")
    assert "not found" in str(e.value)
    assert len(server.requests) == 1


def test_local_does_not_retry_a_bad_request(ollama) -> None:
    server = ollama([_status(400, "invalid options"), _chat("unused")])
    with pytest.raises(RuntimeError, match=r"rejected the request \(400\): invalid options"):
        llm._local_narrate(_INCIDENT, sleep=_no_sleep)
    assert len(server.requests) == 1


def test_local_retries_timeouts_and_5xx_then_succeeds(ollama) -> None:
    server = ollama(
        [
            httpx.ReadTimeout("slow"),
            _status(503, "loading model", **{"retry-after": "7"}),
            _status(429),
            _chat("Done."),
        ]
    )
    slept: list[float] = []
    assert llm._local_narrate(_INCIDENT, sleep=slept.append) == "Done."
    assert len(server.requests) == 4
    assert 2.0 <= slept[0] <= 3.0  # exponential backoff, attempt 1
    assert slept[1] == 7.0  # the server's retry-after
    assert 8.0 <= slept[2] <= 9.0  # attempt 3


def test_local_gives_up_after_max_attempts(ollama) -> None:
    server = ollama([_status(500, "out of memory") for _ in range(llm.MAX_ATTEMPTS)])
    with pytest.raises(RuntimeError, match=r"failed 5 times; last: HTTP 500: out of memory"):
        llm._local_narrate(_INCIDENT, sleep=_no_sleep)
    assert len(server.requests) == llm.MAX_ATTEMPTS


def test_local_gives_up_on_repeated_timeouts(ollama) -> None:
    ollama([httpx.ReadTimeout("slow") for _ in range(llm.MAX_ATTEMPTS)])
    with pytest.raises(RuntimeError, match="ReadTimeout after 300s"):
        llm._local_narrate(_INCIDENT, sleep=_no_sleep)


# --- check_local (the run's preflight) ----------------------------------------


def _tags(*names: str) -> httpx.Response:
    return httpx.Response(200, json={"models": [{"name": n} for n in names]})


def test_check_local_passes_with_the_model(ollama) -> None:
    server = ollama([_tags("phi3:mini", "llama3.2:3b")])
    assert llm.check_local() is None
    (request,) = server.requests
    assert (request.method, str(request.url)) == ("GET", "http://ollama.test:11434/api/tags")


def test_check_local_accepts_an_untagged_model_as_latest(monkeypatch, ollama) -> None:
    ollama([_tags("mistral:latest")])
    monkeypatch.setattr(llm.settings, "ollama_model", "mistral")
    assert llm.check_local() is None


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (httpx.ConnectError("refused"), "No Ollama answering"),
        (httpx.ConnectTimeout("slow"), "did not answer: ConnectTimeout"),
        (httpx.Response(500), "answered HTTP 500"),
        (httpx.Response(200, text="<html>"), "unexpected model list"),
        (_tags("phi3:mini"), r"has no model 'llama3\.2:3b' \(has: phi3:mini\)"),
        (_tags(), r"\(has: none\); run `ollama pull llama3\.2:3b`"),
    ],
)
def test_check_local_explains_what_is_wrong(ollama, outcome, message) -> None:
    ollama([outcome])
    problem = llm.check_local()
    assert problem is not None
    assert re.search(message, problem), problem


# --- run.py -----------------------------------------------------------------


@pytest.fixture
def captured_run(monkeypatch):
    """Run ``main`` with the database and the narration loop replaced."""
    seen: dict[str, Any] = {}

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(run.psycopg, "connect", lambda dsn: _Conn())
    monkeypatch.setattr(run, "narrate_incidents", lambda conn, **kw: seen.update(kw) or 0)
    for var in ("NARRATE_MODE", "NARRATE_TOP_N", "NARRATE_FORCE_REFRESH", "NARRATE_MAX_INCIDENTS"):
        monkeypatch.delenv(var, raising=False)
    return seen


def test_run_local_mode(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_MODE", "local")
    monkeypatch.setattr(run, "check_local", lambda: None)
    assert run.main() == 0
    assert captured_run["mode"] == "local"


def test_run_local_stops_before_the_database_without_ollama(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_MODE", "local")
    monkeypatch.setattr(run, "check_local", lambda: "No Ollama answering")

    def no_db(dsn: str) -> Any:
        raise AssertionError("connected to the database")

    monkeypatch.setattr(run.psycopg, "connect", no_db)
    assert run.main() == 2
    assert captured_run == {}


def test_run_local_needs_no_api_key(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_MODE", "local")
    monkeypatch.setattr(run, "check_local", lambda: None)
    monkeypatch.setattr(run.settings, "anthropic_api_key", "")
    assert run.main() == 0


def test_run_ignores_settings_local_mode(monkeypatch, captured_run) -> None:
    """Like live, only NARRATE_MODE turns local on for the pipeline."""
    monkeypatch.setattr(run.settings, "narrator_mode", "local")
    assert run.main() == 0
    assert captured_run["mode"] == "mock"
