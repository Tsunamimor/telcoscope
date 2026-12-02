"""Causal fault scenarios for the synthetic data generator.

Each scenario pairs a cause (an FM alarm or a CM change) with a KPI impact
shortly afterwards. The impact is labelled in ``synth_truth``, and
``dbt/seeds/rca_expected_rules.csv`` maps each scenario type to the RCA rule
that should explain it (see ``mart_rca_evaluation``).

Also plans decoys: alarms and CM changes with no fault behind them, so that
RCA precision is measurable and not just recall.

Scenarios and decoys use random streams of their own, so adding them leaves
the baseline PM noise and the ``default_anomaly_plan`` unchanged for a seed.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from telcoscope.synth.anomalies import AnomalyPlan, InjectedAnomaly, PatternType

# Scenario counts per 3000 cell-days (100 cells x 30 days); scaled to the run.
_REFERENCE_CELL_DAYS = 3000
_TRANSPORT_FAULTS = 40
_HARDWARE_FAULTS = 60
_CONFIG_REGRESSIONS = 60
_SITE_OUTAGES = 10

# Keep-out either side of a scenario, so two faults never share an incident
# (the grouper joins detections up to 2h apart).
_PADDING_HOURS = 4
_MAX_PLACEMENT_ATTEMPTS = 500

# Background volumes, HLD section 7: ~100 alarms and ~10 CM changes a day per
# 100 cells, including the scenarios and the generator's own background.
_ALARMS_PER_CELL_DAY = 1.0
_CM_CHANGES_PER_CELL_DAY = 0.1

_S1_ALARMS = ["S1_LINK_DOWN", "S1_TRANSPORT_FAILURE"]
# Transport alarms that aren't S1, so only rca_004 matches them
_TRANSPORT_ALARMS = ["SCTP_ASSOCIATION_FAILURE", "ETH_LINK_DOWN"]
_HARDWARE_ALARMS = ["BOARD_FAULT", "RRU_FAILURE", "RU_TEMPERATURE"]
_BENIGN_ALARMS = ["TEMPERATURE_HIGH", "VSWR_MINOR", "LICENSE_WARNING"]

# CM parameter -> (KPI it degrades, counters that carry the drop).
_CM_IMPACTS: dict[str, tuple[str, list[str]]] = {
    "cellIndividualOffset": ("intra_lte_ho_sr", ["HO_EXEC_SUCC_INTRA_LTE"]),
    "qOffsetCell": ("intra_lte_ho_sr", ["HO_EXEC_SUCC_INTRA_LTE"]),
    "tac": ("rrc_conn_setup_sr", ["RRC_CONN_SETUP_SUCC"]),
    "pMax": ("dl_user_throughput", ["PDCP_VOL_DL_DRB"]),
}
_CM_PARAMETERS = list(_CM_IMPACTS)


@dataclass(frozen=True)
class CounterMove:
    """New counter value = value * factor + offset, for a scenario's hours."""

    cell_id: int
    counter: str
    ts_start: datetime
    ts_end: datetime
    factor: float = 1.0
    offset: float = 0.0


@dataclass
class ScenarioPlan:
    """Everything the scenarios add: labels, counter moves, alarms, CM changes.

    ``alarms`` and ``cm_changes`` hold rows without a uid; the generator
    numbers them after its own.
    """

    anomalies: list[InjectedAnomaly] = field(default_factory=list)
    moves: list[CounterMove] = field(default_factory=list)
    alarms: list[dict[str, Any]] = field(default_factory=list)
    cm_changes: list[dict[str, Any]] = field(default_factory=list)


def _alarm(
    raised_at: datetime,
    cleared_at: datetime,
    enb_id: int,
    cell_id: int | None,
    alarm_type: str,
    severity: str,
) -> dict[str, Any]:
    return {
        "raised_at": raised_at,
        "cleared_at": cleared_at,
        "enb_id": enb_id,
        "cell_id": cell_id,
        "alarm_type": alarm_type,
        "severity": severity,
        "source_system": "synth",
        "details": None,
    }


def _cm_change(
    cell_id: int, parameter: str, changed_at: datetime, changed_by: str, rng: random.Random
) -> dict[str, Any]:
    return {
        "cell_id": cell_id,
        "parameter": parameter,
        "old_value": str(rng.randint(-10, 0)),
        "new_value": str(rng.randint(1, 10)),
        "changed_at": changed_at,
        "changed_by": changed_by,
    }


def scenario_count(reference: int, num_cells: int, days: int) -> int:
    """Scale a reference count to the size of the run (at least one)."""
    return max(1, round(reference * num_cells * days / _REFERENCE_CELL_DAYS))


def plan_scenarios(
    *,
    cells: Iterable[dict[str, Any]],
    days: int,
    start: datetime,
    existing: AnomalyPlan,
    seed: int = 42,
) -> ScenarioPlan:
    """Place the causal scenarios, clear of each other and of ``existing``.

    Every cause falls before the impact's first hour: 2-12 minutes for
    transport and site outages, 0-2 for hardware and 2-55 for configuration.
    A scenario that finds no free slot is skipped with a warning.
    """
    rng = random.Random(f"scenarios-{seed}")
    plan = ScenarioPlan()

    enb_of: dict[int, int] = {c["cell_id"]: c["enb_id"] for c in cells}
    cells_of: dict[int, list[int]] = {}
    for cell_id, enb_id in enb_of.items():
        cells_of.setdefault(enb_id, []).append(cell_id)
    cell_ids = list(enb_of)
    enb_ids = list(cells_of)
    total_hours = days * 24

    pad = timedelta(hours=_PADDING_HOURS)
    busy = [(a.cell_id, a.ts_start, a.ts_end) for a in existing.anomalies]

    def place(pick: Callable[[], list[int]], duration: int) -> tuple[list[int], datetime] | None:
        for _ in range(_MAX_PLACEMENT_ATTEMPTS):
            targets = pick()
            ts = start + timedelta(hours=rng.randint(6, total_hours - duration - 6))
            end = ts + timedelta(hours=duration)
            if any(c in targets and ts < b + pad and end > a - pad for c, a, b in busy):
                continue
            busy.extend((c, ts, end) for c in targets)
            return targets, ts
        logger.warning("No free slot for a scenario; skipped")
        return None

    def label(
        pattern: PatternType, cell_id: int, ts: datetime, end: datetime, kpi: str, magnitude: float
    ) -> None:
        plan.anomalies.append(
            InjectedAnomaly(
                pattern_type=pattern,
                cell_id=cell_id,
                ts_start=ts,
                ts_end=end,
                kpi_affected=kpi,
                magnitude=magnitude,
                description=f"{pattern.replace('_', ' ').capitalize()} on cell {cell_id}",
            )
        )

    num_cells = len(cell_ids)

    for _ in range(scenario_count(_TRANSPORT_FAULTS, num_cells, days)):
        duration = rng.randint(1, 3)
        placed = place(lambda: cells_of[rng.choice(enb_ids)], duration)
        if placed is None:
            continue
        targets, ts = placed
        end = ts + timedelta(hours=duration)
        magnitude = rng.uniform(0.30, 0.80)
        plan.alarms.append(
            _alarm(
                ts - timedelta(minutes=rng.randint(2, 12)),
                end + timedelta(minutes=rng.randint(0, 20)),
                enb_of[targets[0]],
                None,  # raised by the eNB, not by one of its cells
                rng.choice(_S1_ALARMS),
                rng.choice(["major", "critical"]),
            )
        )
        for cell_id in targets:
            label("transport_fault", cell_id, ts, end, "rrc_conn_setup_sr", magnitude)
            plan.moves.extend(
                CounterMove(cell_id, counter, ts, end, factor=1.0 - magnitude)
                for counter in (
                    "RRC_CONN_SETUP_SUCC",
                    "ERAB_ESTAB_SUCC_INIT",
                    "ERAB_ESTAB_SUCC_ADDED",
                )
            )

    for _ in range(scenario_count(_HARDWARE_FAULTS, num_cells, days)):
        duration = rng.randint(1, 4)
        placed = place(lambda: [rng.choice(cell_ids)], duration)
        if placed is None:
            continue
        (cell_id,), ts = placed
        end = ts + timedelta(hours=duration)
        magnitude = rng.uniform(0.25, 0.75)
        plan.alarms.append(
            _alarm(
                ts - timedelta(minutes=rng.randint(0, 2)),
                end + timedelta(minutes=rng.randint(0, 20)),
                enb_of[cell_id],
                cell_id,
                rng.choice(_HARDWARE_ALARMS),
                rng.choice(["minor", "major", "critical"]),
            )
        )
        label("hardware_fault", cell_id, ts, end, "cell_availability_pct", magnitude)
        downtime = int(3600 * magnitude)
        plan.moves.append(CounterMove(cell_id, "CELL_DOWNTIME_AUTO", ts, end, offset=downtime))
        plan.moves.append(
            CounterMove(cell_id, "ERAB_REL_ABNORMAL_ENB", ts, end, factor=1.0 + 5 * magnitude)
        )

    for _ in range(scenario_count(_CONFIG_REGRESSIONS, num_cells, days)):
        duration = rng.randint(2, 6)
        placed = place(lambda: [rng.choice(cell_ids)], duration)
        if placed is None:
            continue
        (cell_id,), ts = placed
        end = ts + timedelta(hours=duration)
        parameter = rng.choice(_CM_PARAMETERS)
        kpi, counters = _CM_IMPACTS[parameter]
        magnitude = rng.uniform(0.20, 0.50)
        plan.cm_changes.append(
            _cm_change(
                cell_id,
                parameter,
                ts - timedelta(minutes=rng.randint(2, 55)),
                rng.choice(["planning_tool", "manual_op", "sonauto"]),
                rng,
            )
        )
        label("config_regression", cell_id, ts, end, kpi, magnitude)
        plan.moves.extend(
            CounterMove(cell_id, counter, ts, end, factor=1.0 - magnitude) for counter in counters
        )

    # Last, so that the other scenarios stay where they were for a seed
    for _ in range(scenario_count(_SITE_OUTAGES, num_cells, days)):
        duration = rng.randint(1, 3)
        placed = place(lambda: cells_of[rng.choice(enb_ids)], duration)
        if placed is None:
            continue
        targets, ts = placed
        end = ts + timedelta(hours=duration)
        down_share = rng.uniform(0.30, 0.90)
        magnitude = rng.uniform(0.30, 0.80)
        plan.alarms.append(
            _alarm(
                ts - timedelta(minutes=rng.randint(2, 12)),
                end + timedelta(minutes=rng.randint(0, 20)),
                enb_of[targets[0]],
                None,
                rng.choice(_S1_ALARMS + _TRANSPORT_ALARMS),
                rng.choice(["major", "critical"]),
            )
        )
        for cell_id in targets:
            label("correlated_outage", cell_id, ts, end, "cell_availability_pct", down_share)
            plan.moves.append(
                CounterMove(cell_id, "CELL_DOWNTIME_AUTO", ts, end, offset=int(3600 * down_share))
            )
            plan.moves.extend(
                CounterMove(cell_id, counter, ts, end, factor=1.0 - magnitude)
                for counter in (
                    "RRC_CONN_SETUP_SUCC",
                    "ERAB_ESTAB_SUCC_INIT",
                    "ERAB_ESTAB_SUCC_ADDED",
                )
            )

    return plan


def plan_decoys(
    *,
    cells: Iterable[dict[str, Any]],
    days: int,
    start: datetime,
    num_alarms: int,
    num_cm_changes: int,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (alarms, CM changes) with no fault behind them.

    ``num_alarms`` and ``num_cm_changes`` are the rows already planned; decoys
    top them up to the target volumes, spread over the whole period. Most
    alarms are benign, about 10% are hardware types and 2% transport types
    (S1 or not), so every alarm rule used by a scenario can also be fooled.
    """
    rng = random.Random(f"decoys-{seed}")
    enb_of: dict[int, int] = {c["cell_id"]: c["enb_id"] for c in cells}
    cell_ids = list(enb_of)
    cell_days = len(cell_ids) * days
    last_minute = days * 24 * 60 - 1

    alarms = []
    for _ in range(max(0, round(cell_days * _ALARMS_PER_CELL_DAY) - num_alarms)):
        cell_id = rng.choice(cell_ids)
        raised_at = start + timedelta(minutes=rng.randint(0, last_minute))
        kind = rng.random()
        if kind < 0.02:
            alarm_type, severity = rng.choice(_S1_ALARMS + _TRANSPORT_ALARMS), "major"
        elif kind < 0.12:
            alarm_type = rng.choice(_HARDWARE_ALARMS)
            severity = rng.choice(["minor", "warning"])
        else:
            alarm_type = rng.choice(_BENIGN_ALARMS)
            severity = rng.choice(["minor", "warning"])
        cleared_at = raised_at + timedelta(minutes=rng.randint(5, 120))
        alarms.append(_alarm(raised_at, cleared_at, enb_of[cell_id], cell_id, alarm_type, severity))

    cm_changes = []
    for _ in range(max(0, round(cell_days * _CM_CHANGES_PER_CELL_DAY) - num_cm_changes)):
        changed_at = start + timedelta(minutes=rng.randint(0, last_minute))
        cm_changes.append(
            _cm_change(rng.choice(cell_ids), rng.choice(_CM_PARAMETERS), changed_at, "sonauto", rng)
        )
    return alarms, cm_changes
