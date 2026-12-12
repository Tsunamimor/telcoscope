"""Turn an incident's data into what the inspector page shows.

Pure functions over the dicts ``inspector.queries`` returns: the KPI
order, the hypothesis cards and the timeline figure. No database and no
Streamlit, so they test as plain Python.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from telcoscope.inspector.queries import KPIS, Window
from telcoscope.narrate.llm import CAUSE_LEAD, confidence_tier, evidence_phrases

KPI_LABELS: dict[str, str] = {
    "rrc_conn_setup_sr": "RRC setup success rate (%)",
    "erab_setup_sr": "E-RAB setup success rate (%)",
    "erab_drop_rate": "E-RAB drop rate (%)",
    "intra_lte_ho_sr": "Intra-LTE handover success rate (%)",
    "dl_user_throughput_kbps": "DL user throughput (kbps)",
    "cell_availability_pct": "Cell availability (%)",
}

METHOD_LABELS: dict[str, str] = {
    "statistical": "Statistical",
    "isolation_forest": "Isolation Forest",
}

SEVERITY_ORDER: tuple[str, ...] = ("critical", "major", "minor", "info")

# Colours from the dataviz reference palette. The KPI is categorical
# slot 1; the two detection methods are slots 2 and 3 (the first three
# slots stay distinct under every colour-vision deficiency) and also
# differ in marker shape, so colour never carries the method alone.
# Baseline, incident window and events are neutral inks.
_KPI_COLOUR = "#257de0"
# The two methods often flag the same hour, so statistical is a large
# ring drawn first and Isolation Forest a small solid diamond inside it:
# both stay visible. (colour, symbol, size)
_METHOD_STYLE: dict[str, tuple[str, str, int]] = {
    "statistical": ("#f47230", "circle-open", 17),
    "isolation_forest": ("#00b894", "diamond", 10),
}
_INFO_OPACITY = 0.4
_NEUTRAL = "#8a8a8a"
_WINDOW_FILL = "rgba(138, 138, 138, 0.16)"
_HOUR = timedelta(hours=1)


def kpi_order(incident: dict[str, Any], hypotheses: Sequence[dict[str, Any]]) -> list[str]:
    """Every KPI, the ones this incident is about first.

    The dominant KPI, then the KPIs tied with it, then the others
    detected (both from the top hypothesis's evidence, where the RCA
    engine records them), then the rest in the mart's order.
    """
    evidence = hypotheses[0].get("evidence") if hypotheses else None
    evidence = evidence if isinstance(evidence, dict) else {}
    first = [
        incident.get("dominant_kpi"),
        *(evidence.get("tied_kpis") or []),
        *(evidence.get("detected_kpis") or []),
    ]
    ordered: list[str] = []
    for kpi in [*first, *KPIS]:
        if kpi in KPIS and kpi not in ordered:
            ordered.append(kpi)
    return ordered


def hypothesis_cards(hypotheses: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One card per hypothesis, worded as the narrator words it.

    ``lead`` is the narrator's lead for the confidence tier ("Most likely
    cause", "Likely cause", "Possible cause"), so the page and the
    narrative agree on how firm each cause is.
    """
    cards = []
    for h in hypotheses:
        evidence = h.get("evidence")
        snapshot = evidence.get("rule_snapshot") if isinstance(evidence, dict) else None
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        confidence = float(h.get("confidence") or 0.0)
        tier = confidence_tier(confidence)
        cards.append(
            {
                "rank": h.get("hypothesis_rank"),
                "rule_id": h.get("rule_id"),
                "name": snapshot.get("name") or h.get("rule_id"),
                "cause": snapshot.get("likely_cause") or "",
                "confidence": confidence,
                "tier": tier,
                "lead": CAUSE_LEAD[tier],
                "evidence": evidence_phrases(evidence),
                "actions": list(snapshot.get("suggested_actions") or []),
            }
        )
    return cards


def duration_hours(incident: dict[str, Any]) -> int:
    """Hours the incident covers; ``ts_end`` is the start of its last hour."""
    return int((incident["ts_end"] - incident["ts_start"]) / _HOUR) + 1


def kpi_figure(
    kpi: str,
    series: Sequence[dict[str, Any]],
    detections: Sequence[dict[str, Any]],
    alarms: Sequence[dict[str, Any]],
    cm_changes: Sequence[dict[str, Any]],
    window: Window,
) -> go.Figure:
    """The KPI around the incident, with detections, alarms and CM changes.

    Top: the KPI and its seasonal baseline, the incident's hours shaded,
    each detection of this KPI marked by method (``info`` faded). Below,
    on the same time axis: alarms on the eNB (a line while active) and
    CM changes on its cells.
    """
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        row_heights=[0.8, 0.2],
        vertical_spacing=0.05,
    )
    times = [r["ts"] for r in series]
    values = [_num(r.get(kpi)) for r in series]
    label = KPI_LABELS.get(kpi, kpi)

    fig.add_trace(
        go.Scatter(
            x=times,
            y=[_num(r.get(f"{kpi}_baseline")) for r in series],
            name="Baseline (median for this hour of the week)",
            mode="lines",
            line={"color": _NEUTRAL, "width": 1.5, "dash": "dash"},
            hovertemplate="Baseline %{y:.2f}<extra></extra>",
        ),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=times,
            y=values,
            name=label,
            mode="lines",
            line={"color": _KPI_COLOUR, "width": 2},
            hovertemplate="%{x|%Y-%m-%d %H:%M}<br>" + label + " %{y:.2f}<extra></extra>",
        ),
        row=1,
        col=1,
    )

    by_ts = dict(zip(times, values, strict=True))
    for method, (colour, symbol, size) in _METHOD_STYLE.items():
        hits = [d for d in detections if d["kpi_name"] == kpi and d["method"] == method]
        if not hits:
            continue
        fig.add_trace(
            go.Scatter(
                x=[d["ts"] for d in hits],
                y=[by_ts.get(d["ts"], _observed(d)) for d in hits],
                name=f"{METHOD_LABELS.get(method, method)} detection",
                mode="markers",
                marker={
                    "color": colour,
                    "size": size,
                    "symbol": symbol,
                    "line": {"color": colour, "width": 2.5},
                    "opacity": [_INFO_OPACITY if d["severity"] == "info" else 1.0 for d in hits],
                },
                customdata=[[d["severity"], d["score"]] for d in hits],
                hovertemplate=(
                    METHOD_LABELS.get(method, method)
                    + " · %{customdata[0]}<br>score %{customdata[1]:.2f}"
                    + "<br>%{x|%Y-%m-%d %H:%M}<extra></extra>"
                ),
            ),
            row=1,
            col=1,
        )

    _add_events(fig, alarms, cm_changes, window)

    fig.add_vrect(
        x0=window.ts_start,
        x1=window.ts_end + _HOUR,
        fillcolor=_WINDOW_FILL,
        line_width=0,
        layer="below",
        row="all",
        col=1,
    )
    fig.add_annotation(
        x=window.ts_start,
        y=1,
        xref="x",
        yref="paper",
        text="Incident",
        showarrow=False,
        xanchor="left",
        yanchor="bottom",
        font={"size": 12},
    )
    fig.update_yaxes(title_text=label, row=1, col=1)
    fig.update_yaxes(
        categoryorder="array",
        categoryarray=["CM changes", "Alarms"],
        range=[-0.6, 1.6],
        fixedrange=True,
        row=2,
        col=1,
    )
    fig.update_xaxes(range=[window.view_start, window.view_end])
    fig.update_layout(
        height=480,
        margin={"l": 10, "r": 10, "t": 90, "b": 10},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.1, "x": 0},
        hovermode="closest",
    )
    return fig


def _add_events(
    fig: go.Figure,
    alarms: Sequence[dict[str, Any]],
    cm_changes: Sequence[dict[str, Any]],
    window: Window,
) -> None:
    """Alarms and CM changes in the lower strip, neutral ink, told apart by row."""
    if alarms:
        # A line from raised to cleared (or the view's end while active),
        # broken between alarms with None.
        xs: list[datetime | None] = []
        ys: list[str | None] = []
        for a in alarms:
            xs += [max(a["raised_at"], window.view_start), a["cleared_at"] or window.view_end, None]
            ys += ["Alarms", "Alarms", None]
        fig.add_trace(
            go.Scatter(
                x=xs,
                y=ys,
                mode="lines",
                line={"color": _NEUTRAL, "width": 2},
                hoverinfo="skip",
                showlegend=False,
            ),
            row=2,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=[a["raised_at"] for a in alarms],
                y=["Alarms"] * len(alarms),
                mode="markers",
                marker={"color": _NEUTRAL, "size": 10, "symbol": "triangle-up"},
                customdata=[
                    [a["alarm_type"], a["severity"], _where(a.get("cell_id")), _cleared(a)]
                    for a in alarms
                ],
                hovertemplate=(
                    "%{customdata[1]} %{customdata[0]}<br>%{customdata[2]}"
                    "<br>raised %{x|%Y-%m-%d %H:%M}, %{customdata[3]}<extra></extra>"
                ),
                showlegend=False,
            ),
            row=2,
            col=1,
        )
    if cm_changes:
        fig.add_trace(
            go.Scatter(
                x=[c["changed_at"] for c in cm_changes],
                y=["CM changes"] * len(cm_changes),
                mode="markers",
                marker={"color": _NEUTRAL, "size": 10, "symbol": "square"},
                customdata=[
                    [c["parameter"], c["old_value"], c["new_value"], c["cell_id"], c["changed_by"]]
                    for c in cm_changes
                ],
                hovertemplate=(
                    "%{customdata[0]}: %{customdata[1]} → %{customdata[2]}"
                    "<br>cell %{customdata[3]}, by %{customdata[4]}"
                    "<br>%{x|%Y-%m-%d %H:%M}<extra></extra>"
                ),
                showlegend=False,
            ),
            row=2,
            col=1,
        )
    # Keep both rows on the axis even when one is empty.
    fig.add_trace(
        go.Scatter(
            x=[window.view_start, window.view_start],
            y=["Alarms", "CM changes"],
            mode="markers",
            marker={"opacity": 0},
            hoverinfo="skip",
            showlegend=False,
        ),
        row=2,
        col=1,
    )


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def _observed(detection: dict[str, Any]) -> float | None:
    """The KPI value a detection recorded, for a point missing from the series."""
    context = detection.get("context")
    if isinstance(context, dict):
        return _num(context.get("observed_value", context.get(detection["kpi_name"])))
    return None


def _where(cell_id: Any) -> str:
    return "eNB-level" if cell_id is None else f"cell {cell_id}"


def _cleared(alarm: dict[str, Any]) -> str:
    cleared = alarm.get("cleared_at")
    return "still active" if cleared is None else "cleared " + cleared.strftime("%Y-%m-%d %H:%M")
