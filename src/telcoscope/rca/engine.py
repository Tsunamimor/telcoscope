"""RCA engine — rules-first, per-incident, ranked hypothesis retriever.

Loads the rule library from YAML (pydantic-validated), evaluates every
rule against one incident, and returns the top-N hypotheses ordered by
confidence. See DEC-006 for the architecture and semantics.

The engine is intentionally single-incident: iteration over incidents
and persistence of hypotheses live in ``incidents.rca_run`` /
``rca.persistence`` so this module stays a pure retriever.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from loguru import logger
from psycopg import Connection

from telcoscope.incidents.grouper import group_anomalies
from telcoscope.rca.schema import Rule, RuleLibrary
from telcoscope.rca.triggers import MatchResult, resolve

DEFAULT_RULES_PATH = Path(__file__).parent / "rules.yaml"
DEFAULT_TOP_N = 5

# The detections the grouper built the incident from: this cell's
# non-info detections between its first and last one.
_DETECTION_QUERY = """
    SELECT cell_id, ts, severity, method, kpi_name, score
    FROM analytics.anomalies
    WHERE cell_id = %(cell_id)s
      AND ts BETWEEN %(ts_start)s AND %(ts_end)s
      AND severity <> 'info'
"""


@dataclass(frozen=True)
class Hypothesis:
    """A single ranked RCA hypothesis for an incident.

    Attributes:
        rule_id: The rule's ``id`` from ``rules.yaml``. Stored as the
            FK-like column ``analytics.rca_hypotheses.rule_id``.
        confidence: Final confidence in [0, 1], computed as
            ``rule.confidence * min(trigger strengths)``. Stored in
            ``analytics.rca_hypotheses.confidence``.
        evidence: JSONB payload for
            ``analytics.rca_hypotheses.evidence``. Contains these keys:

            - ``rule_snapshot``: the rule's human-readable fields at
              generation time (``name``, ``likely_cause``,
              ``suggested_actions``, ``evidence_template``). Captured
              so a stored hypothesis stays interpretable after the
              rule library changes.
            - ``triggers``: a list of per-trigger evidence dicts, each
              tagged with its ``type``, in the order they appear on
              the rule.
            - ``anchor_ts``: the detection time the triggers matched at.
              Trigger evidence such as ``delta_minutes`` is relative to it.
            - ``detected_kpis`` and ``tied_kpis``: every KPI the incident
              detected (sorted), and the KPIs tied for ``dominant_kpi``
              in the grouper's order. Present when they are known.
    """

    rule_id: str
    confidence: float
    evidence: dict[str, Any]


def load_rules(path: Path | str = DEFAULT_RULES_PATH) -> RuleLibrary:
    """Load and validate the RCA rule library from YAML.

    Reads ``path``, runs ``yaml.safe_load`` on the contents, and
    passes the result through ``RuleLibrary.model_validate`` so any
    malformed rule is rejected at startup rather than silently at
    evaluation time.
    """
    text = Path(path).read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    library = RuleLibrary.model_validate(data)
    logger.info("Loaded {} RCA rules from {}", len(library.rules), path)
    return library


def _match_rule(incident: dict[str, Any], rule: Rule, conn: Connection) -> list[MatchResult] | None:
    """Resolve every trigger, or return None if any does not match."""
    matches = []
    for trigger in rule.triggers:
        match = resolve(incident, trigger, conn)
        if match is None:
            # AND semantics: one None means the rule does not fire.
            return None
        matches.append(match)
    return matches


def _incident_kpis(
    incident: dict[str, Any], conn: Connection | None
) -> tuple[list[str], list[str]] | None:
    """(Every KPI the incident detected, the KPIs tied for dominant_kpi).

    Taken from ``incident["detected_kpis"]`` / ``["tied_kpis"]`` when
    given, else read from ``analytics.anomalies`` over the incident's
    span. None when unknown: no connection, or no detection names a KPI.
    """
    if incident.get("detected_kpis") is not None:
        detected = sorted(set(incident["detected_kpis"]))
        return (detected, list(incident.get("tied_kpis") or [])) if detected else None
    if conn is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            _DETECTION_QUERY,
            {
                "cell_id": incident["cell_id"],
                "ts_start": incident["ts_start"],
                "ts_end": incident.get("ts_end") or incident["ts_start"],
            },
        )
        columns = [c.name for c in cur.description or []]
        rows = [dict(zip(columns, r, strict=True)) for r in cur.fetchall()]
    detected = sorted({r["kpi_name"] for r in rows if r["kpi_name"]})
    if not detected:
        return None
    grouped = group_anomalies(rows)
    tied = list(grouped[0].tied_kpis) if len(grouped) == 1 else []
    return detected, tied


def _explains(rule: Rule, detected_kpis: list[str] | None) -> bool:
    """False when the rule names KPIs and the incident detected none of them."""
    if not rule.kpis_affected or detected_kpis is None:
        return True
    return not set(rule.kpis_affected).isdisjoint(detected_kpis)


def evaluate_incident(
    incident: dict[str, Any],
    rules: RuleLibrary | list[Rule],
    conn: Connection,
    *,
    top_n: int = DEFAULT_TOP_N,
) -> list[Hypothesis]:
    """Evaluate every rule against one incident, return top-N hypotheses.

    Each rule is tried at every time in ``incident["detection_times"]``
    (default: just ``ts_start``), standing in for ``ts_start`` in the
    resolvers, and the strongest match is kept (earliest on a tie).
    Detector noise can open an incident before the real fault, so a
    cause may fall after ``ts_start`` but before a later detection.

    A rule fires only when ALL its triggers resolve to a
    ``MatchResult`` at the same time (AND semantics — matches the
    rules.yaml header comment). The hypothesis confidence is
    ``rule.confidence * min(trigger strengths)`` — the weakest-link
    rule caps the final confidence, which is easier to reason about
    than a mean or product aggregation.

    A rule is skipped, before its triggers are resolved, when its
    ``kpis_affected`` is non-empty and shares no KPI with the KPIs the
    incident detected (``incident["detected_kpis"]`` if given, else read
    from ``analytics.anomalies``). Every detected KPI counts, not just
    ``dominant_kpi``. When the detected KPIs are unknown, no rule is
    skipped.

    Hypotheses are sorted by confidence descending; input rule order
    breaks ties. The result is sliced to ``top_n`` entries.
    """
    rule_list = rules.rules if isinstance(rules, RuleLibrary) else rules
    hypotheses: list[Hypothesis] = []
    anchors = sorted({incident["ts_start"], *(incident.get("detection_times") or [])})
    kpis = _incident_kpis(incident, conn) if rule_list else None
    detected_kpis = kpis[0] if kpis else None

    for rule in rule_list:
        if not _explains(rule, detected_kpis):
            continue
        best: tuple[float, datetime, list[MatchResult]] | None = None
        for anchor in anchors:
            matches = _match_rule({**incident, "ts_start": anchor}, rule, conn)
            if matches is None:
                continue
            strength = min(m.strength for m in matches)
            if best is None or strength > best[0]:
                best = (strength, anchor, matches)
        if best is None:
            continue

        min_strength, anchor_ts, matches = best
        confidence = round(rule.confidence * min_strength, 4)

        evidence: dict[str, Any] = {
            "rule_snapshot": {
                "name": rule.name,
                "likely_cause": rule.likely_cause,
                "suggested_actions": list(rule.suggested_actions),
                "evidence_template": rule.evidence_template,
            },
            "triggers": [
                {"type": trigger.type, **m.evidence}
                for trigger, m in zip(rule.triggers, matches, strict=True)
            ],
            "anchor_ts": anchor_ts.isoformat(),
        }
        if kpis:
            evidence["detected_kpis"], evidence["tied_kpis"] = kpis

        hypotheses.append(
            Hypothesis(
                rule_id=rule.id,
                confidence=confidence,
                evidence=evidence,
            )
        )

    # Stable sort by confidence desc; rule-library order breaks ties.
    hypotheses.sort(key=lambda h: -h.confidence)
    return hypotheses[:top_n]
