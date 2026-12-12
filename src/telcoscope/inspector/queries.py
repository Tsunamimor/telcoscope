"""Read incidents, anomalies and their surroundings from the database.

The read layer behind both presentation apps: the Streamlit incident
inspector and the HTTP API. Every function takes an open psycopg
connection and returns plain Python (dicts and lists), so the page can
cache the results, the API can validate them into its response models,
and the tests can check them without either.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

KPIS: tuple[str, ...] = (
    "rrc_conn_setup_sr",
    "erab_setup_sr",
    "erab_drop_rate",
    "intra_lte_ho_sr",
    "dl_user_throughput_kbps",
    "cell_availability_pct",
)
"""The KPI columns of ``mart_kpi_cell_hourly``, in the mart's order."""

# How much of the cell's history the timeline shows around an incident:
# a day before, so the drop stands out against a normal day, and half a
# day after, to show whether it recovered.
CONTEXT_BEFORE = timedelta(hours=24)
CONTEXT_AFTER = timedelta(hours=12)

# Alarms near the incident: the RCA alarm triggers look up to 30 minutes
# either side of a detection, so an hour either side shows every alarm
# they could have matched, and the ones just outside.
ALARM_MARGIN = timedelta(hours=1)

# CM changes before the incident: the RCA rule looks back 60 minutes;
# a day shows the cell's recent change history.
CM_LOOKBACK = timedelta(hours=24)


@dataclass(frozen=True)
class Window:
    """The incident's own hours and the context shown around them."""

    ts_start: datetime
    ts_end: datetime

    @property
    def view_start(self) -> datetime:
        """Start of the timeline: a day before the incident."""
        return self.ts_start - CONTEXT_BEFORE

    @property
    def view_end(self) -> datetime:
        """End of the timeline: half a day after the incident's last hour."""
        return self.ts_end + CONTEXT_AFTER


_LIST_SQL = """
    SELECT i.incident_id, i.ts_start, i.ts_end, i.cell_id, c.enb_id,
           i.severity, i.dominant_kpi, i.detection_count, i.methods,
           h.rule_id AS top_rule, h.confidence AS top_confidence,
           i.narrative IS NOT NULL AS narrated
    FROM analytics.incidents i
    LEFT JOIN dims.dim_cell c ON c.cell_id = i.cell_id
    LEFT JOIN analytics.rca_hypotheses h
           ON h.incident_id = i.incident_id AND h.hypothesis_rank = 1
    WHERE (%(severities)s::text[] IS NULL OR i.severity = ANY(%(severities)s::text[]))
      AND (%(kpis)s::text[] IS NULL OR i.dominant_kpi = ANY(%(kpis)s::text[]))
      AND (%(rules)s::text[] IS NULL OR h.rule_id = ANY(%(rules)s::text[])
           OR (%(no_rule)s AND h.rule_id IS NULL))
      AND (%(cell_id)s::bigint IS NULL OR i.cell_id = %(cell_id)s::bigint)
      AND (%(since)s::timestamptz IS NULL OR i.ts_end >= %(since)s::timestamptz)
      AND (%(until)s::timestamptz IS NULL OR i.ts_start < %(until)s::timestamptz)
    ORDER BY i.ts_start DESC, i.incident_id
    LIMIT %(limit)s OFFSET %(offset)s
"""

NO_RULE = "(no matching rule)"
"""The rule filter's value for incidents no RCA rule matched."""


def list_incidents(
    conn: psycopg.Connection,
    *,
    severities: list[str] | None = None,
    kpis: list[str] | None = None,
    rules: list[str] | None = None,
    cell_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 1000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Incidents matching every filter given, newest first.

    ``None`` (or an empty list) means no filter. ``rules`` filters on the
    top-ranked hypothesis; include ``NO_RULE`` to keep incidents without
    one. ``since``/``until`` keep incidents that overlap that range.
    """
    rule_ids = [r for r in rules or [] if r != NO_RULE]
    no_rule = NO_RULE in (rules or [])
    params = {
        "severities": severities or None,
        "kpis": kpis or None,
        "rules": rule_ids if rules else None,
        "no_rule": no_rule,
        "cell_id": cell_id,
        "since": since,
        "until": until,
        "limit": limit,
        "offset": offset,
    }
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_LIST_SQL, params)
        rows = cur.fetchall()
    for row in rows:
        row["incident_id"] = str(row["incident_id"])
        row["methods"] = list(row["methods"] or [])
        if row["top_confidence"] is not None:
            row["top_confidence"] = float(row["top_confidence"])
    return rows


_ANOMALIES_SQL = """
    SELECT anomaly_uid, ts, cell_id, kpi_name, method, score, severity, context, detected_at
    FROM analytics.anomalies
    WHERE (%(severities)s::text[] IS NULL OR severity = ANY(%(severities)s::text[]))
      AND (%(kpis)s::text[] IS NULL OR kpi_name = ANY(%(kpis)s::text[]))
      AND (%(methods)s::text[] IS NULL OR method = ANY(%(methods)s::text[]))
      AND (%(cell_id)s::bigint IS NULL OR cell_id = %(cell_id)s::bigint)
      AND (%(since)s::timestamptz IS NULL OR ts >= %(since)s::timestamptz)
      AND (%(until)s::timestamptz IS NULL OR ts < %(until)s::timestamptz)
    ORDER BY ts DESC, anomaly_uid DESC
    LIMIT %(limit)s OFFSET %(offset)s
"""


def list_anomalies(
    conn: psycopg.Connection,
    *,
    severities: list[str] | None = None,
    kpis: list[str] | None = None,
    methods: list[str] | None = None,
    cell_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 1000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Detections matching every filter given, newest KPI hour first.

    ``None`` (or an empty list) means no filter; ``since`` is inclusive
    and ``until`` exclusive, both on the KPI hour (``ts``).
    """
    params = {
        "severities": severities or None,
        "kpis": kpis or None,
        "methods": methods or None,
        "cell_id": cell_id,
        "since": since,
        "until": until,
        "limit": limit,
        "offset": offset,
    }
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_ANOMALIES_SQL, params)
        return cur.fetchall()


_FILTER_OPTIONS_SQL = """
    SELECT
      (SELECT min(ts_start) FROM analytics.incidents) AS first_start,
      (SELECT max(ts_end) FROM analytics.incidents) AS last_end,
      (SELECT coalesce(array_agg(DISTINCT rule_id ORDER BY rule_id), '{}')
         FROM analytics.rca_hypotheses WHERE hypothesis_rank = 1) AS rules
"""


def filter_options(conn: psycopg.Connection) -> dict[str, Any]:
    """The incidents' date range and the rules that rank first anywhere."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_FILTER_OPTIONS_SQL)
        row = cur.fetchone()
    assert row is not None  # an aggregate-only SELECT always returns a row
    return {"first_start": row["first_start"], "last_end": row["last_end"], "rules": row["rules"]}


_INCIDENT_SQL = """
    SELECT i.incident_id, i.cell_id, i.ts_start, i.ts_end, i.status,
           i.severity, i.detection_count, i.methods, i.dominant_kpi,
           i.narrative, i.notified_at, i.created_at, i.updated_at,
           c.cell_name, c.enb_id, c.sector, c.archetype,
           e.enb_name, e.region, e.site_id, v.vendor_name
    FROM analytics.incidents i
    LEFT JOIN dims.dim_cell c ON c.cell_id = i.cell_id
    LEFT JOIN dims.dim_enb e ON e.enb_id = c.enb_id
    LEFT JOIN dims.dim_vendor v ON v.vendor_id = e.vendor_id
    WHERE i.incident_id = %s::uuid
"""


def get_incident(conn: psycopg.Connection, incident_id: str) -> dict[str, Any] | None:
    """One incident with its cell, eNB and vendor, or None if there is none.

    A malformed ID is treated as not found rather than raising, because
    it usually arrives from a URL.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        try:
            cur.execute(_INCIDENT_SQL, (incident_id,))
        except psycopg.errors.InvalidTextRepresentation:
            conn.rollback()
            return None
        row = cur.fetchone()
    if row is None:
        return None
    row["incident_id"] = str(row["incident_id"])
    row["methods"] = list(row["methods"] or [])
    return row


_HYPOTHESES_SQL = """
    SELECT hypothesis_rank, rule_id, confidence, evidence
    FROM analytics.rca_hypotheses
    WHERE incident_id = %s::uuid
    ORDER BY hypothesis_rank
"""


def get_hypotheses(conn: psycopg.Connection, incident_id: str) -> list[dict[str, Any]]:
    """The incident's RCA hypotheses, best first."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_HYPOTHESES_SQL, (incident_id,))
        rows = cur.fetchall()
    for row in rows:
        row["confidence"] = float(row["confidence"])
    return rows


# The statistical detector's baseline: per cell, the median of the KPI at
# the same hour of the same weekday across all the data (detect/statistical.py
# groups on polars' weekday and hour, which match ISO dow and hour in UTC).
_KPI_SERIES_SQL = """
    WITH cell AS (
        SELECT ts,
               extract(isodow FROM ts AT TIME ZONE 'UTC') AS dow,
               extract(hour FROM ts AT TIME ZONE 'UTC') AS hod,
               {kpis}
        FROM dbt_dev_marts.mart_kpi_cell_hourly
        WHERE cell_id = %(cell_id)s
    ),
    baseline AS (
        SELECT dow, hod, {medians}
        FROM cell
        GROUP BY dow, hod
    )
    SELECT c.ts, {pairs}
    FROM cell c
    JOIN baseline b USING (dow, hod)
    WHERE c.ts BETWEEN %(start)s AND %(end)s
    ORDER BY c.ts
"""


def get_kpi_series(
    conn: psycopg.Connection, cell_id: int, start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Hourly KPIs for one cell, each with its seasonal baseline.

    Each row has ``ts``, every KPI in ``KPIS`` and ``<kpi>_baseline``:
    the median for that hour of the week, as the statistical detector
    computes it.
    """
    sql = _KPI_SERIES_SQL.format(
        kpis=", ".join(f"{k}::double precision AS {k}" for k in KPIS),
        medians=", ".join(f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {k}) AS {k}" for k in KPIS),
        pairs=", ".join(f"c.{k}, b.{k} AS {k}_baseline" for k in KPIS),
    )
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, {"cell_id": cell_id, "start": start, "end": end})
        return cur.fetchall()


_DETECTIONS_SQL = """
    SELECT anomaly_uid, ts, cell_id, kpi_name, method, score, severity, context, detected_at
    FROM analytics.anomalies
    WHERE cell_id = %(cell_id)s AND ts BETWEEN %(start)s AND %(end)s
    ORDER BY ts, kpi_name, method
"""


def get_detections(
    conn: psycopg.Connection, cell_id: int, start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Every detection on the cell in the range, ``info`` included."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_DETECTIONS_SQL, {"cell_id": cell_id, "start": start, "end": end})
        return cur.fetchall()


_ALARMS_SQL = """
    SELECT alarm_uid, raised_at, cleared_at, cell_id, alarm_type, severity, source_system
    FROM raw.fm_alarms
    WHERE enb_id = %(enb_id)s
      AND raised_at <= %(end)s
      AND (cleared_at IS NULL OR cleared_at >= %(start)s)
    ORDER BY raised_at, alarm_uid
"""


def get_alarms(conn: psycopg.Connection, enb_id: int, window: Window) -> list[dict[str, Any]]:
    """Alarms on the eNB that were active within an hour of the incident."""
    params = {
        "enb_id": enb_id,
        "start": window.ts_start - ALARM_MARGIN,
        "end": window.ts_end + ALARM_MARGIN,
    }
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_ALARMS_SQL, params)
        return cur.fetchall()


_CM_SQL = """
    SELECT m.change_uid, m.changed_at, m.cell_id, m.parameter, m.old_value,
           m.new_value, m.changed_by
    FROM raw.cm_changes m
    JOIN dims.dim_cell c ON c.cell_id = m.cell_id
    WHERE c.enb_id = %(enb_id)s
      AND m.changed_at BETWEEN %(start)s AND %(end)s
    ORDER BY m.changed_at, m.change_uid
"""


def get_cm_changes(conn: psycopg.Connection, enb_id: int, window: Window) -> list[dict[str, Any]]:
    """CM changes on any cell of the eNB from a day before to the incident's end."""
    params = {"enb_id": enb_id, "start": window.ts_start - CM_LOOKBACK, "end": window.ts_end}
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_CM_SQL, params)
        return cur.fetchall()


_NEIGHBOURS_SQL = """
    SELECT c.cell_id, c.cell_name,
           count(a.anomaly_uid) FILTER (WHERE a.severity <> 'info') AS detections,
           coalesce(array_agg(DISTINCT a.kpi_name ORDER BY a.kpi_name)
                    FILTER (WHERE a.severity <> 'info'), '{}') AS kpis
    FROM dims.dim_cell c
    LEFT JOIN analytics.anomalies a
           ON a.cell_id = c.cell_id AND a.ts BETWEEN %(start)s AND %(end)s
    WHERE c.enb_id = %(enb_id)s AND c.cell_id <> %(cell_id)s
    GROUP BY c.cell_id, c.cell_name
    ORDER BY c.cell_id
"""


def get_neighbours(
    conn: psycopg.Connection, enb_id: int, cell_id: int, window: Window
) -> list[dict[str, Any]]:
    """The eNB's other cells, with their detections during the incident."""
    params = {"enb_id": enb_id, "cell_id": cell_id, "start": window.ts_start, "end": window.ts_end}
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(_NEIGHBOURS_SQL, params)
        return cur.fetchall()
