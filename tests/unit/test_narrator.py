"""Tests for the LLM incident narrator.

Every narrative here is mock mode. The live-mode tests replace the API
client with a fake, so no test reaches the Anthropic API or needs a key.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest

from telcoscope.config import Settings
from telcoscope.narrate import llm, run
from telcoscope.narrate.llm import narrate

# The real factory, kept before the autouse fixture replaces it.
_REAL_CLIENT = llm._client


@pytest.fixture(autouse=True)
def no_real_client(monkeypatch):
    """Fail any test that would build a real API client."""

    def refuse(api_key: str) -> Any:
        raise AssertionError("a test tried to build a real Anthropic client")

    monkeypatch.setattr(llm, "_client", refuse)


@pytest.fixture
def db_incident() -> dict:
    """The shape ``narrate.run`` builds from the database."""
    return {
        "incident": {
            "incident_id": "6f1c0a52-0000-4000-8000-000000000001",
            "cell_id": 40,
            "ts_start": datetime(2026, 12, 1, 4, 0, tzinfo=UTC),
            "ts_end": datetime(2026, 12, 1, 7, 0, tzinfo=UTC),
            "severity": "critical",
            "detection_count": 6,
            "methods": ["statistical"],
            "dominant_kpi": "dl_throughput_mbps",
        },
        "hypotheses": [
            {
                "hypothesis_rank": 1,
                "rule_id": "rca_004",
                "confidence": 0.9,
                "evidence": {
                    "anchor_ts": "2026-12-01T04:00:00+00:00",
                    "rule_snapshot": {
                        "name": "Site-wide outage with transport alarm",
                        "likely_cause": "Transport or EPC connectivity lost for the site",
                        "suggested_actions": ["Check the site's transport link", "Escalate"],
                        "evidence_template": None,
                    },
                    "triggers": [
                        {
                            "type": "neighbour_cell_anomaly",
                            "neighbour_cell_ids": [41, 42],
                            "neighbour_cell_count": 2,
                            "neighbour_cells_total": 2,
                        },
                        {
                            "type": "kpi_pattern",
                            "kpi": "cell_availability_pct",
                            "direction": "drop",
                            "pct_change": -53.64,
                            "baseline_value": 100.0,
                            "current_value": 46.3611,
                        },
                        {
                            "type": "concurrent_fm_alarm",
                            "enb_id": 14,
                            "severity": "critical",
                            "alarm_type": "ETH_LINK_DOWN",
                            "raised_at": "2026-12-01T03:51:00+00:00",
                            "matched_cell_id": None,
                        },
                    ],
                },
            },
            {
                "hypothesis_rank": 2,
                "rule_id": "rca_003",
                "confidence": 0.16,
                "evidence": {
                    "rule_snapshot": {
                        "likely_cause": "Recent configuration change may have introduced regression",
                        "suggested_actions": ["Identify the most recent CM change"],
                    },
                    "triggers": [
                        {
                            "type": "recent_cm_change",
                            "parameter": "pMax",
                            "old_value": "-8",
                            "new_value": "6",
                            "changed_by": "sonauto",
                            "changed_at": "2026-12-01T03:16:00+00:00",
                            "matched_cell_id": 40,
                        }
                    ],
                },
            },
        ],
    }


# --- the original shape (tests/conftest.py's sample_incident) ----------------


def test_narrator_returns_string(sample_incident: dict) -> None:
    """Mock narrator returns a non-empty string."""
    out = narrate(sample_incident)
    assert isinstance(out, str)
    assert len(out) > 10


def test_narrator_includes_kpi_name(sample_incident: dict) -> None:
    """Mock narrative mentions the affected KPI."""
    out = narrate(sample_incident)
    assert "rrc_conn_setup_sr" in out


def test_narrator_handles_empty_hypotheses(sample_incident: dict) -> None:
    """Narrator does not crash when no RCA hypotheses are present."""
    sample_incident["hypotheses"] = []
    out = narrate(sample_incident)
    assert isinstance(out, str)
    assert len(out) > 10


def test_old_shape_cites_its_evidence_strings(sample_incident: dict) -> None:
    out = narrate(sample_incident)
    assert "S1 transport degradation" in out
    assert "S1_LINK_DOWN alarm on eNB 7" in out
    assert "observed 87.3, baseline 99.4" in out


# --- mock mode ----------------------------------------------------------------


def test_mock_is_the_default_mode() -> None:
    assert Settings.model_fields["narrator_mode"].default == "mock"


def test_mock_is_deterministic(db_incident: dict) -> None:
    assert narrate(db_incident) == narrate(copy.deepcopy(db_incident))


def test_mock_follows_the_prompt_order(db_incident: dict) -> None:
    """What, where, likely cause, then suggested action."""
    out = narrate(db_incident, mode="mock")
    assert out.startswith("[MOCK] Critical dl_throughput_mbps degradation on cell 40")
    positions = [
        out.index("2026-12-01 04:00 UTC"),
        out.index("Transport or EPC connectivity lost"),
        out.index("Suggested action: Check the site's transport link."),
    ]
    assert positions == sorted(positions)


def test_mock_cites_every_trigger_of_the_top_hypothesis(db_incident: dict) -> None:
    out = narrate(db_incident)
    assert "2 of 2 other cells on the eNB anomalous (cells 41, 42)" in out
    assert "cell_availability_pct drop of 53.6% (100.0 to 46.4)" in out
    assert "critical ETH_LINK_DOWN on eNB 14 raised 2026-12-01 03:51 UTC" in out
    assert "rca_004, confidence 90%" in out
    assert "Other candidates: rca_003 (16%)." in out


def test_mock_cites_a_cm_change() -> None:
    incident = {
        "hypotheses": [
            {
                "rule_id": "rca_003",
                "confidence": 0.8,
                "evidence": {
                    "triggers": [
                        {
                            "type": "recent_cm_change",
                            "parameter": "pMax",
                            "old_value": "-8",
                            "new_value": "6",
                            "matched_cell_id": 40,
                            "changed_by": "sonauto",
                        }
                    ]
                },
            }
        ]
    }
    assert "pMax changed from -8 to 6 on cell 40 by sonauto" in narrate(incident)


def test_mock_states_time_span_and_count(db_incident: dict) -> None:
    assert "from 2026-12-01 04:00 UTC to 2026-12-01 07:00 UTC, 6 detections." in narrate(
        db_incident
    )
    db_incident["incident"].update(ts_end=db_incident["incident"]["ts_start"], detection_count=1)
    assert "at 2026-12-01 04:00 UTC, 1 detection." in narrate(db_incident)


def test_mock_names_every_tied_kpi(db_incident: dict) -> None:
    """BKL-022: the KPIs tied for dominant_kpi, from the RCA evidence."""
    db_incident["hypotheses"][0]["evidence"].update(
        detected_kpis=["cell_availability_pct", "erab_setup_sr", "rrc_conn_setup_sr"],
        tied_kpis=["erab_setup_sr", "rrc_conn_setup_sr"],
    )
    out = narrate(db_incident)
    assert out.startswith(
        "[MOCK] Critical erab_setup_sr and rrc_conn_setup_sr degradation on cell 40"
    )
    assert "6 detections; also detected cell_availability_pct." in out


def test_mock_lists_three_tied_kpis_from_the_record(db_incident: dict) -> None:
    db_incident["incident"]["tied_kpis"] = ["a", "b", "c"]
    assert narrate(db_incident).startswith("[MOCK] Critical a, b and c degradation")


def test_mock_names_only_dominant_kpi_without_a_tie(db_incident: dict) -> None:
    db_incident["hypotheses"][0]["evidence"].update(
        detected_kpis=["dl_throughput_mbps", "erab_setup_sr"], tied_kpis=["dl_throughput_mbps"]
    )
    out = narrate(db_incident)
    assert out.startswith("[MOCK] Critical dl_throughput_mbps degradation on cell 40")
    assert "also detected" not in out


@pytest.mark.parametrize(
    ("confidence", "tier", "lead", "flagged"),
    [
        (0.9, "confident", "Most likely cause:", False),
        (0.6, "confident", "Most likely cause:", False),
        (0.59, "likely", "Likely cause:", False),
        (0.3, "likely", "Likely cause:", False),
        (0.29, "uncertain", "Possible cause:", True),
        (None, "uncertain", "Possible cause:", True),
    ],
)
def test_mock_states_the_cause_by_confidence_tier(
    db_incident: dict, confidence, tier: str, lead: str, flagged: bool
) -> None:
    """Only the bottom tier carries the low-confidence flag (BKL-019)."""
    db_incident["hypotheses"][0]["confidence"] = confidence
    out = narrate(db_incident)
    assert llm.confidence_tier(llm._as_float(confidence)) == tier
    assert f" {lead} " in out
    assert ("Low confidence: treat this cause as a lead" in out) is flagged


@pytest.mark.parametrize(
    "change",
    [
        lambda i: i["incident"].update(cell_id=77),
        lambda i: i["incident"].update(severity="minor"),
        lambda i: i["incident"].update(dominant_kpi="rrc_conn_setup_sr"),
        lambda i: i["incident"].update(ts_start=datetime(2026, 12, 2, 4, 0, tzinfo=UTC)),
        lambda i: i["hypotheses"][0].update(confidence=0.42),
        lambda i: i["hypotheses"][0].update(rule_id="rca_001"),
        lambda i: i["hypotheses"][0]["evidence"]["rule_snapshot"].update(likely_cause="X"),
        lambda i: i["hypotheses"][0]["evidence"]["triggers"][2].update(alarm_type="S1_DOWN"),
        lambda i: i["hypotheses"].pop(),
        lambda i: i["hypotheses"].reverse(),
    ],
)
def test_mock_varies_with_input(db_incident: dict, change) -> None:
    before = narrate(db_incident)
    change(db_incident)
    assert narrate(db_incident) != before


@pytest.mark.parametrize(
    "incident",
    [
        {},
        {"incident": None, "hypotheses": None},
        {"incident": {}, "hypotheses": [{}]},
        {"hypotheses": [{"rule_id": "rca_001", "confidence": None, "evidence": None}]},
        {"hypotheses": [{"rule_id": "rca_001", "confidence": "n/a", "evidence": {}}]},
        {"hypotheses": [{"evidence": {"rule_snapshot": None, "triggers": None}}]},
        {"hypotheses": [{"evidence": {"rule_snapshot": {"suggested_actions": None}}}]},
        {"hypotheses": ["not a dict", {"rule_id": "rca_002", "confidence": 0.7}]},
        {
            "hypotheses": [
                {
                    "evidence": {
                        "triggers": [
                            {"type": "concurrent_fm_alarm"},
                            {"type": "recent_cm_change"},
                            {"type": "neighbour_cell_anomaly"},
                            {"type": "kpi_pattern", "pct_change": None},
                            {"type": "some_future_trigger"},
                            {},
                            "not a dict",
                        ]
                    }
                }
            ]
        },
        {"incident": {"ts_start": "not a timestamp", "ts_end": 7}},
    ],
)
def test_mock_handles_missing_fields(incident: dict) -> None:
    out = narrate(incident)
    assert out.startswith("[MOCK] ")
    assert out.endswith(".")


def test_unknown_mode_is_rejected(db_incident: dict) -> None:
    with pytest.raises(ValueError, match="unknown narrator mode"):
        narrate(db_incident, mode="dry-run")  # type: ignore[arg-type]


# --- live mode (fake client; never the real API) ------------------------------


class _FakeMessages:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _reply(text: str) -> Any:
    block = SimpleNamespace(type="text", text=text)
    return SimpleNamespace(content=[block], stop_reason="end_turn")


def _status_error(cls: type[anthropic.APIStatusError], status: int, **headers: str) -> Exception:
    # A stand-in for the HTTP response: the error reads only these fields.
    response = SimpleNamespace(status_code=status, headers=headers, request=None)
    return cls("error", response=response, body=None)  # type: ignore[arg-type]


@pytest.fixture
def fake_api(monkeypatch):
    """Point live mode at a fake client with a dummy key."""

    def install(outcomes: list[Any]) -> _FakeMessages:
        messages = _FakeMessages(outcomes)
        monkeypatch.setattr(llm.settings, "anthropic_api_key", "test-key-not-real")
        monkeypatch.setattr(llm, "_client", lambda key: SimpleNamespace(messages=messages))
        return messages

    return install


def test_live_client_leaves_retries_to_the_narrator() -> None:
    """The SDK's own retries would multiply ours; building a client sends nothing."""
    client = _REAL_CLIENT.__wrapped__("test-key-not-real")
    assert client.max_retries == 0


def test_live_mode_raises_without_api_key(monkeypatch, db_incident: dict) -> None:
    monkeypatch.setattr(llm.settings, "anthropic_api_key", "")
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        narrate(db_incident, mode="live")


def test_settings_live_mode_raises_without_api_key(monkeypatch, db_incident: dict) -> None:
    """No silent fallback to mock text when live was configured."""
    monkeypatch.setattr(llm.settings, "anthropic_api_key", "")
    monkeypatch.setattr(llm.settings, "narrator_mode", "live")
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        narrate(db_incident)


def test_live_request(fake_api, db_incident: dict) -> None:
    api = fake_api([_reply("  A paragraph.  ")])
    assert narrate(db_incident, mode="live") == "A paragraph."
    (call,) = api.calls
    assert call["model"] == llm.settings.anthropic_model
    assert call["temperature"] == 0
    assert call["system"] == llm.SYSTEM_PROMPT
    prompt = call["messages"][0]["content"]
    assert "ETH_LINK_DOWN" in prompt and "rca_003" in prompt


def test_live_prompt_gives_each_hypothesis_a_confidence_tier(fake_api, db_incident: dict) -> None:
    api = fake_api([_reply("A paragraph.")])
    original = copy.deepcopy(db_incident)
    narrate(db_incident, mode="live")
    prompt = api.calls[0]["messages"][0]["content"]
    tiers = [llm.confidence_tier(h["confidence"]) for h in db_incident["hypotheses"]]
    assert prompt.count('"confidence_tier"') == len(tiers) > 1
    assert all(f'"confidence_tier": "{t}"' in prompt for t in tiers)
    assert "confidence_tier" in llm.SYSTEM_PROMPT
    assert db_incident == original  # the caller's dict is left alone


def test_live_retries_on_429_then_succeeds(fake_api, db_incident: dict) -> None:
    api = fake_api(
        [
            _status_error(anthropic.RateLimitError, 429, **{"retry-after": "7"}),
            _status_error(anthropic.RateLimitError, 429),
            _reply("Done."),
        ]
    )
    slept: list[float] = []
    assert llm._live_narrate(db_incident, sleep=slept.append) == "Done."
    assert len(api.calls) == 3
    assert slept[0] == 7.0  # the server's retry-after
    assert 4.0 <= slept[1] <= 5.0  # no retry-after: 2s doubled once, plus jitter


def test_live_backoff_grows_and_is_capped() -> None:
    delays = [llm._backoff(n, None) for n in range(1, 10)]
    assert delays[0] < delays[2] < delays[4]
    assert max(delays) == llm._BACKOFF_MAX_S
    assert llm._backoff(1, "600") == llm._BACKOFF_MAX_S
    assert 2.0 <= llm._backoff(1, "soon") <= 3.0


def test_live_retries_on_overload(fake_api, db_incident: dict) -> None:
    api = fake_api([_status_error(anthropic.OverloadedError, 529), _reply("Ok.")])
    assert llm._live_narrate(db_incident, sleep=lambda s: None) == "Ok."
    assert len(api.calls) == 2


def test_live_gives_up_after_max_attempts(fake_api, db_incident: dict) -> None:
    errors = [_status_error(anthropic.RateLimitError, 429) for _ in range(llm.MAX_ATTEMPTS)]
    api = fake_api(errors)
    with pytest.raises(anthropic.RateLimitError):
        llm._live_narrate(db_incident, sleep=lambda s: None)
    assert len(api.calls) == llm.MAX_ATTEMPTS


def test_live_does_not_retry_a_bad_request(fake_api, db_incident: dict) -> None:
    api = fake_api([_status_error(anthropic.BadRequestError, 400), _reply("unused")])
    with pytest.raises(anthropic.BadRequestError):
        llm._live_narrate(db_incident, sleep=lambda s: None)
    assert len(api.calls) == 1


# --- run.py without a database ------------------------------------------------


def test_build_incident_shapes_db_rows() -> None:
    from decimal import Decimal
    from uuid import UUID

    uid = UUID("6f1c0a52-0000-4000-8000-000000000001")
    row = (uid, 40, "t0", "t1", "major", 3, None, "dl_throughput_mbps")
    built = run.build_incident(row, [(1, "rca_002", Decimal("0.7000"), {"triggers": []})])
    assert built["incident"]["incident_id"] == str(uid)
    assert built["incident"]["methods"] == []
    assert built["hypotheses"] == [
        {
            "hypothesis_rank": 1,
            "rule_id": "rca_002",
            "confidence": 0.7,
            "evidence": {"triggers": []},
        }
    ]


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


def test_run_defaults(captured_run) -> None:
    assert run.main() == 0
    assert captured_run == {"mode": "mock", "top_n": 5, "force": False, "max_incidents": 0}


def test_run_reads_env(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_TOP_N", "3")
    monkeypatch.setenv("NARRATE_FORCE_REFRESH", "1")
    monkeypatch.setenv("NARRATE_MAX_INCIDENTS", "10")
    assert run.main() == 0
    assert captured_run == {"mode": "mock", "top_n": 3, "force": True, "max_incidents": 10}


def test_run_ignores_settings_live_mode(monkeypatch, captured_run) -> None:
    """Only NARRATE_MODE=live spends money; NARRATOR_MODE in .env does not."""
    monkeypatch.setattr(run.settings, "narrator_mode", "live")
    monkeypatch.setattr(run.settings, "anthropic_api_key", "test-key-not-real")
    assert run.main() == 0
    assert captured_run["mode"] == "mock"


def test_run_live_needs_api_key(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_MODE", "live")
    monkeypatch.setattr(run.settings, "anthropic_api_key", "")
    assert run.main() == 2
    assert captured_run == {}


def test_run_live_with_key(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_MODE", "LIVE")
    monkeypatch.setattr(run.settings, "anthropic_api_key", "test-key-not-real")
    assert run.main() == 0
    assert captured_run["mode"] == "live"


def test_run_rejects_unknown_mode(monkeypatch, captured_run) -> None:
    monkeypatch.setenv("NARRATE_MODE", "dry-run")
    assert run.main() == 2
    assert captured_run == {}
