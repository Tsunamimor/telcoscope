"""The RCA triggers' Python logic over a canned query row. No database.

Each resolver runs one query and then decides from its row: scope,
strength, direction and threshold. A fake connection returns the row
the test chooses and records the SQL, so these run in every CI job;
the SQL itself is covered by the DB-driven smoke tests.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from telcoscope.rca.schema import (
    AlarmTrigger,
    CmChangeTrigger,
    KpiPatternTrigger,
    NeighbourAnomalyTrigger,
)
from telcoscope.rca.triggers.alarm import resolve_alarm
from telcoscope.rca.triggers.cm_change import resolve_cm_change
from telcoscope.rca.triggers.kpi_pattern import resolve_kpi_pattern
from telcoscope.rca.triggers.neighbour import resolve_neighbour

T0 = datetime(2026, 11, 11, 19, tzinfo=UTC)
INCIDENT = {"cell_id": 35, "ts_start": T0}


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.conn.sql, self.conn.params = sql, params

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.conn.row


class _Conn:
    """Returns ``row`` from any query and keeps the last SQL and params."""

    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self.row = row
        self.sql = ""
        self.params: dict[str, Any] = {}

    def cursor(self) -> _Cursor:
        return _Cursor(self)


# --- concurrent_fm_alarm ------------------------------------------------------


def _alarm_row(minutes_before: float, cell_id: int | None = 35):
    raised = T0 - timedelta(minutes=minutes_before)
    return (539, cell_id, 2, "ETH_LINK_DOWN", "major", raised)


def test_alarm_no_row_is_no_match():
    trigger = AlarmTrigger(alarm_pattern="LINK", within_minutes=30)
    assert resolve_alarm(INCIDENT, trigger, _Conn(None)) is None


@pytest.mark.parametrize(
    ("minutes_before", "strength"), [(0, 1.0), (15, 0.5), (30, 0.0), (-5, 1.0)]
)
def test_alarm_strength_decays_across_the_window(minutes_before, strength):
    trigger = AlarmTrigger(alarm_pattern="LINK", within_minutes=30)
    match = resolve_alarm(INCIDENT, trigger, _Conn(_alarm_row(minutes_before)))
    assert match is not None
    assert match.strength == pytest.approx(strength)
    assert match.evidence["alarm_uid"] == 539
    assert match.evidence["delta_minutes"] == pytest.approx(max(minutes_before, 0))


def test_alarm_same_cell_scope_filters_on_the_cell():
    conn = _Conn(_alarm_row(5))
    resolve_alarm(INCIDENT, AlarmTrigger(alarm_pattern="LINK", within_minutes=30), conn)
    assert "f.cell_id = %(cell_id)s" in conn.sql
    assert conn.params["window_start"] == T0 - timedelta(minutes=30)


@pytest.mark.parametrize("scope", ["same_enb", "same_region"])
def test_alarm_wider_scopes_match_the_cells_enb(scope):
    conn = _Conn(_alarm_row(5, cell_id=None))
    trigger = AlarmTrigger(alarm_pattern="LINK", within_minutes=30, scope=scope)
    match = resolve_alarm(INCIDENT, trigger, conn)
    assert "f.enb_id = (" in conn.sql
    assert match is not None and match.evidence["matched_cell_id"] is None


@pytest.mark.parametrize(
    ("floor", "rank"), [("warning", 1), ("minor", 2), ("major", 3), ("critical", 4)]
)
def test_alarm_severity_floor_is_passed_as_a_rank(floor, rank):
    conn = _Conn(None)
    trigger = AlarmTrigger(alarm_pattern="LINK", within_minutes=30, severity_min=floor)
    resolve_alarm(INCIDENT, trigger, conn)
    assert conn.params["severity_floor"] == rank


# --- recent_cm_change ---------------------------------------------------------


def _cm_row(minutes_before: float, cell_id: int = 35):
    changed = T0 - timedelta(minutes=minutes_before)
    return (238, cell_id, "qOffsetCell", "0", "10", changed, "sonauto")


def test_cm_change_no_row_is_no_match():
    trigger = CmChangeTrigger(cm_change_within_minutes=60)
    assert resolve_cm_change(INCIDENT, trigger, _Conn(None)) is None


def test_cm_change_strength_decays_and_evidence_names_the_change():
    trigger = CmChangeTrigger(cm_change_within_minutes=60)
    match = resolve_cm_change(INCIDENT, trigger, _Conn(_cm_row(15)))
    assert match is not None
    assert match.strength == pytest.approx(0.75)
    assert match.evidence["parameter"] == "qOffsetCell"
    assert (match.evidence["old_value"], match.evidence["new_value"]) == ("0", "10")
    assert match.evidence["changed_by"] == "sonauto"


def test_cm_change_parameter_filter_only_when_set():
    any_param = _Conn(None)
    resolve_cm_change(INCIDENT, CmChangeTrigger(cm_change_within_minutes=60), any_param)
    assert "parameter" not in any_param.params
    assert "cm.parameter = %(parameter)s" not in any_param.sql

    one_param = _Conn(None)
    trigger = CmChangeTrigger(cm_change_within_minutes=60, parameter="pMax")
    resolve_cm_change(INCIDENT, trigger, one_param)
    assert one_param.params["parameter"] == "pMax"
    assert "cm.parameter = %(parameter)s" in one_param.sql


def test_cm_change_same_enb_scope_joins_through_the_cells():
    conn = _Conn(_cm_row(5, cell_id=36))
    trigger = CmChangeTrigger(cm_change_within_minutes=60, scope="same_enb")
    match = resolve_cm_change(INCIDENT, trigger, conn)
    assert "JOIN dims.dim_cell c2 ON c2.enb_id = c1.enb_id" in conn.sql
    assert match is not None and match.evidence["matched_cell_id"] == 36


# --- kpi_pattern --------------------------------------------------------------


def _kpi(direction="drop", magnitude=10.0, kpi="cell_availability_pct"):
    return KpiPatternTrigger(kpi=kpi, direction=direction, magnitude_pct=magnitude)


@pytest.mark.parametrize(
    "row",
    [None, (None, 100.0), (60.0, None), (60.0, 0.0)],
    ids=["no-row", "no-current", "no-baseline", "zero-baseline"],
)
def test_kpi_pattern_without_usable_values_is_no_match(row):
    assert resolve_kpi_pattern(INCIDENT, _kpi(), _Conn(row)) is None


def test_kpi_pattern_drop_fires_and_reports_the_change():
    match = resolve_kpi_pattern(INCIDENT, _kpi(), _Conn((68.8889, 100.0)))
    assert match is not None
    assert match.evidence["pct_change"] == pytest.approx(-31.11)
    assert match.evidence["threshold_pct"] == 10.0
    assert match.strength == 1.0  # saturates above the threshold


def test_kpi_pattern_wrong_direction_is_no_match():
    assert resolve_kpi_pattern(INCIDENT, _kpi("spike"), _Conn((60.0, 100.0))) is None
    assert resolve_kpi_pattern(INCIDENT, _kpi("drop"), _Conn((140.0, 100.0))) is None


def test_kpi_pattern_spike_fires():
    match = resolve_kpi_pattern(INCIDENT, _kpi("spike", kpi="erab_drop_rate"), _Conn((2.0, 1.0)))
    assert match is not None and match.evidence["pct_change"] == pytest.approx(100.0)


def test_kpi_pattern_below_threshold_is_no_match():
    assert resolve_kpi_pattern(INCIDENT, _kpi(magnitude=50.0), _Conn((60.0, 100.0))) is None


def test_kpi_pattern_reads_the_incident_hour_and_the_day_before():
    conn = _Conn((60.0, 100.0))
    incident = {"cell_id": 35, "ts_start": T0 + timedelta(minutes=20)}
    resolve_kpi_pattern(incident, _kpi(), conn)
    assert conn.params["hour"] == T0
    assert conn.params["baseline_start"] == T0 - timedelta(hours=24)
    assert conn.params["baseline_end"] == T0 - timedelta(hours=1)


def test_kpi_pattern_refuses_an_unknown_kpi():
    with pytest.raises(ValueError, match="Unknown KPI name"):
        resolve_kpi_pattern(INCIDENT, _kpi(kpi="1; DROP TABLE x"), _Conn(None))


# --- neighbour_cell_anomaly ---------------------------------------------------


def _neighbour(minimum=2):
    return NeighbourAnomalyTrigger(neighbour_anomalies_min=minimum, within_minutes=15)


def test_neighbour_no_row_is_no_match():
    assert resolve_neighbour(INCIDENT, _neighbour(), _Conn(None)) is None


def test_neighbour_below_the_minimum_is_no_match():
    assert resolve_neighbour(INCIDENT, _neighbour(), _Conn((1, [2], 2))) is None
    assert resolve_neighbour(INCIDENT, _neighbour(), _Conn((None, None, 2))) is None


def test_neighbour_strength_is_the_share_of_other_cells():
    match = resolve_neighbour(INCIDENT, _neighbour(), _Conn((2, [2, 68], 4)))
    assert match is not None
    assert match.strength == 0.5
    assert match.evidence["neighbour_cell_ids"] == [2, 68]
    assert match.evidence["neighbour_cells_total"] == 4
