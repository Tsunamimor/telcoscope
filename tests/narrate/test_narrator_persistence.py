"""Integration tests for ``narrate.run`` against the live database.

Each test inserts throwaway incidents on a negative cell id, narrates only
those (``incident_ids``), and deletes them afterwards; a fixture fails any
test that changes a real incident or hypothesis, narratives included.
Mock mode only: nothing reaches the Anthropic API.

Skipped when ``analytics.incidents`` is empty (see ``conftest.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from telcoscope.config import settings
from telcoscope.narrate.llm import narrate
from telcoscope.narrate.run import build_incident, narrate_incidents

# No real cell has a negative id, so this marks rows as ours.
_TEST_CELL_ID = -2
_T0 = datetime(2001, 1, 1, tzinfo=UTC)


def _delete_test_incidents(conn):
    """Delete throwaway incidents; ON DELETE CASCADE clears hypotheses."""
    conn.rollback()  # a failed test may have left the transaction aborted
    conn.execute("DELETE FROM analytics.incidents WHERE cell_id = %s", (_TEST_CELL_ID,))
    conn.commit()


def _snapshot(conn):
    """Return every real incident and hypothesis row."""
    rows = {}
    for table in ("incidents", "rca_hypotheses"):
        rows[table] = conn.execute(
            f"SELECT t::text FROM analytics.{table} t ORDER BY t::text"
        ).fetchall()
    conn.rollback()  # don't hold a transaction open
    return rows


@pytest.fixture(scope="module")
def conn():
    with psycopg.connect(settings.postgres_url_libpq) as c:
        yield c


@pytest.fixture(autouse=True)
def existing_rows_unchanged(conn):
    """Fail any test that changes rows it doesn't own."""
    _delete_test_incidents(conn)  # leftovers from a killed run
    before = _snapshot(conn)
    yield
    _delete_test_incidents(conn)
    after = _snapshot(conn)
    for table, rows in before.items():
        # Compare outside the assert: a diff of thousands of rows is unreadable.
        unchanged = rows == after[table]
        assert unchanged, f"test changed existing rows in analytics.{table}"


def _insert_incident(conn, hours: int = 0, hypotheses: list[tuple[str, float, str]] = ()) -> str:
    """Insert a throwaway incident with (rule_id, confidence, cause) hypotheses."""
    start = _T0 + timedelta(hours=hours)
    (incident_id,) = conn.execute(
        """
        INSERT INTO analytics.incidents
            (cell_id, ts_start, ts_end, severity, detection_count, methods, dominant_kpi)
        VALUES (%s, %s, %s, 'major', 2, ARRAY['statistical'], 'rrc_conn_setup_sr')
        RETURNING incident_id
        """,
        (_TEST_CELL_ID, start, start + timedelta(hours=1)),
    ).fetchone()
    _set_hypotheses(conn, incident_id, hypotheses)
    return str(incident_id)


def _set_hypotheses(conn, incident_id, hypotheses) -> None:
    conn.execute("DELETE FROM analytics.rca_hypotheses WHERE incident_id = %s", (incident_id,))
    for rank, (rule_id, confidence, cause) in enumerate(hypotheses, start=1):
        evidence = {
            "rule_snapshot": {"likely_cause": cause, "suggested_actions": ["Check it"]},
            "triggers": [
                {
                    "type": "concurrent_fm_alarm",
                    "alarm_type": "S1_LINK_DOWN",
                    "severity": "major",
                    "enb_id": 99,
                }
            ],
        }
        conn.execute(
            """
            INSERT INTO analytics.rca_hypotheses
                (incident_id, hypothesis_rank, rule_id, confidence, evidence)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (incident_id, rank, rule_id, confidence, Jsonb(evidence)),
        )
    conn.commit()


def _narratives(conn, ids: list[str]) -> dict[str, str | None]:
    rows = conn.execute(
        "SELECT incident_id::text, narrative FROM analytics.incidents"
        " WHERE incident_id = ANY(%s::uuid[])",
        (ids,),
    ).fetchall()
    conn.rollback()
    return dict(rows)


def test_run_writes_the_narrative_column(conn) -> None:
    inc = _insert_incident(conn, hypotheses=[("rca_001", 0.85, "S1 transport degradation")])
    assert _narratives(conn, [inc]) == {inc: None}

    assert narrate_incidents(conn, incident_ids=[inc]) == 1

    text = _narratives(conn, [inc])[inc]
    assert text.startswith("[MOCK] Major rrc_conn_setup_sr degradation on cell -2")
    assert "S1 transport degradation (rca_001, confidence 85%)" in text
    assert "major S1_LINK_DOWN on eNB 99" in text
    # What the run stored is exactly what the narrator makes of the DB rows.
    row = conn.execute(
        "SELECT incident_id, cell_id, ts_start, ts_end, severity, detection_count,"
        " methods, dominant_kpi FROM analytics.incidents WHERE incident_id = %s",
        (inc,),
    ).fetchone()
    hyps = conn.execute(
        "SELECT hypothesis_rank, rule_id, confidence, evidence FROM analytics.rca_hypotheses"
        " WHERE incident_id = %s ORDER BY hypothesis_rank",
        (inc,),
    ).fetchall()
    conn.rollback()
    assert text == narrate(build_incident(row, hyps), mode="mock")


def test_rerun_without_force_is_a_no_op(conn) -> None:
    inc = _insert_incident(conn, hypotheses=[("rca_001", 0.85, "S1 transport degradation")])
    narrate_incidents(conn, incident_ids=[inc])
    first = _narratives(conn, [inc])

    calls: list[Any] = []
    assert (
        narrate_incidents(conn, incident_ids=[inc], narrator=lambda *a, **k: calls.append(a)) == 0
    )
    assert calls == []
    assert _narratives(conn, [inc]) == first


def test_force_refresh_regenerates(conn) -> None:
    inc = _insert_incident(conn, hypotheses=[("rca_001", 0.85, "S1 transport degradation")])
    narrate_incidents(conn, incident_ids=[inc])
    _set_hypotheses(conn, inc, [("rca_003", 0.25, "Recent configuration change")])

    narrate_incidents(conn, incident_ids=[inc])  # no force: keeps the stale text
    assert "S1 transport degradation" in _narratives(conn, [inc])[inc]

    assert narrate_incidents(conn, incident_ids=[inc], force=True) == 1
    text = _narratives(conn, [inc])[inc]
    assert "Recent configuration change (rca_003, confidence 25%)" in text
    assert "Low confidence" in text


def test_narrates_an_incident_without_hypotheses(conn) -> None:
    inc = _insert_incident(conn)
    assert narrate_incidents(conn, incident_ids=[inc]) == 1
    assert "No RCA rule matched" in _narratives(conn, [inc])[inc]


def test_passes_the_top_n_hypotheses_by_rank(conn) -> None:
    inc = _insert_incident(
        conn, hypotheses=[("rca_004", 0.9, "a"), ("rca_001", 0.8, "b"), ("rca_003", 0.2, "c")]
    )
    seen: list[dict] = []

    def capture(incident: dict, **kwargs: Any) -> str:
        seen.append(incident)
        return "captured"

    narrate_incidents(conn, incident_ids=[inc], top_n=2, narrator=capture)
    (incident,) = seen
    assert [(h["hypothesis_rank"], h["rule_id"]) for h in incident["hypotheses"]] == [
        (1, "rca_004"),
        (2, "rca_001"),
    ]
    assert incident["incident"]["incident_id"] == inc
    assert _narratives(conn, [inc]) == {inc: "captured"}


def test_max_incidents_caps_the_run(conn) -> None:
    ids = [_insert_incident(conn, hours=h) for h in range(3)]
    assert narrate_incidents(conn, incident_ids=ids, max_incidents=2) == 2
    stored = _narratives(conn, ids)
    assert stored[ids[0]] is None  # oldest last: the newest two were narrated
    assert stored[ids[1]] and stored[ids[2]]
    assert narrate_incidents(conn, incident_ids=ids) == 1
