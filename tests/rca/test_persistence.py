"""Integration tests for RCA hypothesis persistence.

These write and read ``analytics.rca_hypotheses`` against the live DB,
using a throwaway incident that each test inserts and deletes, so real
incidents and hypotheses are never touched. ``persist_hypotheses``
commits, so rolling back would not be enough to isolate it.

Skipped when ``analytics.incidents`` is empty (see ``conftest.py``).
"""

from __future__ import annotations

import psycopg
import pytest

from telcoscope.config import settings
from telcoscope.rca.engine import Hypothesis
from telcoscope.rca.persistence import persist_hypotheses

# No real cell has a negative id, so this marks rows as ours.
_TEST_CELL_ID = -1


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
    dsn = settings.postgres_url.replace("+psycopg", "")
    with psycopg.connect(dsn) as c:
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


@pytest.fixture
def test_incident_id(conn, existing_rows_unchanged):
    """Insert a throwaway incident; ``existing_rows_unchanged`` removes it.

    It is dated 1970 so "latest incident" queries ignore it, and already
    marked notified so the notifier never sends it.
    """
    (incident_id,) = conn.execute(
        """
        INSERT INTO analytics.incidents (
            cell_id, ts_start, ts_end, status, severity,
            detection_count, methods, notified_at
        ) VALUES (
            %s, 'epoch', 'epoch', 'closed', 'info', 1, '{statistical}', NOW()
        )
        RETURNING incident_id
        """,
        (_TEST_CELL_ID,),
    ).fetchone()
    conn.commit()
    return str(incident_id)


def _make_hypothesis(rule_id: str, confidence: float) -> Hypothesis:
    return Hypothesis(
        rule_id=rule_id,
        confidence=confidence,
        evidence={
            "rule_snapshot": {
                "name": f"Test rule {rule_id}",
                "likely_cause": "Synthetic test cause",
                "suggested_actions": ["Do a test thing"],
                "evidence_template": None,
            },
            "triggers": [
                {
                    "type": "concurrent_fm_alarm",
                    "alarm_uid": 123,
                    "alarm_type": "S1_LINK_DOWN",
                    "delta_minutes": 2.5,
                }
            ],
        },
    )


def test_persist_inserts_rows_with_ranks(conn, test_incident_id):
    """Rank is assigned by input position (1 = top)."""
    hypotheses = [
        _make_hypothesis("rca_001", 0.9),
        _make_hypothesis("rca_002", 0.6),
        _make_hypothesis("rca_003", 0.4),
    ]

    inserted = persist_hypotheses(test_incident_id, hypotheses, conn)
    assert inserted == 3

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT hypothesis_rank, rule_id, confidence
            FROM analytics.rca_hypotheses
            WHERE incident_id = %s
            ORDER BY hypothesis_rank
            """,
            (test_incident_id,),
        )
        rows = cur.fetchall()

    assert len(rows) == 3
    assert [r[0] for r in rows] == [1, 2, 3]
    assert [r[1] for r in rows] == ["rca_001", "rca_002", "rca_003"]
    assert [float(r[2]) for r in rows] == [0.9, 0.6, 0.4]


def test_persist_evidence_round_trips_through_jsonb(conn, test_incident_id):
    """Dict evidence survives the JSONB round-trip unchanged."""
    original = _make_hypothesis("rca_001", 0.8)
    persist_hypotheses(test_incident_id, [original], conn)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT evidence
            FROM analytics.rca_hypotheses
            WHERE incident_id = %s AND hypothesis_rank = 1
            """,
            (test_incident_id,),
        )
        (stored,) = cur.fetchone()

    assert stored == original.evidence
    assert stored["rule_snapshot"]["name"] == "Test rule rca_001"
    assert stored["triggers"][0]["type"] == "concurrent_fm_alarm"


def test_persist_replaces_existing_hypotheses(conn, test_incident_id):
    """A second persist replaces the first — no leftover rows."""
    first = [
        _make_hypothesis("rca_001", 0.9),
        _make_hypothesis("rca_002", 0.5),
        _make_hypothesis("rca_003", 0.3),
    ]
    persist_hypotheses(test_incident_id, first, conn)

    second = [
        _make_hypothesis("rca_004", 0.8),
        _make_hypothesis("rca_005", 0.4),
    ]
    inserted = persist_hypotheses(test_incident_id, second, conn)
    assert inserted == 2

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT rule_id, hypothesis_rank
            FROM analytics.rca_hypotheses
            WHERE incident_id = %s
            ORDER BY hypothesis_rank
            """,
            (test_incident_id,),
        )
        rows = cur.fetchall()

    # Old rule_ids should be gone entirely, not merged.
    rule_ids = {r[0] for r in rows}
    assert rule_ids == {"rca_004", "rca_005"}
    assert [r[1] for r in rows] == [1, 2]


def test_persist_empty_list_clears_existing(conn, test_incident_id):
    """Passing [] removes all hypotheses for the incident."""
    persist_hypotheses(test_incident_id, [_make_hypothesis("rca_001", 0.7)], conn)

    inserted = persist_hypotheses(test_incident_id, [], conn)
    assert inserted == 0

    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM analytics.rca_hypotheses WHERE incident_id = %s",
            (test_incident_id,),
        )
        (count,) = cur.fetchone()

    assert count == 0


def test_persist_is_idempotent(conn, test_incident_id):
    """Same input twice leaves the same final state."""
    hypotheses = [
        _make_hypothesis("rca_001", 0.9),
        _make_hypothesis("rca_002", 0.6),
    ]

    persist_hypotheses(test_incident_id, hypotheses, conn)
    persist_hypotheses(test_incident_id, hypotheses, conn)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT rule_id, hypothesis_rank, confidence
            FROM analytics.rca_hypotheses
            WHERE incident_id = %s
            ORDER BY hypothesis_rank
            """,
            (test_incident_id,),
        )
        rows = cur.fetchall()

    assert len(rows) == 2
    assert rows[0][0] == "rca_001"
    assert rows[1][0] == "rca_002"


# --- narrative invalidation (BKL-020) ----------------------------------------


def _narrative(conn, incident_id):
    (text,) = conn.execute(
        "SELECT narrative FROM analytics.incidents WHERE incident_id = %s", (incident_id,)
    ).fetchone()
    conn.rollback()
    return text


def _set_narrative(conn, incident_id):
    conn.execute(
        "UPDATE analytics.incidents SET narrative = 'old text' WHERE incident_id = %s",
        (incident_id,),
    )
    conn.commit()


def test_persist_unchanged_hypotheses_keep_the_narrative(conn, test_incident_id):
    """Every `make rca` rewrites every incident; the same output is no change."""
    hypotheses = [_make_hypothesis("rca_001", 0.7123), _make_hypothesis("rca_003", 0.05)]
    persist_hypotheses(test_incident_id, hypotheses, conn)
    _set_narrative(conn, test_incident_id)

    persist_hypotheses(test_incident_id, hypotheses, conn)
    assert _narrative(conn, test_incident_id) == "old text"


@pytest.mark.parametrize(
    "change",
    [
        lambda hs: [hs[0], _make_hypothesis("rca_004", 0.3)],  # another rule
        lambda hs: hs[::-1],  # re-ranked
        lambda hs: [_make_hypothesis("rca_001", 0.7124), hs[1]],  # confidence
        lambda hs: hs[:1],  # one fewer
        lambda hs: [],  # none left
        lambda hs: [
            Hypothesis(hs[0].rule_id, hs[0].confidence, {**hs[0].evidence, "anchor_ts": "x"}),
            hs[1],
        ],  # evidence
    ],
    ids=["rule", "rank", "confidence", "fewer", "none", "evidence"],
)
def test_persist_changed_hypotheses_clear_the_narrative(conn, test_incident_id, change):
    hypotheses = [_make_hypothesis("rca_001", 0.7123), _make_hypothesis("rca_003", 0.05)]
    persist_hypotheses(test_incident_id, hypotheses, conn)
    _set_narrative(conn, test_incident_id)

    persist_hypotheses(test_incident_id, change(hypotheses), conn)
    assert _narrative(conn, test_incident_id) is None


def test_persist_first_hypotheses_clear_a_no_cause_narrative(conn, test_incident_id):
    """A narrative written when no rule matched is stale once one does."""
    _set_narrative(conn, test_incident_id)
    persist_hypotheses(test_incident_id, [], conn)
    assert _narrative(conn, test_incident_id) == "old text"

    persist_hypotheses(test_incident_id, [_make_hypothesis("rca_002", 0.7)], conn)
    assert _narrative(conn, test_incident_id) is None
