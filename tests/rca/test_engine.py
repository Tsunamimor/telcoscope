"""Unit tests for the RCA engine.

These exercise ``evaluate_incident`` with a monkey-patched
``resolve`` so the engine logic (AND semantics, weakest-link
confidence, ranking, top-N) is tested without a live database. A
single DB-driven smoke test at the end proves the real engine flow
runs against the seeded data when ``analytics.incidents`` has rows.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from telcoscope.config import settings
from telcoscope.rca.engine import (
    DEFAULT_RULES_PATH,
    Hypothesis,
    evaluate_incident,
    load_rules,
)
from telcoscope.rca.schema import AlarmTrigger, Rule, RuleLibrary
from telcoscope.rca.triggers.base import MatchResult

# ---------------------------------------------------------------------
# Rule-loading tests
# ---------------------------------------------------------------------


def test_load_rules_default_path_returns_five_rules():
    """The shipped rules.yaml loads cleanly and contains all 5 rules."""
    library = load_rules()
    assert isinstance(library, RuleLibrary)
    assert len(library.rules) == 5
    ids = [r.id for r in library.rules]
    assert ids == ["rca_001", "rca_002", "rca_003", "rca_004", "rca_005"]


def test_load_rules_default_path_exists():
    """Sanity: the default path is where we think it is."""
    assert DEFAULT_RULES_PATH.name == "rules.yaml"
    assert DEFAULT_RULES_PATH.is_file()


# ---------------------------------------------------------------------
# Helpers for the mocked-resolver tests
# ---------------------------------------------------------------------


def _make_rule(
    rule_id: str = "test_rule",
    confidence: float = 1.0,
    num_triggers: int = 1,
    kpis_affected: list[str] | None = None,
) -> Rule:
    """Build a Rule with ``num_triggers`` AlarmTrigger instances."""
    return Rule(
        id=rule_id,
        name=f"Test rule {rule_id}",
        kpis_affected=["rrc_conn_setup_sr"] if kpis_affected is None else kpis_affected,
        triggers=[
            AlarmTrigger(
                alarm_pattern="TEST.*",
                within_minutes=15,
                severity_min="minor",
                scope="same_cell",
            )
            for _ in range(num_triggers)
        ],
        likely_cause="Synthetic test rule",
        confidence=confidence,
        suggested_actions=["Do a test thing"],
        evidence_template=None,
    )


INCIDENT: dict[str, Any] = {
    "incident_id": "11111111-1111-1111-1111-111111111111",
    "cell_id": 42,
    "ts_start": datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
    "ts_end": datetime(2026, 11, 1, 10, 30, tzinfo=UTC),
}


# ---------------------------------------------------------------------
# AND-semantics + ranking + top-N
# ---------------------------------------------------------------------


def test_no_rules_returns_empty_list():
    """An empty library yields no hypotheses."""
    result = evaluate_incident(INCIDENT, RuleLibrary(rules=[]), conn=None)  # type: ignore[arg-type]
    assert result == []


def test_single_rule_all_triggers_match(monkeypatch):
    """A rule with one matching trigger returns one hypothesis."""
    rule = _make_rule(rule_id="r1", confidence=0.8, num_triggers=1)

    monkeypatch.setattr(
        "telcoscope.rca.engine.resolve",
        lambda incident, trigger, conn: MatchResult(
            evidence={"alarm_uid": 1},
            strength=1.0,
        ),
    )

    result = evaluate_incident(INCIDENT, [rule], conn=None)  # type: ignore[arg-type]
    assert len(result) == 1
    h = result[0]
    assert isinstance(h, Hypothesis)
    assert h.rule_id == "r1"
    assert h.confidence == 0.8  # 0.8 * min(1.0) = 0.8
    assert h.evidence["rule_snapshot"]["name"] == "Test rule r1"
    assert h.evidence["triggers"][0]["type"] == "concurrent_fm_alarm"
    assert h.evidence["triggers"][0]["alarm_uid"] == 1


def test_any_trigger_none_skips_rule(monkeypatch):
    """AND semantics: one None return means the rule does not fire."""
    rule = _make_rule(rule_id="r_and", confidence=0.9, num_triggers=2)

    # First trigger matches, second returns None.
    call_count = {"n": 0}

    def mock_resolve(incident, trigger, conn):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return MatchResult(evidence={"alarm_uid": 1}, strength=1.0)
        return None

    monkeypatch.setattr("telcoscope.rca.engine.resolve", mock_resolve)

    result = evaluate_incident(INCIDENT, [rule], conn=None)  # type: ignore[arg-type]
    assert result == []


def test_min_strength_caps_confidence(monkeypatch):
    """Final confidence = rule.confidence × min(trigger strengths)."""
    rule = _make_rule(rule_id="r_min", confidence=1.0, num_triggers=3)

    strengths = iter([0.9, 0.3, 0.7])

    def mock_resolve(incident, trigger, conn):
        return MatchResult(evidence={}, strength=next(strengths))

    monkeypatch.setattr("telcoscope.rca.engine.resolve", mock_resolve)

    result = evaluate_incident(INCIDENT, [rule], conn=None)  # type: ignore[arg-type]
    assert len(result) == 1
    # weakest trigger (0.3) sets the cap: 1.0 × 0.3 = 0.3
    assert result[0].confidence == 0.3


def test_hypotheses_sorted_by_confidence_desc(monkeypatch):
    """Output is sorted most-confident first."""
    rules = [
        _make_rule(rule_id="low", confidence=0.3),
        _make_rule(rule_id="high", confidence=0.9),
        _make_rule(rule_id="mid", confidence=0.6),
    ]

    monkeypatch.setattr(
        "telcoscope.rca.engine.resolve",
        lambda incident, trigger, conn: MatchResult(evidence={}, strength=1.0),
    )

    result = evaluate_incident(INCIDENT, rules, conn=None)  # type: ignore[arg-type]
    assert [h.rule_id for h in result] == ["high", "mid", "low"]
    assert [h.confidence for h in result] == [0.9, 0.6, 0.3]


def test_top_n_truncates(monkeypatch):
    """Only the top N hypotheses are returned."""
    rules = [_make_rule(rule_id=f"r{i}", confidence=0.1 * (i + 1)) for i in range(10)]

    monkeypatch.setattr(
        "telcoscope.rca.engine.resolve",
        lambda incident, trigger, conn: MatchResult(evidence={}, strength=1.0),
    )

    result = evaluate_incident(INCIDENT, rules, conn=None, top_n=3)  # type: ignore[arg-type]
    assert len(result) == 3
    assert [h.rule_id for h in result] == ["r9", "r8", "r7"]


def test_rule_snapshot_captures_human_readable_fields(monkeypatch):
    """Evidence captures rule.name / likely_cause / suggested_actions."""
    rule = _make_rule(rule_id="r_snap", confidence=0.5)

    monkeypatch.setattr(
        "telcoscope.rca.engine.resolve",
        lambda incident, trigger, conn: MatchResult(evidence={"alarm_uid": 99}, strength=1.0),
    )

    [h] = evaluate_incident(INCIDENT, [rule], conn=None)  # type: ignore[arg-type]
    snap = h.evidence["rule_snapshot"]
    assert snap["name"] == "Test rule r_snap"
    assert snap["likely_cause"] == "Synthetic test rule"
    assert snap["suggested_actions"] == ["Do a test thing"]
    assert snap["evidence_template"] is None


# ---------------------------------------------------------------------
# Detection times: every rule is tried at each, best match wins
# ---------------------------------------------------------------------

T0 = INCIDENT["ts_start"]
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)


def _evaluate_at(monkeypatch, strengths, rule, times):
    """Evaluate with a resolver whose strength depends on (time, trigger index)."""
    calls = []

    def mock_resolve(incident, trigger, conn):
        index = next(i for i, t in enumerate(rule.triggers) if t is trigger)
        calls.append(incident["ts_start"])
        strength = strengths.get((incident["ts_start"], index))
        if strength is None:
            return None
        return MatchResult(evidence={"at": incident["ts_start"]}, strength=strength)

    monkeypatch.setattr("telcoscope.rca.engine.resolve", mock_resolve)
    incident = {**INCIDENT, "detection_times": times}
    before = dict(incident)
    result = evaluate_incident(incident, [rule], conn=None)  # type: ignore[arg-type]
    assert incident == before
    return result, calls


def test_cause_found_at_a_later_detection(monkeypatch):
    rule = _make_rule(rule_id="r", confidence=1.0)
    [h], _ = _evaluate_at(monkeypatch, {(T1, 0): 0.7}, rule, [T0, T1])
    assert h.confidence == 0.7
    assert h.evidence["anchor_ts"] == T1.isoformat()
    assert h.evidence["triggers"][0]["at"] == T1


@pytest.mark.parametrize("best", [T0, T1, T2])
def test_strongest_detection_wins(monkeypatch, best):
    rule = _make_rule(rule_id="r", confidence=1.0)
    strengths = {(t, 0): 0.9 if t == best else 0.4 for t in (T0, T1, T2)}
    [h], _ = _evaluate_at(monkeypatch, strengths, rule, [T0, T1, T2])
    assert (h.confidence, h.evidence["anchor_ts"]) == (0.9, best.isoformat())


def test_tie_goes_to_the_earliest_detection(monkeypatch):
    rule = _make_rule(rule_id="r", confidence=1.0)
    strengths = {(t, 0): 0.5 for t in (T0, T1, T2)}
    [h], _ = _evaluate_at(monkeypatch, strengths, rule, [T2, T1, T0])
    assert h.evidence["anchor_ts"] == T0.isoformat()


def test_triggers_must_match_at_the_same_detection(monkeypatch):
    rule = _make_rule(rule_id="r", confidence=1.0, num_triggers=2)
    result, _ = _evaluate_at(monkeypatch, {(T0, 0): 1.0, (T1, 1): 1.0}, rule, [T0, T1])
    assert result == []


def test_weakest_link_is_compared_across_detections(monkeypatch):
    rule = _make_rule(rule_id="r", confidence=1.0, num_triggers=2)
    strengths = {(T0, 0): 1.0, (T0, 1): 0.2, (T1, 0): 0.6, (T1, 1): 0.5}
    [h], _ = _evaluate_at(monkeypatch, strengths, rule, [T0, T1])
    assert (h.confidence, h.evidence["anchor_ts"]) == (0.5, T1.isoformat())


@pytest.mark.parametrize("times", [None, [], [T0], [T0, T0]])
def test_start_is_tried_once_when_there_are_no_other_detections(monkeypatch, times):
    rule = _make_rule(rule_id="r", confidence=1.0)
    _, calls = _evaluate_at(monkeypatch, {}, rule, times)
    assert calls == [T0]


def test_start_is_always_tried(monkeypatch):
    rule = _make_rule(rule_id="r", confidence=1.0)
    later = [T0 + timedelta(hours=h) for h in range(12, 0, -1)]
    _, calls = _evaluate_at(monkeypatch, {}, rule, later)
    assert calls == [T0, *reversed(later)]


def test_run_passes_detection_times_to_the_engine(monkeypatch):
    """rca.run hands the query's detection times to the engine unchanged."""
    from unittest.mock import MagicMock

    from telcoscope.rca import run

    conn = MagicMock()
    cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [("id", 42, T0, T2, "minor", [T0, T2])]
    monkeypatch.setattr(run.psycopg, "connect", lambda dsn: conn)
    seen = []
    monkeypatch.setattr(run, "evaluate_incident", lambda inc, *a, **kw: seen.append(inc) or [])
    monkeypatch.setattr(run, "persist_hypotheses", lambda *a: 0)
    assert run.main() == 0
    assert [i["detection_times"] for i in seen] == [[T0, T2]]
    (query, params), _ = cur.execute.call_args
    assert "lead_in" in query
    assert params["lead_in"] == run.GAP_THRESHOLD == timedelta(hours=2)


def test_detection_times_query_matches_the_grouper(conn):
    """This cell's non-info detections inside the incident, each once, and the
    info detections up to the grouper's gap before it."""
    from telcoscope.rca.run import _INCIDENT_QUERY, GAP_THRESHOLD

    def at(hour):
        return datetime(1970, 1, 1, hour, tzinfo=UTC)

    conn.rollback()
    try:
        conn.execute(
            """
            INSERT INTO analytics.incidents (
                cell_id, ts_start, ts_end, status, severity,
                detection_count, methods, notified_at
            ) VALUES (-2, %s, %s, 'closed', 'minor', 1, '{statistical}', NOW())
            """,
            (at(3), at(7)),
        )
        for cell_id, hour, kpi, severity in [
            (-2, 7, "k1", "critical"),  # inside, out of order
            (-2, 3, "k1", "minor"),
            (-2, 3, "k2", "major"),  # same time again
            (-2, 5, "k1", "major"),
            (-2, 4, "k1", "info"),  # ignored by the grouper
            (-2, 2, "k1", "minor"),  # before
            (-2, 2, "k2", "info"),  # lead-in
            (-2, 1, "k1", "info"),  # lead-in, exactly the gap
            (-2, 0, "k1", "info"),  # too early
            (-2, 8, "k2", "info"),  # after
            (-2, 8, "k1", "minor"),  # after
            (-3, 6, "k1", "minor"),  # another cell
        ]:
            conn.execute(
                """
                INSERT INTO analytics.anomalies
                    (ts, cell_id, kpi_name, method, score, severity, detected_at)
                VALUES (%s, %s, %s, 'statistical', 1, %s, NOW())
                """,
                (at(hour), cell_id, kpi, severity),
            )
        rows = conn.execute(
            _INCIDENT_QUERY.format(limit_clause=""),
            {"severities": ["minor"], "lead_in": GAP_THRESHOLD},
        ).fetchall()
        assert [r[5] for r in rows if r[1] == -2] == [[at(1), at(2), at(3), at(5), at(7)]]
    finally:
        conn.rollback()  # never commit these rows


# ---------------------------------------------------------------------
# kpis_affected is a filter (BKL-022)
# ---------------------------------------------------------------------


def _always_match(monkeypatch):
    calls = []

    def mock_resolve(incident, trigger, conn):
        calls.append(trigger)
        return MatchResult(evidence={}, strength=1.0)

    monkeypatch.setattr("telcoscope.rca.engine.resolve", mock_resolve)
    return calls


def test_rule_does_not_fire_when_no_detected_kpi_is_affected(monkeypatch):
    """Triggers would match, but the rule cannot explain the incident's KPIs."""
    calls = _always_match(monkeypatch)
    rule = _make_rule(rule_id="r", kpis_affected=["foo"])
    incident = {**INCIDENT, "detected_kpis": ["bar"]}
    assert evaluate_incident(incident, [rule], conn=None) == []  # type: ignore[arg-type]
    assert calls == []  # skipped before any trigger is resolved


def test_rule_fires_when_any_detected_kpi_is_affected(monkeypatch):
    """Every detected KPI counts, not just the dominant one."""
    _always_match(monkeypatch)
    rule = _make_rule(rule_id="r", kpis_affected=["foo"])
    incident = {
        **INCIDENT,
        "dominant_kpi": "bar",
        "detected_kpis": ["bar", "foo"],
        "tied_kpis": ["bar", "foo"],
    }
    [h] = evaluate_incident(incident, [rule], conn=None)  # type: ignore[arg-type]
    assert h.evidence["detected_kpis"] == ["bar", "foo"]
    assert h.evidence["tied_kpis"] == ["bar", "foo"]


def test_only_rules_that_explain_the_kpis_fire(monkeypatch):
    _always_match(monkeypatch)
    rules = [
        _make_rule(rule_id="s1", kpis_affected=["rrc_conn_setup_sr", "erab_setup_sr"]),
        _make_rule(rule_id="ho", kpis_affected=["intra_lte_ho_sr"]),
        _make_rule(rule_id="any", kpis_affected=[]),
    ]
    incident = {**INCIDENT, "detected_kpis": ["intra_lte_ho_sr"]}
    result = evaluate_incident(incident, rules, conn=None)  # type: ignore[arg-type]
    assert [h.rule_id for h in result] == ["ho", "any"]


@pytest.mark.parametrize("detected", [None, []])
def test_unknown_kpis_filter_nothing(monkeypatch, detected):
    """No connection and no detected_kpis: the rule is not skipped."""
    _always_match(monkeypatch)
    rule = _make_rule(rule_id="r", kpis_affected=["foo"])
    incident = {**INCIDENT, "detected_kpis": detected}
    [h] = evaluate_incident(incident, [rule], conn=None)  # type: ignore[arg-type]
    assert "detected_kpis" not in h.evidence


def test_detected_kpis_are_read_from_the_anomalies(conn, monkeypatch):
    """Without detected_kpis the engine reads the incident's non-info
    detections and ranks them as the grouper does."""

    def at(hour):
        return datetime(1970, 1, 1, hour, tzinfo=UTC)

    _always_match(monkeypatch)
    rules = [
        _make_rule(rule_id="s1", kpis_affected=["erab_setup_sr"]),
        _make_rule(rule_id="tput", kpis_affected=["dl_user_throughput_kbps"]),
        _make_rule(rule_id="ho", kpis_affected=["intra_lte_ho_sr"]),
    ]
    conn.rollback()
    try:
        for hour, kpi, method, severity in [
            (3, "rrc_conn_setup_sr", "statistical", "minor"),
            (3, "erab_setup_sr", "statistical", "major"),
            (3, "dl_user_throughput_kbps", "isolation_forest", "critical"),
            (4, "rrc_conn_setup_sr", "statistical", "minor"),
            (4, "erab_setup_sr", "statistical", "major"),
            (4, "dl_user_throughput_kbps", "isolation_forest", "critical"),
            (2, "intra_lte_ho_sr", "statistical", "major"),  # before
            (4, "intra_lte_ho_sr", "statistical", "info"),  # info
        ]:
            conn.execute(
                """
                INSERT INTO analytics.anomalies
                    (ts, cell_id, kpi_name, method, score, severity, detected_at)
                VALUES (%s, -2, %s, %s, 1, %s, NOW())
                """,
                (at(hour), kpi, method, severity),
            )
        incident = {**INCIDENT, "cell_id": -2, "ts_start": at(3), "ts_end": at(4)}
        result = evaluate_incident(incident, rules, conn)
    finally:
        conn.rollback()  # never commit these rows
    assert [h.rule_id for h in result] == ["s1", "tput"]
    assert result[0].evidence["detected_kpis"] == [
        "dl_user_throughput_kbps",
        "erab_setup_sr",
        "rrc_conn_setup_sr",
    ]
    assert result[0].evidence["tied_kpis"] == ["erab_setup_sr", "rrc_conn_setup_sr"]


# ---------------------------------------------------------------------
# DB-driven smoke test — runs only when analytics.incidents has rows
# ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def conn():
    dsn = settings.postgres_url.replace("+psycopg", "")
    with psycopg.connect(dsn) as c:
        yield c


@pytest.fixture(scope="module")
def sample_incident(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT incident_id, cell_id, ts_start, ts_end
            FROM analytics.incidents
            ORDER BY ts_start DESC
            LIMIT 1
            """
        )
        row = cur.fetchone()
    if row is None:
        pytest.skip("No incidents in analytics.incidents — run `make incidents` first.")
    incident_id, cell_id, ts_start, ts_end = row
    return {
        "incident_id": str(incident_id),
        "cell_id": cell_id,
        "ts_start": ts_start,
        "ts_end": ts_end,
    }


def test_evaluate_incident_against_real_db(conn, sample_incident):
    """End-to-end smoke: load real rules, evaluate real incident, no crash."""
    library = load_rules()
    result = evaluate_incident(sample_incident, library, conn)
    assert isinstance(result, list)
    # Zero hypotheses is a valid result (no rules fired). All we check
    # is that each entry is well-formed if any came back.
    for h in result:
        assert isinstance(h, Hypothesis)
        assert 0.0 <= h.confidence <= 1.0
        assert "rule_snapshot" in h.evidence
        assert "triggers" in h.evidence
