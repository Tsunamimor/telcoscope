"""Incident grouping: collapse raw detections into time-bounded incidents.

Pure functions, no I/O. See docs/decisions/DEC-004-incidents.md for the
grouping model (cell_id + 2h silence threshold, max-severity rollup).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

GAP_THRESHOLD = timedelta(hours=2)

_SEVERITY_RANK = {"info": 0, "minor": 1, "major": 2, "critical": 3}
_RANK_TO_SEVERITY = {v: k for k, v in _SEVERITY_RANK.items()}

# Detectors that score a whole row of KPIs and only guess which one
# contributed most (isolation.py: dominant_kpis).
_MULTIVARIATE_METHODS = frozenset({"isolation_forest"})


@dataclass(frozen=True)
class Incident:
    """A grouped incident — time-bounded cluster of related detections on one cell."""

    cell_id: int  # was: str
    ts_start: datetime
    ts_end: datetime
    severity: str
    detection_count: int
    methods: tuple[str, ...]
    dominant_kpi: str | None
    # Every KPI whose detection counts tie with dominant_kpi's, in
    # _rank_kpis order (dominant_kpi first). One entry when there is no
    # tie, empty when no detection names a KPI. Not persisted.
    tied_kpis: tuple[str, ...] = ()


def group_anomalies(anomalies: list[dict]) -> list[Incident]:
    """Collapse a list of anomaly dicts into incidents.

    Each anomaly dict must have: cell_id, ts, severity, method, kpi_name;
    score is optional (it breaks dominant_kpi ties).
    Incidents are formed by walking anomalies sorted by (cell_id, ts) and
    starting a new group whenever the cell changes or the gap exceeds
    GAP_THRESHOLD.
    """
    if not anomalies:
        return []

    sorted_anoms = sorted(
        anomalies,
        # KPI too, so a group never depends on input order
        key=lambda a: (a["cell_id"], a["ts"], a.get("kpi_name") or ""),
    )

    incidents: list[Incident] = []
    current: list[dict] = [sorted_anoms[0]]

    for anom in sorted_anoms[1:]:
        last = current[-1]
        same_cell = anom["cell_id"] == last["cell_id"]
        within_gap = (anom["ts"] - last["ts"]) <= GAP_THRESHOLD

        if same_cell and within_gap:
            current.append(anom)
        else:
            incidents.append(_group_to_incident(current))
            current = [anom]

    incidents.append(_group_to_incident(current))
    return incidents


_Strength = tuple[int, int, int, float]


def _kpi_strength(group: list[dict]) -> dict[str, _Strength]:
    """Per KPI: (single-KPI detections, all detections, top severity, top |score|)."""
    single: Counter[str] = Counter()
    total: Counter[str] = Counter()
    severity: dict[str, int] = {}
    score: dict[str, float] = {}
    for a in group:
        kpi = a.get("kpi_name")
        if not kpi:
            continue
        total[kpi] += 1
        single[kpi] += a.get("method") not in _MULTIVARIATE_METHODS
        severity[kpi] = max(severity.get(kpi, 0), _SEVERITY_RANK.get(a["severity"], 0))
        score[kpi] = max(score.get(kpi, 0.0), abs(float(a.get("score") or 0.0)))
    return {k: (single[k], total[k], severity[k], score[k]) for k in total}


def _rank_kpis(strength: dict[str, _Strength]) -> list[str]:
    """The KPIs, strongest evidence first.

    Order: most single-KPI detections, then most detections, then highest
    severity, then largest absolute score, then name (so the order never
    depends on input order). A multivariate detector's KPI is only its
    guess at the biggest contributor, so it decides only when nothing
    else does. An anomaly without a ``score`` counts as 0.
    """
    return sorted(strength, key=lambda k: (*(-x for x in strength[k]), k))


def _tied_kpis(strength: dict[str, _Strength], ranked: list[str]) -> tuple[str, ...]:
    """The KPIs with as many single-KPI detections as the dominant one.

    A multivariate detector's vote can pick the dominant KPI but does not
    break the tie, so KPIs the single-KPI detectors flagged equally are
    all named (BKL-023). Only when no single-KPI detector names a KPI do
    the multivariate detections' counts decide.
    """
    if not ranked:
        return ()
    width = 1 if strength[ranked[0]][0] else 2
    top = strength[ranked[0]][:width]
    return tuple(k for k in ranked if strength[k][:width] == top)


def _group_to_incident(group: list[dict]) -> Incident:
    max_rank = max(_SEVERITY_RANK.get(a["severity"], 0) for a in group)
    methods = tuple(sorted({a["method"] for a in group}))
    strength = _kpi_strength(group)
    ranked = _rank_kpis(strength)
    dominant_kpi = ranked[0] if ranked else None
    tied_kpis = _tied_kpis(strength, ranked)

    return Incident(
        cell_id=group[0]["cell_id"],
        ts_start=min(a["ts"] for a in group),
        ts_end=max(a["ts"] for a in group),
        severity=_RANK_TO_SEVERITY[max_rank],
        detection_count=len(group),
        methods=methods,
        dominant_kpi=dominant_kpi,
        tied_kpis=tied_kpis,
    )
