"""telcoscope Incident Inspector: drill into one incident at a time.

Run locally (with the database populated by the pipeline)::

    make app        # streamlit run apps/streamlit/app.py

The sidebar filters the incident list; picking a row opens the incident.
Its ID is kept in the URL (``?incident=<uuid>``), so a view can be
bookmarked or linked to. The data and figures come from
``telcoscope.inspector``; this file is only layout.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, TypeVar

import pandas as pd
import psycopg
import streamlit as st

from telcoscope.config import settings
from telcoscope.inspector import queries, view

T = TypeVar("T")

st.set_page_config(page_title="telcoscope — Incident Inspector", page_icon="📡", layout="wide")

# Severity shown as icon + label + colour, never colour alone.
_SEVERITY_BADGE: dict[str, tuple[str, Any]] = {
    "critical": (":material/error:", "red"),
    "major": (":material/warning:", "orange"),
    "minor": (":material/info:", "yellow"),
    "info": (":material/radio_button_unchecked:", "gray"),
}
_TIER_BADGE: dict[str, tuple[str, Any]] = {
    "confident": (":material/check_circle:", "green"),
    "likely": (":material/adjust:", "blue"),
    "uncertain": (":material/help:", "gray"),
}


def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Call a ``queries`` function on a short-lived connection."""
    with psycopg.connect(settings.postgres_url_libpq) as conn:
        return fn(conn, *args, **kwargs)


# Cached for a minute: long enough to keep clicking about snappy, short
# enough that a pipeline re-run shows up without restarting the app.
@st.cache_data(ttl=60, show_spinner=False)
def load_filter_options() -> dict[str, Any]:
    return _run(queries.filter_options)


@st.cache_data(ttl=60, show_spinner=False)
def load_incidents(**filters: Any) -> pd.DataFrame:
    return pd.DataFrame(_run(queries.list_incidents, **filters))


@st.cache_data(ttl=60, show_spinner=False)
def load_incident(incident_id: str) -> dict[str, Any] | None:
    return _run(queries.get_incident, incident_id)


@st.cache_data(ttl=60, show_spinner=False)
def load_context(incident: dict[str, Any]) -> dict[str, Any]:
    """Everything around the incident the page shows, in one connection."""
    window = queries.Window(incident["ts_start"], incident["ts_end"])
    cell_id, enb_id = incident["cell_id"], incident["enb_id"]
    with psycopg.connect(settings.postgres_url_libpq) as conn:
        context: dict[str, Any] = {
            "hypotheses": queries.get_hypotheses(conn, incident["incident_id"]),
            "series": queries.get_kpi_series(conn, cell_id, window.view_start, window.view_end),
            "detections": queries.get_detections(conn, cell_id, window.view_start, window.view_end),
            "alarms": [],
            "cm_changes": [],
            "neighbours": [],
        }
        if enb_id is not None:
            context["alarms"] = queries.get_alarms(conn, enb_id, window)
            context["cm_changes"] = queries.get_cm_changes(conn, enb_id, window)
            context["neighbours"] = queries.get_neighbours(conn, enb_id, cell_id, window)
    return context


def severity_badge(severity: str) -> None:
    icon, colour = _SEVERITY_BADGE.get(severity, _SEVERITY_BADGE["info"])
    st.badge(severity.capitalize(), icon=icon, color=colour)


def fmt_ts(ts: datetime | None) -> str:
    return "—" if ts is None else ts.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


# --- Sidebar: filters -------------------------------------------------------


def sidebar_filters() -> dict[str, Any]:
    options = load_filter_options()
    with st.sidebar:
        st.header("Filter incidents")
        severities = st.multiselect(
            "Severity", ["critical", "major", "minor"], format_func=str.capitalize
        )
        kpis = st.multiselect(
            "Dominant KPI", list(queries.KPIS), format_func=lambda k: view.KPI_LABELS[k]
        )
        rules = st.multiselect("Top RCA rule", [*options["rules"], queries.NO_RULE])
        cell = st.text_input("Cell ID", placeholder="any")
        dates: tuple[date, ...] = ()
        if options["first_start"] is not None:
            first = options["first_start"].astimezone(UTC).date()
            last = options["last_end"].astimezone(UTC).date()
            dates = tuple(
                st.date_input("Dates (UTC)", value=(first, last), min_value=first, max_value=last)
            )
    filters: dict[str, Any] = {"severities": severities, "kpis": kpis, "rules": rules}
    if cell.strip():
        if cell.strip().isdigit():
            filters["cell_id"] = int(cell.strip())
        else:
            st.sidebar.warning("Cell ID must be a number; ignoring it.")
    if len(dates) == 2:
        filters["since"] = datetime.combine(dates[0], time.min, UTC)
        filters["until"] = datetime.combine(dates[1], time.min, UTC) + timedelta(days=1)
    return filters


# --- Incident list ----------------------------------------------------------

_LIST_COLUMNS = [
    "ts_start", "severity", "cell_id", "enb_id", "dominant_kpi",
    "detection_count", "methods", "top_rule", "top_confidence",
]  # fmt: skip


def incident_list(filters: dict[str, Any], selected: str | None) -> str | None:
    """The filtered incidents as a table; returns the ID of the row picked."""
    incidents = load_incidents(**filters)
    st.subheader(f"Incidents ({len(incidents)})")
    if incidents.empty:
        st.info("No incidents match these filters.")
        return None
    table = incidents.assign(
        severity=incidents["severity"].str.capitalize(),
        dominant_kpi=incidents["dominant_kpi"]
        .map(view.KPI_LABELS)
        .fillna(incidents["dominant_kpi"]),
        methods=incidents["methods"].map(
            lambda ms: ", ".join(view.METHOD_LABELS.get(m, m) for m in ms)
        ),
        top_rule=incidents["top_rule"].fillna("—"),
    )
    default_rows = [int(i) for i in incidents.index[incidents["incident_id"] == selected]]
    event = st.dataframe(
        table,
        column_order=_LIST_COLUMNS,
        column_config={
            "ts_start": st.column_config.DatetimeColumn("Start (UTC)", format="YYYY-MM-DD HH:mm"),
            "severity": "Severity",
            "cell_id": st.column_config.NumberColumn("Cell", format="%d"),
            "enb_id": st.column_config.NumberColumn("eNB", format="%d"),
            "dominant_kpi": "Dominant KPI",
            "detection_count": st.column_config.NumberColumn("Detections"),
            "methods": "Methods",
            "top_rule": "Top rule",
            "top_confidence": st.column_config.ProgressColumn(
                "Confidence", min_value=0.0, max_value=1.0, format="percent"
            ),
        },
        hide_index=True,
        height=280,
        on_select="rerun",
        selection_mode="single-row",
        selection_default={"selection": {"rows": default_rows, "columns": []}},
        key="incident_table",
    )
    rows = event.selection.rows
    return str(incidents.iloc[rows[0]]["incident_id"]) if rows else None


# --- One incident -----------------------------------------------------------


def incident_header(incident: dict[str, Any]) -> None:
    cell = incident.get("cell_name") or f"cell {incident['cell_id']}"
    kpi = view.KPI_LABELS.get(incident["dominant_kpi"], incident["dominant_kpi"])
    st.subheader(f"{cell} · {kpi}")
    severity_badge(incident["severity"])
    hours = view.duration_hours(incident)
    st.caption(
        f"{fmt_ts(incident['ts_start'])} → {fmt_ts(incident['ts_end'])} "
        f"({hours} hour{'s' if hours != 1 else ''}) · incident `{incident['incident_id']}`"
    )
    cols = st.columns(5)
    cols[0].metric("Detections", incident["detection_count"])
    methods = " + ".join(view.METHOD_LABELS.get(m, m) for m in incident["methods"])
    cols[1].metric("Methods", methods or "—")
    cols[2].metric("eNB", incident.get("enb_name") or incident.get("enb_id") or "—")
    cols[3].metric("Region", incident.get("region") or "—")
    cols[4].metric("Vendor", incident.get("vendor_name") or "—")


def narrative_panel(incident: dict[str, Any]) -> None:
    st.markdown("#### Narrative")
    text = incident.get("narrative")
    if text:
        st.markdown(f"> {text}")
    else:
        st.info("Not narrated yet. Run `make narrate` to write it.")


def hypotheses_panel(hypotheses: list[dict[str, Any]]) -> None:
    st.markdown("#### RCA hypotheses")
    if not hypotheses:
        st.info("No RCA rule matched this incident.")
        return
    for card in view.hypothesis_cards(hypotheses):
        with st.container(border=True):
            icon, colour = _TIER_BADGE[card["tier"]]
            st.badge(f"{card['lead']} · {card['confidence']:.0%}", icon=icon, color=colour)
            st.markdown(f"**#{card['rank']} {card['name']}** (`{card['rule_id']}`)")
            if card["cause"]:
                st.markdown(card["cause"])
            if card["evidence"]:
                st.markdown("**Evidence**\n" + "\n".join(f"- {e}" for e in card["evidence"]))
            if card["actions"]:
                actions = "\n".join(f"- {a}" for a in card["actions"])
                st.markdown("**Suggested actions**\n" + actions)


def timeline_panel(incident: dict[str, Any], context: dict[str, Any]) -> None:
    st.markdown("#### KPI timeline")
    if not context["series"]:
        st.info("No KPI data for this cell around the incident.")
        return
    kpis = view.kpi_order(incident, context["hypotheses"])
    kpi = st.segmented_control(
        "KPI",
        kpis,
        default=kpis[0],
        format_func=lambda k: view.KPI_LABELS[k].split(" (")[0],
        key=f"kpi_{incident['incident_id']}",
        label_visibility="collapsed",
    )
    window = queries.Window(incident["ts_start"], incident["ts_end"])
    fig = view.kpi_figure(
        kpi or kpis[0],
        context["series"],
        context["detections"],
        context["alarms"],
        context["cm_changes"],
        window,
    )
    st.plotly_chart(fig, width="stretch")
    st.caption(
        "Shaded: the incident's hours. Dashed: the cell's median for that hour of the week "
        "(the statistical detector's baseline). Faded markers are info-level detections. "
        "Lower strip: alarms on the eNB (a line while active) and CM changes on its cells."
    )


def _table(rows: list[dict[str, Any]], **column_config: Any) -> None:
    st.dataframe(pd.DataFrame(rows), hide_index=True, column_config=column_config)


def detail_tables(incident: dict[str, Any], context: dict[str, Any]) -> None:
    start, end = incident["ts_start"], incident["ts_end"]
    detections = [d for d in context["detections"] if start <= d["ts"] <= end]
    alarms, changes, neighbours = context["alarms"], context["cm_changes"], context["neighbours"]
    tabs = st.tabs(
        [
            f"Detections ({len(detections)})",
            f"Alarms ({len(alarms)})",
            f"CM changes ({len(changes)})",
            f"Other cells on the eNB ({len(neighbours)})",
        ]
    )
    when = st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")
    with tabs[0]:
        if detections:
            _table(
                [
                    {
                        "ts": d["ts"],
                        "kpi": view.KPI_LABELS.get(d["kpi_name"], d["kpi_name"]),
                        "method": view.METHOD_LABELS.get(d["method"], d["method"]),
                        "severity": d["severity"],
                        "score": d["score"],
                    }
                    for d in detections
                ],
                ts=when,
                kpi="KPI",
                method="Method",
                severity="Severity",
                score=st.column_config.NumberColumn("Score", format="%.2f"),
            )
        else:
            st.caption("No detections in the incident's hours.")
    with tabs[1]:
        st.caption("Alarms on the eNB active within an hour of the incident.")
        if alarms:
            _table(
                alarms,
                alarm_uid=st.column_config.NumberColumn("Alarm", format="%d"),
                raised_at=when,
                cleared_at=when,
                cell_id=st.column_config.NumberColumn("Cell (blank: eNB-level)", format="%d"),
            )
    with tabs[2]:
        st.caption("CM changes on the eNB's cells from a day before the incident to its end.")
        if changes:
            _table(
                changes,
                change_uid=st.column_config.NumberColumn("Change", format="%d"),
                changed_at=when,
                cell_id=st.column_config.NumberColumn("Cell", format="%d"),
            )
    with tabs[3]:
        st.caption("Detections (info excluded) on the eNB's other cells during the incident.")
        if neighbours:
            _table(
                [{**n, "kpis": ", ".join(n["kpis"])} for n in neighbours],
                cell_id=st.column_config.NumberColumn("Cell", format="%d"),
                cell_name="Name",
                detections="Detections",
                kpis="KPIs",
            )


def incident_view(incident_id: str) -> None:
    incident = load_incident(incident_id)
    if incident is None:
        st.warning(f"No incident with ID `{incident_id}`.")
        return
    context = load_context(incident)
    incident_header(incident)
    left, right = st.columns([3, 2], gap="large")
    with left:
        timeline_panel(incident, context)
        detail_tables(incident, context)
    with right:
        narrative_panel(incident)
        hypotheses_panel(context["hypotheses"])


# --- Page -------------------------------------------------------------------


def main() -> None:
    st.title("📡 telcoscope — Incident Inspector")
    try:
        filters = sidebar_filters()
    except psycopg.OperationalError as e:
        st.error(f"Can't reach the database ({e}). Is the stack up (`make up`)?")
        return
    selected = st.query_params.get("incident")
    picked = incident_list(filters, selected)
    if picked and picked != selected:
        st.query_params["incident"] = picked
        selected = picked
    st.divider()
    if selected:
        incident_view(selected)
    else:
        st.caption("Pick an incident in the table to inspect it.")


main()
