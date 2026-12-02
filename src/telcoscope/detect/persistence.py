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

# Rows of this method, in the scored cells and hours, that this run did not write.
_DELETE_STALE_SQL = """
DELETE FROM analytics.anomalies
WHERE method = %(method)s
  AND cell_id = ANY(%(cells)s)
  AND ts BETWEEN %(ts_min)s AND %(ts_max)s
  AND detected_at <> %(detected_at)s
"""


def persist_detections(
    detections: pl.DataFrame, method: str, scored: pl.DataFrame | None = None
) -> int:
    """Upsert detection rows into analytics.anomalies.

    Idempotent on (ts, cell_id, kpi_name, method): re-running a detector
    over the same data updates its rows in place.

    ``scored`` is the KPI data the detector ran on. If given, the method's
    earlier detections for those cells and that time range are deleted when
    this run did not produce them, in the same transaction. Detections
    outside it are kept.

    Returns the number of rows written (inserted or updated).
    """
    if len(detections) == 0 and (scored is None or len(scored) == 0):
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
        if rows:
            cur.executemany(_UPSERT_SQL, rows)
        if scored is not None and len(scored) > 0:
            cur.execute(
                _DELETE_STALE_SQL,
                {
                    "method": method,
                    "cells": scored["cell_id"].unique().to_list(),
                    "ts_min": scored["ts"].min(),
                    "ts_max": scored["ts"].max(),
                    "detected_at": detected_at,
                },
            )
            logger.info("Deleted {} stale detections (method={})", cur.rowcount, method)

    logger.info("Persisted {} detections (method={})", len(rows), method)
    return len(rows)
