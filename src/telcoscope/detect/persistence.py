"""Persist detections from any detector to analytics.anomalies."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import polars as pl
import psycopg
from loguru import logger

from telcoscope.config import settings

_UPSERT_SQL = """
INSERT INTO analytics.anomalies
    (ts, cell_id, kpi_name, method, score, severity, context, detected_at)
VALUES
    (%(ts)s, %(cell_id)s, %(kpi_name)s, %(method)s,
     %(score)s, %(severity)s, %(context)s, %(detected_at)s)
ON CONFLICT (ts, cell_id, kpi_name, method) DO UPDATE SET
    score       = EXCLUDED.score,
    severity    = EXCLUDED.severity,
    context     = EXCLUDED.context,
    detected_at = EXCLUDED.detected_at
"""


def persist_detections(detections: pl.DataFrame, method: str) -> int:
    """Upsert detection rows into analytics.anomalies.

    Idempotent on (ts, cell_id, kpi_name, method): re-running a detector
    over the same data updates its rows in place. It does not remove
    earlier detections that the new run no longer produces.

    Returns the number of rows written (inserted or updated).
    """
    if len(detections) == 0:
        logger.info("No detections to persist")
        return 0

    detected_at = datetime.now(UTC)
    rows = [
        {
            "ts": row["ts"],
            "cell_id": row["cell_id"],
            "kpi_name": row["kpi_name"],
            "method": method,
            "score": row["score"],
            "severity": row["severity"],
            # Polars structs come out as dicts; serialise for JSONB
            "context": json.dumps({} if row.get("context") is None else row["context"]),
            "detected_at": detected_at,
        }
        for row in detections.iter_rows(named=True)
    ]

    with (
        psycopg.connect(settings.postgres_url.replace("+psycopg", "")) as conn,
        conn.cursor() as cur,
    ):
        cur.executemany(_UPSERT_SQL, rows)

    logger.info("Persisted {} detections (method={})", len(rows), method)
    return len(rows)
