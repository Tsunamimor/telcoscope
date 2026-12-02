"""Integration tests for detection persistence.

``persist_detections`` commits, so these write to the live DB under a
negative ``cell_id`` that no real cell has, and delete those rows
afterwards. Severity is ``info`` so the incident grouper ignores them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl
import psycopg
import pytest

from telcoscope.config import settings
from telcoscope.detect import run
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


def _scored(*hours: int, cell_id: int = _TEST_CELL_ID) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "ts": [_TS + timedelta(hours=h) for h in hours],
            "cell_id": [cell_id] * len(hours),
        }
    )


def test_stale_detections_are_deleted(conn):
    """Only this method's rows, in the scored cells and hours, unless rewritten."""
    one = _detections(5.0).head(1)
    for hour in (-1, 0, 2, 3):
        moved = _detections(5.0).with_columns(pl.col("ts") + timedelta(hours=hour))
        persist_detections(moved, "statistical")
    persist_detections(_detections(0.1), "isolation_forest")

    assert persist_detections(one, "statistical", scored=_scored(0, 2)) == 1

    rows = conn.execute(
        "SELECT ts, kpi_name, method FROM analytics.anomalies WHERE cell_id = %s", (_TEST_CELL_ID,)
    ).fetchall()
    expected = {(_TS, one["kpi_name"][0], "statistical")}
    expected |= {(_TS, kpi, "isolation_forest") for kpi in _KPIS}
    for hour in (-1, 3):  # outside the scored range
        expected |= {(_TS + timedelta(hours=hour), kpi, "statistical") for kpi in _KPIS}
    assert set(rows) == expected
    assert len(rows) == len(expected)


def test_stale_detections_survive_without_scored_data(conn):
    persist_detections(_detections(5.0), "statistical")
    empty = _detections(5.0).head(0)
    assert persist_detections(_detections(5.0).head(1), "statistical") == 1
    assert persist_detections(empty, "statistical") == 0
    assert persist_detections(empty, "statistical", scored=_scored()) == 0
    assert persist_detections(empty, "statistical", scored=_scored(0, cell_id=-9)) == 0
    assert len(_rows(conn)) == 2


def test_no_detections_still_clears_stale_ones(conn):
    persist_detections(_detections(5.0), "statistical")
    assert persist_detections(_detections(5.0).head(0), "statistical", scored=_scored(0)) == 0
    assert _rows(conn) == []


def test_run_clears_stale_rows_of_both_methods(monkeypatch):
    kpis = _scored(0)
    calls = []
    monkeypatch.setattr(run, "load_mart_kpi_cell_hourly", lambda: kpis)
    for name in ("StatisticalDetector", "IsolationForestDetector"):
        real = getattr(run, name)
        monkeypatch.setattr(real, "detect", lambda self, k: k.head(0))
    monkeypatch.setattr(
        run, "persist_detections", lambda d, method, scored: calls.append((method, scored)) or 0
    )
    run.run_all_detectors()
    assert [m for m, _ in calls] == ["statistical", "isolation_forest"]
    assert all(scored is kpis for _, scored in calls)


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
