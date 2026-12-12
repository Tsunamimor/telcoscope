"""telcoscope HTTP API: read-only programmatic access to incidents and anomalies.

Run locally (with the database populated by the pipeline)::

    make api        # uvicorn apps.api.main:app --reload --port 8000

Interactive docs at ``/docs``, the OpenAPI schema at ``/openapi.json``.

Endpoints:
    GET /health                              liveness: the process is up
    GET /ready                               readiness: the database answers
    GET /version                             package version
    GET /incidents                           filtered list, newest first
    GET /incidents/{incident_id}             one incident with its hypotheses
    GET /incidents/{incident_id}/detections  the detections in its hours
    GET /incidents/{incident_id}/alarms      alarms on its eNB, within an hour
    GET /incidents/{incident_id}/cm-changes  CM changes on its eNB, the day before
    GET /incidents/{incident_id}/kpis        hourly KPIs and baselines around it
    GET /anomalies                           filtered detections, newest first

It reads through ``telcoscope.inspector.queries``, the same layer as the
Streamlit inspector, so the two always agree. Every request gets its own
read-only connection; the API never writes.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from apps.api.models import (
    Alarm,
    CmChange,
    Detection,
    DetectionSeverity,
    Hypothesis,
    IncidentDetail,
    IncidentSummary,
    Kpi,
    KpiPoint,
    Method,
    Page,
    Severity,
)
from telcoscope import __version__
from telcoscope.config import settings
from telcoscope.inspector import queries
from telcoscope.inspector.view import hypothesis_cards

app = FastAPI(
    title="telcoscope",
    version=__version__,
    description="Read-only access to telcoscope's incidents, RCA hypotheses and anomalies.",
)

MAX_LIMIT = 1000
NO_RULE = "none"
"""The ``rule`` filter's value for incidents no RCA rule matched."""


def get_conn() -> Iterator[psycopg.Connection]:
    """A read-only connection for one request."""
    with psycopg.connect(settings.postgres_url_libpq) as conn:
        conn.read_only = True
        yield conn


Conn = Annotated[psycopg.Connection, Depends(get_conn)]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT, description="Page size.")]
Offset = Annotated[int, Query(ge=0, description="Rows to skip.")]
Since = Annotated[datetime | None, Query(description="ISO 8601; give a timezone.")]
Until = Annotated[datetime | None, Query(description="ISO 8601; give a timezone.")]


@app.exception_handler(psycopg.OperationalError)
def database_unavailable(request: Request, exc: psycopg.OperationalError) -> JSONResponse:
    """A database that can't be reached is a 503, not a 500."""
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})


def _page(items: list[Any], limit: int, offset: int) -> dict[str, Any]:
    full = len(items) == limit
    return {
        "items": items,
        "limit": limit,
        "offset": offset,
        "next_offset": offset + limit if full else None,
    }


def _incident_or_404(conn: psycopg.Connection, incident_id: UUID) -> dict[str, Any]:
    incident = queries.get_incident(conn, str(incident_id))
    if incident is None:
        raise HTTPException(status_code=404, detail=f"No incident {incident_id}")
    return incident


def _window(incident: dict[str, Any]) -> queries.Window:
    return queries.Window(incident["ts_start"], incident["ts_end"])


# --- service ------------------------------------------------------------------


@app.get("/health", tags=["service"])
def health() -> dict[str, str]:
    """Liveness probe: answers without touching the database."""
    return {"status": "ok"}


@app.get("/ready", tags=["service"], responses={503: {"description": "Database unavailable"}})
def ready(conn: Conn) -> dict[str, str]:
    """Readiness probe: the database answers a query."""
    conn.execute("SELECT 1")
    return {"status": "ready"}


@app.get("/version", tags=["service"])
def version() -> dict[str, str]:
    """The running package version."""
    return {"version": __version__}


# --- incidents ----------------------------------------------------------------


@app.get("/incidents", tags=["incidents"])
def list_incidents(
    conn: Conn,
    severity: Annotated[list[Severity] | None, Query()] = None,
    kpi: Annotated[list[Kpi] | None, Query(description="Dominant KPI.")] = None,
    rule: Annotated[
        list[str] | None,
        Query(description=f"Top-ranked rule ID; '{NO_RULE}' for incidents no rule matched."),
    ] = None,
    cell_id: int | None = None,
    since: Since = None,
    until: Until = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> Page[IncidentSummary]:
    """Incidents matching every filter, newest first.

    Repeat a list parameter to match any of its values
    (``?severity=critical&severity=major``). ``since``/``until`` keep
    incidents that overlap the range.
    """
    rules = [queries.NO_RULE if r == NO_RULE else r for r in rule] if rule else None
    rows = queries.list_incidents(
        conn,
        severities=list(severity) if severity else None,
        kpis=list(kpi) if kpi else None,
        rules=rules,
        cell_id=cell_id,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    return Page[IncidentSummary].model_validate(_page(rows, limit, offset))


@app.get(
    "/incidents/{incident_id}",
    tags=["incidents"],
    responses={404: {"description": "No such incident"}},
)
def get_incident(incident_id: UUID, conn: Conn) -> IncidentDetail:
    """One incident with its cell, eNB, narrative and ranked RCA hypotheses."""
    incident = _incident_or_404(conn, incident_id)
    hypotheses = queries.get_hypotheses(conn, str(incident_id))
    cards = [
        Hypothesis(
            rank=card["rank"],
            rule_id=card["rule_id"],
            name=card["name"],
            likely_cause=card["cause"],
            confidence=card["confidence"],
            confidence_tier=card["tier"],
            lead=card["lead"],
            evidence_summary=card["evidence"],
            suggested_actions=card["actions"],
            evidence=h["evidence"],
        )
        for card, h in zip(hypothesis_cards(hypotheses), hypotheses, strict=True)
    ]
    return IncidentDetail.model_validate({**incident, "hypotheses": cards})


@app.get(
    "/incidents/{incident_id}/detections",
    tags=["incidents"],
    responses={404: {"description": "No such incident"}},
)
def incident_detections(incident_id: UUID, conn: Conn) -> list[Detection]:
    """Every detection on the incident's cell in its hours, ``info`` included."""
    incident = _incident_or_404(conn, incident_id)
    rows = queries.get_detections(
        conn, incident["cell_id"], incident["ts_start"], incident["ts_end"]
    )
    return [Detection.model_validate(r) for r in rows]


@app.get(
    "/incidents/{incident_id}/alarms",
    tags=["incidents"],
    responses={404: {"description": "No such incident"}},
)
def incident_alarms(incident_id: UUID, conn: Conn) -> list[Alarm]:
    """Alarms on the incident's eNB that were active within an hour of it."""
    incident = _incident_or_404(conn, incident_id)
    if incident["enb_id"] is None:
        return []
    rows = queries.get_alarms(conn, incident["enb_id"], _window(incident))
    return [Alarm.model_validate(r) for r in rows]


@app.get(
    "/incidents/{incident_id}/cm-changes",
    tags=["incidents"],
    responses={404: {"description": "No such incident"}},
)
def incident_cm_changes(incident_id: UUID, conn: Conn) -> list[CmChange]:
    """CM changes on the eNB's cells from a day before the incident to its end."""
    incident = _incident_or_404(conn, incident_id)
    if incident["enb_id"] is None:
        return []
    rows = queries.get_cm_changes(conn, incident["enb_id"], _window(incident))
    return [CmChange.model_validate(r) for r in rows]


@app.get(
    "/incidents/{incident_id}/kpis",
    tags=["incidents"],
    responses={404: {"description": "No such incident"}},
)
def incident_kpis(incident_id: UUID, conn: Conn) -> list[KpiPoint]:
    """The cell's hourly KPIs from a day before the incident to 12 hours after.

    Each hour carries the KPI values and the statistical detector's
    baseline for them: the cell's median for that hour of the week.
    """
    incident = _incident_or_404(conn, incident_id)
    window = _window(incident)
    rows = queries.get_kpi_series(conn, incident["cell_id"], window.view_start, window.view_end)
    return [
        KpiPoint(
            ts=r["ts"],
            values={k: r[k] for k in queries.KPIS},
            baselines={k: r[f"{k}_baseline"] for k in queries.KPIS},
        )
        for r in rows
    ]


# --- anomalies ----------------------------------------------------------------


@app.get("/anomalies", tags=["anomalies"])
def list_anomalies(
    conn: Conn,
    severity: Annotated[list[DetectionSeverity] | None, Query()] = None,
    kpi: Annotated[list[Kpi] | None, Query()] = None,
    method: Annotated[list[Method] | None, Query()] = None,
    cell_id: int | None = None,
    since: Since = None,
    until: Until = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> Page[Detection]:
    """Detections matching every filter, newest KPI hour first.

    ``since`` is inclusive and ``until`` exclusive, on the KPI hour.
    Repeat a list parameter to match any of its values.
    """
    rows = queries.list_anomalies(
        conn,
        severities=list(severity) if severity else None,
        kpis=list(kpi) if kpi else None,
        methods=list(method) if method else None,
        cell_id=cell_id,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    return Page[Detection].model_validate(_page(rows, limit, offset))
