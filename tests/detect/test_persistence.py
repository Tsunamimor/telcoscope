"""Integration tests for detection persistence.

``persist_detections`` commits, so these write to the live DB under a
negative ``cell_id`` that no real cell has, and delete those rows
afterwards. Severity is ``info`` so the incident grouper ignores them.
"""

from __future__ import annotations

from datetime import UTC, datetime

import polars as pl
import psycopg
import pytest

from telcoscope.config import settings
from telcoscope.detect.persistence import persist_detections

_TEST_CELL_ID = -1
_TS = datetime(1970, 1, 1, tzinfo=UTC)
_KPIS = ("erab_setup_sr", "rrc_conn_setup_sr")


@pytest.fixture
def conn():
    """Yield a connection; remove this suite's rows before and after."""
    dsn = settings.postgres_url.replace("+psycopg", "")
    try:
        c = psycopg.connect(dsn, autocommit=True)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    with c:
        (index,) = c.execute(
            "SELECT to_regclass('analytics.uq_anomalies_ts_cell_kpi_method')"
        ).fetchone()
        if index is None:
            pytest.skip("analytics.anomalies not migrated: run `alembic upgrade head`")
        delete = "DELETE FROM analytics.anomalies WHERE cell_id = %s"
        c.execute(delete, (_TEST_CELL_ID,))
        yield c
        c.execute(delete, (_TEST_CELL_ID,))


def _detections(score: float) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {
                "ts": _TS,
                "cell_id": _TEST_CELL_ID,
                "kpi_name": kpi,
                "score": score,
                "severity": "info",
                "context": {"observed_value": score},
            }
            for kpi in _KPIS
        ]
    )


def _rows(conn):
    return conn.execute(
        """
        SELECT anomaly_uid, kpi_name, method, score, context, detected_at
        FROM analytics.anomalies WHERE cell_id = %s ORDER BY anomaly_uid
        """,
        (_TEST_CELL_ID,),
    ).fetchall()


def test_rerun_does_not_duplicate(conn):
    """Persisting the same detections twice leaves the row count stable."""
    assert persist_detections(_detections(5.0), "statistical") == 2
    first = _rows(conn)
    assert persist_detections(_detections(5.0), "statistical") == 2
    second = _rows(conn)

    assert len(first) == 2
    assert [r[:5] for r in second] == [r[:5] for r in first]


def test_rerun_updates_in_place(conn):
    """A rerun refreshes score, context and detected_at on the same rows."""
    persist_detections(_detections(5.0), "statistical")
    first = _rows(conn)
    persist_detections(_detections(9.0), "statistical")
    second = _rows(conn)

    assert [r[0] for r in second] == [r[0] for r in first]
    for old, new in zip(first, second, strict=True):
        assert new[3] == 9.0
        assert new[4] == {"observed_value": 9.0}
        assert new[5] > old[5]


def test_methods_do_not_collide(conn):
    """Two methods flagging the same point keep separate rows."""
    persist_detections(_detections(5.0), "statistical")
    persist_detections(_detections(0.1), "isolation_forest")

    assert sorted((r[2], r[3]) for r in _rows(conn)) == [
        ("isolation_forest", 0.1),
        ("isolation_forest", 0.1),
        ("statistical", 5.0),
        ("statistical", 5.0),
    ]
