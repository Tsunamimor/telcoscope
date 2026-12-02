"""Causal scenarios in the synthetic generator. No database needed."""

from __future__ import annotations

import csv
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telcoscope.rca.engine import load_rules
from telcoscope.rca.schema import AlarmTrigger, CmChangeTrigger
from telcoscope.synth import generator
from telcoscope.synth.anomalies import default_anomaly_plan
from telcoscope.synth.generator import COUNTERS, GeneratedData, generate
from telcoscope.synth.scenarios import (
    _PADDING_HOURS,
    ScenarioPlan,
    plan_decoys,
    plan_scenarios,
)

START = datetime(2026, 7, 27, tzinfo=UTC)
SCENARIOS = {"transport_fault", "hardware_fault", "config_regression", "correlated_outage"}
SEVERITIES = ["warning", "minor", "major", "critical"]
SEEDS_DIR = Path(__file__).parents[2] / "dbt" / "seeds"


def _cells(num_cells: int = 100) -> list[dict]:
    enbs = max(1, num_cells // 3)
    return [{"cell_id": i, "enb_id": (i - 1) % enbs + 1} for i in range(1, num_cells + 1)]


def _plan(seed: int = 42, num_cells: int = 100, days: int = 30) -> ScenarioPlan:
    existing = default_anomaly_plan(num_cells=num_cells, days=days, start=START, seed=seed)
    return plan_scenarios(
        cells=_cells(num_cells), days=days, start=START, existing=existing, seed=seed
    )


def _of(plan: ScenarioPlan, pattern: str) -> list:
    return [a for a in plan.anomalies if a.pattern_type == pattern]


def _causes(plan: ScenarioPlan, anomaly, rule_id: str) -> list[float]:
    """Minutes from each cause that satisfies the rule's alarm or CM trigger to the impact."""
    rule = next(r for r in load_rules().rules if r.id == rule_id)
    (trigger,) = [t for t in rule.triggers if isinstance(t, AlarmTrigger | CmChangeTrigger)]
    enb_of = {c["cell_id"]: c["enb_id"] for c in _cells()}
    if isinstance(trigger, AlarmTrigger):
        rows = [
            a["raised_at"]
            for a in plan.alarms
            if re.search(trigger.alarm_pattern, a["alarm_type"])
            and SEVERITIES.index(a["severity"]) >= SEVERITIES.index(trigger.severity_min)
            and (
                a["cell_id"] == anomaly.cell_id
                if trigger.scope == "same_cell"
                else a["enb_id"] == enb_of[anomaly.cell_id]
            )
        ]
        window = trigger.within_minutes
    else:
        assert isinstance(trigger, CmChangeTrigger)
        rows = [c["changed_at"] for c in plan.cm_changes if c["cell_id"] == anomaly.cell_id]
        window = trigger.cm_change_within_minutes
    gaps = [(anomaly.ts_start - at) / timedelta(minutes=1) for at in rows]
    return [g for g in gaps if 0 <= g <= window]


@pytest.fixture(scope="module")
def small() -> GeneratedData:
    return generate(num_cells=20, num_days=7, seed=42, start=START)


def test_counts_at_reference_size():
    plan = _plan()
    assert len(_of(plan, "hardware_fault")) == 60
    assert len(_of(plan, "config_regression")) == 60
    for pattern, events in [("transport_fault", 40), ("correlated_outage", 10)]:
        hits = _of(plan, pattern)
        assert len({(a.ts_start, (a.cell_id - 1) % 33) for a in hits}) == events


def test_counts_scale_down():
    plan = _plan(num_cells=20, days=7)
    assert len(_of(plan, "hardware_fault")) == 3
    assert len(_of(plan, "config_regression")) == 3
    assert len({a.ts_start for a in _of(plan, "correlated_outage")}) == 1


def test_same_seed_repeats_and_other_seed_differs():
    assert _plan(1) == _plan(1)
    assert _plan(1) != _plan(2)


@pytest.mark.parametrize("seed", range(5))
@pytest.mark.parametrize(
    ("pattern", "rule_id", "lo", "hi"),
    [
        ("transport_fault", "rca_001", 2, 12),
        ("hardware_fault", "rca_002", 0, 2),
        ("config_regression", "rca_003", 2, 55),
        ("correlated_outage", "rca_004", 2, 12),
    ],
)
def test_every_impact_has_its_cause_in_time(seed, pattern, rule_id, lo, hi):
    plan = _plan(seed)
    for a in _of(plan, pattern):
        assert any(lo <= gap <= hi for gap in _causes(plan, a, rule_id))


@pytest.mark.parametrize("seed", range(5))
def test_site_scenarios_hit_every_cell_of_one_enb(seed):
    """Each eNB-level alarm is followed by a transport fault or an outage on all its cells."""
    plan = _plan(seed)
    cells_of: dict[int, set[int]] = {}
    for c in _cells():
        cells_of.setdefault(c["enb_id"], set()).add(c["cell_id"])
    site_alarms = [a for a in plan.alarms if a["cell_id"] is None]
    assert len(site_alarms) == 50
    for alarm in site_alarms:
        hits = [
            a
            for a in plan.anomalies
            if 0 <= (a.ts_start - alarm["raised_at"]) / timedelta(minutes=1) <= 12
            and a.cell_id in cells_of[alarm["enb_id"]]
        ]
        assert {a.cell_id for a in hits} == cells_of[alarm["enb_id"]]
        (pattern,) = {a.pattern_type for a in hits}
        if pattern == "correlated_outage":
            assert re.search("^(S1|SCTP|ETH)_", alarm["alarm_type"])
        else:
            assert pattern == "transport_fault"
            assert alarm["alarm_type"].startswith("S1_")


def test_outages_include_alarms_rca_001_cannot_explain():
    """Some outage alarms are S1 (both rules fire), some aren't (only rca_004)."""
    types = {a["alarm_type"][:2] for s in range(3) for a in _plan(s).alarms if a["cell_id"] is None}
    assert {"S1", "SC", "ET"} <= types


@pytest.mark.parametrize("seed", range(10))
@pytest.mark.parametrize(("num_cells", "days"), [(100, 30), (20, 7)])
def test_scenarios_stay_apart_and_inside_the_period(seed, num_cells, days):
    existing = default_anomaly_plan(num_cells=num_cells, days=days, start=START, seed=seed)
    plan = _plan(seed, num_cells, days)
    pad = timedelta(hours=_PADDING_HOURS)
    for i, a in enumerate(plan.anomalies):
        assert START <= a.ts_start < a.ts_end <= START + timedelta(days=days)
        for b in plan.anomalies[:i] + existing.anomalies:
            if a.cell_id == b.cell_id:
                assert a.ts_start >= b.ts_end + pad or b.ts_start >= a.ts_end + pad


@pytest.mark.parametrize(("num_cells", "days"), [(1, 1), (5, 2), (20, 1)])
def test_tiny_runs_do_not_fail_or_hang(num_cells, days):
    _plan(num_cells=num_cells, days=days)


def test_decoys_reach_target_volume_and_span_the_period():
    alarms, changes = plan_decoys(
        cells=_cells(), days=30, start=START, num_alarms=500, num_cm_changes=100, seed=42
    )
    assert len(alarms) == 2500
    assert len(changes) == 200
    for times in ([a["raised_at"] for a in alarms], [c["changed_at"] for c in changes]):
        assert START <= min(times) < START + timedelta(days=1)
        assert START + timedelta(days=29) <= max(times) < START + timedelta(days=30)
    for pattern in ("^S1_", "^(SCTP|ETH)_", "^(BOARD|RRU|RU)_"):
        assert any(re.search(pattern, a["alarm_type"]) for a in alarms)


def test_decoys_never_negative():
    assert plan_decoys(
        cells=_cells(5), days=1, start=START, num_alarms=999, num_cm_changes=999
    ) == ([], [])


def test_generated_volumes_and_uids(small):
    assert len(small.fm_alarms) == 20 * 7
    assert len(small.cm_changes) == 14
    assert small.fm_alarms["alarm_uid"].to_list() == list(range(1, 141))
    assert small.cm_changes["change_uid"].to_list() == list(range(1, 15))
    assert set(small.synth_truth["pattern_type"]) >= SCENARIOS


def test_existing_output_is_unchanged(small, monkeypatch):
    """Scenarios only add rows and only move the counters they plan to move."""
    moves = []
    real = generator.plan_scenarios

    def spy(**kwargs):
        plan = real(**kwargs)
        moves.extend(plan.moves)
        return plan

    monkeypatch.setattr(generator, "plan_scenarios", spy)
    generate(num_cells=20, num_days=7, seed=42, start=START)
    monkeypatch.setattr(generator, "plan_scenarios", lambda **kw: ScenarioPlan())
    monkeypatch.setattr(generator, "plan_decoys", lambda **kw: ([], []))
    before = generate(num_cells=20, num_days=7, seed=42, start=START)

    for name in ("fm_alarms", "cm_changes", "synth_truth"):
        old, new = getattr(before, name), getattr(small, name)
        assert len(new) > len(old) > 0
        assert new.head(len(old)).to_dicts() == old.to_dicts()

    def values(data):
        rows = data.pm_measurements.select("ts", "cell_id", "counter_id", "value").iter_rows()
        return {(ts, cell, counter): value for ts, cell, counter, value in rows}

    old, new = values(before), values(small)
    assert old.keys() == new.keys()
    expected = dict(old)
    for m in moves:
        ts = m.ts_start
        while ts < m.ts_end:
            key = (ts, m.cell_id, COUNTERS[m.counter])
            expected[key] = old[key] * m.factor + m.offset
            ts += timedelta(hours=1)
    assert expected != old
    assert new == pytest.approx(expected)


def test_hardware_fault_lowers_availability_and_raises_drops():
    plan = _plan()
    for a in _of(plan, "hardware_fault"):
        moves = {
            m.counter: m for m in plan.moves if m.cell_id == a.cell_id and m.ts_start == a.ts_start
        }
        assert set(moves) == {"CELL_DOWNTIME_AUTO", "ERAB_REL_ABNORMAL_ENB"}
        assert 0 < moves["CELL_DOWNTIME_AUTO"].offset < 3600
        assert moves["ERAB_REL_ABNORMAL_ENB"].factor > 1
        assert all(m.ts_end == a.ts_end for m in moves.values())


def test_outage_lowers_availability_and_accessibility_on_every_cell():
    plan = _plan()
    for a in _of(plan, "correlated_outage"):
        moves = {
            m.counter: m for m in plan.moves if m.cell_id == a.cell_id and m.ts_start == a.ts_start
        }
        assert set(moves) == {
            "CELL_DOWNTIME_AUTO",
            "RRC_CONN_SETUP_SUCC",
            "ERAB_ESTAB_SUCC_INIT",
            "ERAB_ESTAB_SUCC_ADDED",
        }
        # at least the 10% drop rca_004 needs, at most 90% so the cell still has traffic
        assert 360 <= moves["CELL_DOWNTIME_AUTO"].offset <= 3240
        assert all(m.factor < 1 for c, m in moves.items() if c != "CELL_DOWNTIME_AUTO")
        assert all(m.ts_end == a.ts_end for m in moves.values())


def test_expected_rules_seed_matches_scenarios_and_library():
    with open(SEEDS_DIR / "rca_expected_rules.csv", newline="", encoding="utf-8") as f:
        mapping = {r["pattern_type"]: r["expected_rule_id"] for r in csv.DictReader(f)}
    assert mapping == {
        "transport_fault": "rca_001",
        "hardware_fault": "rca_002",
        "config_regression": "rca_003",
        "correlated_outage": "rca_004",
    }
    assert set(mapping) == SCENARIOS
    assert set(mapping.values()) <= {r.id for r in load_rules().rules}
