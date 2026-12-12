"""Response models for the telcoscope HTTP API.

They document the API's shapes in the OpenAPI schema (``/docs``) and
validate what ``telcoscope.inspector.queries`` returns on the way out.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, Field

Severity = Literal["critical", "major", "minor"]
DetectionSeverity = Literal["critical", "major", "minor", "info"]
Method = Literal["statistical", "isolation_forest"]
Kpi = Literal[
    "rrc_conn_setup_sr",
    "erab_setup_sr",
    "erab_drop_rate",
    "intra_lte_ho_sr",
    "dl_user_throughput_kbps",
    "cell_availability_pct",
]
Tier = Literal["confident", "likely", "uncertain"]

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    """One page of a list, newest first."""

    items: list[T]
    limit: int
    offset: int
    next_offset: int | None = Field(
        description="Offset of the next page, or null when this page was not full. "
        "A full last page is followed by one empty page."
    )


class IncidentSummary(BaseModel):
    """An incident as the list shows it, with its top hypothesis."""

    incident_id: UUID
    ts_start: datetime = Field(description="Start of the first anomalous hour.")
    ts_end: datetime = Field(description="Start of the last anomalous hour.")
    cell_id: int
    enb_id: int | None
    severity: Severity
    dominant_kpi: str
    detection_count: int
    methods: list[str]
    top_rule: str | None = Field(description="Rule of the top-ranked hypothesis, if any.")
    top_confidence: float | None
    narrated: bool


class Hypothesis(BaseModel):
    """One RCA hypothesis, with the narrator's wording of its confidence."""

    rank: int
    rule_id: str
    name: str
    likely_cause: str
    confidence: float
    confidence_tier: Tier = Field(
        description="confident from 0.60, likely from 0.30, uncertain below."
    )
    lead: str = Field(description="How the narrator introduces it, e.g. 'Most likely cause'.")
    evidence_summary: list[str] = Field(description="One phrase per trigger that fired.")
    suggested_actions: list[str]
    evidence: dict[str, Any] | list[Any] = Field(description="The engine's evidence, as stored.")


class IncidentDetail(BaseModel):
    """One incident with its cell, eNB, narrative and hypotheses."""

    incident_id: UUID
    cell_id: int
    cell_name: str | None
    sector: int | None
    archetype: str | None
    enb_id: int | None
    enb_name: str | None
    region: str | None
    site_id: str | None
    vendor_name: str | None
    ts_start: datetime
    ts_end: datetime
    status: str
    severity: Severity
    detection_count: int
    methods: list[str]
    dominant_kpi: str
    narrative: str | None
    notified_at: datetime | None
    created_at: datetime
    updated_at: datetime
    hypotheses: list[Hypothesis]


class Detection(BaseModel):
    """One detector hit on one KPI in one hour."""

    anomaly_uid: int
    ts: datetime = Field(description="The KPI hour.")
    cell_id: int
    kpi_name: str
    method: Method
    score: float
    severity: DetectionSeverity
    context: dict[str, Any] | None = Field(
        description="Method-specific detail: baseline and observed value for statistical, "
        "the hour's KPI vector for Isolation Forest."
    )
    detected_at: datetime = Field(description="When the detector ran.")


class Alarm(BaseModel):
    """An FM alarm on the incident's eNB."""

    alarm_uid: int
    raised_at: datetime
    cleared_at: datetime | None
    cell_id: int | None = Field(description="Null for an eNB-level alarm.")
    alarm_type: str
    severity: str
    source_system: str | None


class CmChange(BaseModel):
    """A configuration change on one of the eNB's cells."""

    change_uid: int
    changed_at: datetime
    cell_id: int
    parameter: str
    old_value: str | None
    new_value: str
    changed_by: str | None


class KpiPoint(BaseModel):
    """One hour of the cell's KPIs and their seasonal baselines."""

    ts: datetime
    values: dict[str, float | None]
    baselines: dict[str, float | None] = Field(
        description="The cell's median for this hour of the week: the statistical "
        "detector's baseline."
    )
