"""End-to-end: query anomalies → group → upsert incidents → notify new ones."""

from __future__ import annotations

import math
import os
import sys
import time
from typing import Any

import psycopg
from loguru import logger
from psycopg.rows import dict_row

from telcoscope.config import settings
from telcoscope.incidents.grouper import group_anomalies
from telcoscope.incidents.notifier import (
    WebhookVerificationError,
    notify,
    verify_endpoint,
    webhook_configured,
)
from telcoscope.incidents.persistence import write_incidents

# score breaks dominant_kpi ties in the grouper
_QUERY_ANOMALIES = """
SELECT cell_id, ts, severity, method, kpi_name, score
FROM analytics.anomalies
WHERE severity != 'info'
ORDER BY cell_id, ts
"""

# The time range the detectors score: incidents outside it are never removed.
_QUERY_SCORED_RANGE = """
SELECT min(ts) AS ts_min, max(ts) AS ts_max
FROM dbt_dev_marts.mart_kpi_cell_hourly
"""

_QUERY_UNNOTIFIED = """
SELECT incident_id, cell_id, ts_start, ts_end, severity,
       detection_count, methods, dominant_kpi
FROM analytics.incidents
WHERE notified_at IS NULL
ORDER BY ts_start
"""

_MARK_NOTIFIED = """
UPDATE analytics.incidents
   SET notified_at = NOW(),
       updated_at  = NOW()
 WHERE incident_id = %(incident_id)s
"""


class NotifyConfigError(Exception):
    """A notifier environment variable has an unusable value."""


def main() -> int:
    """Group, upsert and notify. Returns a process exit code."""
    dsn = settings.postgres_url.replace("+psycopg", "")

    # 1. Load anomalies, group, upsert incidents
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(_QUERY_ANOMALIES)
        anomalies = cur.fetchall()
        cur.execute(_QUERY_SCORED_RANGE)
        scored = cur.fetchone()
    logger.info("Loaded {} anomalies", len(anomalies))

    incidents = group_anomalies(anomalies)
    compression = len(anomalies) / max(len(incidents), 1)
    logger.info(
        "Grouped {} anomalies into {} incidents ({:.1f}x compression)",
        len(anomalies),
        len(incidents),
        compression,
    )

    scope = None
    if scored is not None and scored["ts_min"] is not None:
        scope = (scored["ts_min"], scored["ts_max"])
    written = write_incidents(incidents, scope)
    logger.info("Upserted {} incidents", written)

    # 2. Notify any unnotified incidents (both newly opened and prior retry failures)
    try:
        notify_unnotified(dsn)
    except NotifyConfigError as e:
        logger.error("Invalid notifier setting, nothing sent or marked notified: {}", e)
        return 1
    except WebhookVerificationError as e:
        logger.error("Webhook not verified, nothing sent or marked notified: {}", e)
        return 1
    return 0


def _notify_limits() -> tuple[float, int]:
    """Read (seconds between POSTs, max POSTs per run); 0 disables either.

    Raises:
        NotifyConfigError: if either variable isn't a non-negative number.
    """
    try:
        sleep_seconds = float(os.getenv("INCIDENT_NOTIFY_SLEEP_SECONDS") or 0.5)
        max_per_run = int(os.getenv("INCIDENT_NOTIFY_MAX_PER_RUN") or 100)
    except ValueError as e:
        raise NotifyConfigError(str(e)) from None
    if not (math.isfinite(sleep_seconds) and sleep_seconds >= 0 and max_per_run >= 0):
        raise NotifyConfigError(
            "INCIDENT_NOTIFY_SLEEP_SECONDS and INCIDENT_NOTIFY_MAX_PER_RUN must not be negative"
        )
    return sleep_seconds, max_per_run


def notify_unnotified(dsn: str) -> None:
    """Fetch incidents with notified_at IS NULL, notify, then mark.

    Verifies the webhook first if anything is pending, so a wrong URL
    can't mark incidents as notified. Each mark is committed as soon as
    its POST succeeds, so an interrupted run resends at most one incident.
    """
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(_QUERY_UNNOTIFIED)
        pending = cur.fetchall()
        conn.commit()  # don't hold a transaction open while sending

        logger.info("Found {} unnotified incidents", len(pending))

        batch: list[dict[str, Any]] = []
        sleep_seconds = 0.0
        if pending and webhook_configured():
            sleep_seconds, max_per_run = _notify_limits()
            verify_endpoint()
            batch = pending[:max_per_run] if max_per_run else pending

        sent = 0
        for i, incident in enumerate(batch):
            if i and sleep_seconds:
                time.sleep(sleep_seconds)
            if notify(incident):
                cur.execute(_MARK_NOTIFIED, {"incident_id": incident["incident_id"]})
                conn.commit()
                sent += 1

    logger.info(
        "Notification pass done: {} sent, {} failed, {} not attempted",
        sent,
        len(batch) - sent,
        len(pending) - len(batch),
    )


if __name__ == "__main__":
    sys.exit(main())
