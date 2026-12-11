"""Write incidents to analytics.incidents, removing the ones they replace.

Idempotent on (cell_id, ts_start): rerunning the grouper on the same
anomalies produces the same incidents at the same timestamps, so the
upsert replaces in place rather than duplicating.

When the anomalies have changed, some stored incidents are no longer
produced. See ``plan_changes`` for what happens to them.

An update that changes a field the narrator reads (or the start time)
clears the incident's narrative, so ``make narrate`` writes it again
(BKL-020). An update that changes nothing keeps it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from loguru import logger

from telcoscope.config import settings
from telcoscope.incidents.grouper import Incident

_UPSERT_SQL = """
INSERT INTO analytics.incidents
    (cell_id, ts_start, ts_end, status, severity,
     detection_count, methods, dominant_kpi)
VALUES
    (%(cell_id)s, %(ts_start)s, %(ts_end)s, 'open', %(severity)s,
     %(detection_count)s, %(methods)s, %(dominant_kpi)s)
ON CONFLICT (cell_id, ts_start) DO UPDATE SET
    -- BKL-020: a narrative written from the old values is stale
    narrative       = CASE
        WHEN (incidents.ts_end, incidents.severity, incidents.detection_count,
              incidents.methods, incidents.dominant_kpi)
             IS DISTINCT FROM
             (EXCLUDED.ts_end, EXCLUDED.severity, EXCLUDED.detection_count,
              EXCLUDED.methods, EXCLUDED.dominant_kpi)
        THEN NULL
        ELSE incidents.narrative
    END,
    ts_end          = EXCLUDED.ts_end,
    severity        = EXCLUDED.severity,
    detection_count = EXCLUDED.detection_count,
    methods         = EXCLUDED.methods,
    dominant_kpi    = EXCLUDED.dominant_kpi,
    updated_at      = NOW()
"""

_QUERY_EXISTING = """
SELECT incident_id, cell_id, ts_start, ts_end, status, notified_at
FROM analytics.incidents
ORDER BY cell_id, ts_start
FOR UPDATE
"""

# The narrative gives the start time, so a moved incident loses it
_MOVE_SQL = "UPDATE analytics.incidents SET ts_start = %s, narrative = NULL WHERE incident_id = %s"

_INHERIT_NOTIFIED_SQL = """
UPDATE analytics.incidents SET notified_at = %s
WHERE cell_id = %s AND ts_start = %s AND notified_at IS NULL
"""

_DELETE_SQL = "DELETE FROM analytics.incidents WHERE incident_id = ANY(%s)"

_Key = tuple[int, datetime]


@dataclass
class Changes:
    """What to do with stored incidents before and after the upsert."""

    move: dict[Any, _Key] = field(default_factory=dict)  # incident_id -> new key
    inherit: dict[_Key, datetime] = field(default_factory=dict)  # key -> notified_at
    delete: list[Any] = field(default_factory=list)  # incident_ids


def plan_changes(
    existing: list[tuple[Any, int, datetime, datetime, str, datetime | None]],
    incidents: list[Incident],
    scope: tuple[datetime, datetime],
) -> Changes:
    """Match stored incidents (``_QUERY_EXISTING`` rows) with the regrouped ones.

    A stored incident is stale if it is open, starts within ``scope`` and is
    not among ``incidents``. An incident with a new start time takes over a
    stale one it overlaps on the same cell, keeping its id, and otherwise is
    inserted. Either way, if any incident it overlaps was already notified
    then so is it, so regrouping never repeats a notification. Stale
    incidents that nothing takes over are deleted.
    """
    changes = Changes()
    keys = {(i.cell_id, i.ts_start) for i in incidents}
    by_cell: dict[int, list[tuple]] = {}
    for row in existing:
        by_cell.setdefault(row[1], []).append(row)
    stored = {(row[1], row[2]) for row in existing}
    stale = {
        row[0]
        for row in existing
        if (row[1], row[2]) not in keys and row[4] == "open" and scope[0] <= row[2] <= scope[1]
    }

    for inc in sorted(incidents, key=lambda i: (i.cell_id, i.ts_start)):
        key = (inc.cell_id, inc.ts_start)
        if key in stored:
            continue
        overlaps = [
            row
            for row in by_cell.get(inc.cell_id, [])
            if row[2] <= inc.ts_end and row[3] >= inc.ts_start
        ]
        notified = [row[5] for row in overlaps if row[5] is not None]
        if notified:
            changes.inherit[key] = min(notified)
        available = [row for row in overlaps if row[0] in stale]
        if available:
            # A notified one first, so its record of that survives.
            taken = min(available, key=lambda row: (row[5] is None, row[2]))
            changes.move[taken[0]] = key
            stale.remove(taken[0])

    changes.delete = [row[0] for row in existing if row[0] in stale]
    return changes


def write_incidents(
    incidents: list[Incident], scope: tuple[datetime, datetime] | None = None
) -> int:
    """Upsert a list of Incidents into analytics.incidents.

    With ``scope`` (the time range the detectors scored), also removes the
    stored incidents that are no longer produced, in the same transaction.
    An empty list removes nothing: it more likely means that detection has
    not run than that every incident is gone.

    Returns the number of rows written (inserted or updated).
    """
    if not incidents:
        logger.info("No incidents to persist")
        return 0

    rows = [
        {
            "cell_id": inc.cell_id,
            "ts_start": inc.ts_start,
            "ts_end": inc.ts_end,
            "severity": inc.severity,
            "detection_count": inc.detection_count,
            "methods": list(inc.methods),  # tuple -> list for psycopg ARRAY
            "dominant_kpi": inc.dominant_kpi,
        }
        for inc in incidents
    ]

    with (
        psycopg.connect(settings.postgres_url.replace("+psycopg", "")) as conn,
        conn.cursor() as cur,
    ):
        changes = Changes()
        if scope is not None:
            cur.execute(_QUERY_EXISTING)
            changes = plan_changes(cur.fetchall(), incidents, scope)
        for incident_id, (_, ts_start) in changes.move.items():
            cur.execute(_MOVE_SQL, (ts_start, incident_id))
        cur.executemany(_UPSERT_SQL, rows)
        for (cell_id, ts_start), notified_at in changes.inherit.items():
            cur.execute(_INHERIT_NOTIFIED_SQL, (notified_at, cell_id, ts_start))
        if changes.delete:
            cur.execute(_DELETE_SQL, (changes.delete,))

    if changes.move or changes.delete:
        logger.warning(
            "Regrouped: {} incidents moved to a new start time, {} deleted",
            len(changes.move),
            len(changes.delete),
        )
    logger.info("Persisted {} incidents", len(rows))
    return len(rows)
