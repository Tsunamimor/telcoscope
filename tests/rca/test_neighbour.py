"""The neighbour trigger and rca_004, the site outage rule."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from telcoscope.config import settings
from telcoscope.rca.engine import load_rules
from telcoscope.rca.schema import AlarmTrigger, KpiPatternTrigger, NeighbourAnomalyTrigger
from telcoscope.rca.triggers.neighbour import resolve_neighbour
from telcoscope.synth.scenarios import _BENIGN_ALARMS, _HARDWARE_ALARMS, _S1_ALARMS

T0 = datetime(1970, 1, 1, 10, tzinfo=UTC)
ENB = -21
CELLS = [-21, -22, -23, -24]  # the first is the incident's


def _rule(rule_id):
    return next(r for r in load_rules().rules if r.id == rule_id)


def _trigger(rule, kind):
    (trigger,) = [t for t in rule.triggers if isinstance(t, kind)]
    return trigger


def test_rca_004_needs_neighbours_availability_and_a_transport_alarm():
    rule = _rule("rca_004")
    assert _trigger(rule, NeighbourAnomalyTrigger).neighbour_anomalies_min == 2
    kpi = _trigger(rule, KpiPatternTrigger)
    assert (kpi.kpi, kpi.direction) == ("cell_availability_pct", "drop")
    alarm = _trigger(rule, AlarmTrigger)
    for alarm_type in [*_S1_ALARMS, "SCTP_ASSOCIATION_FAILURE", "ETH_LINK_DOWN", "IP_PATH_LOSS"]:
        assert re.search(alarm.alarm_pattern, alarm_type)
    for alarm_type in [*_HARDWARE_ALARMS, *_BENIGN_ALARMS, "X2_NEIGHBOUR_TIMEOUT", "VIP_FAILURE"]:
        assert not re.search(alarm.alarm_pattern, alarm_type)


def test_rca_004_outranks_rca_001_on_the_same_alarm():
    """Same window and every S1 alarm, so with all neighbours down rca_004 ranks first."""
    rca_001, rca_004 = _rule("rca_001"), _rule("rca_004")
    s1, site = _trigger(rca_001, AlarmTrigger), _trigger(rca_004, AlarmTrigger)
    assert site.within_minutes == s1.within_minutes
    assert site.severity_min == s1.severity_min
    for alarm_type in _S1_ALARMS:
        assert re.search(s1.alarm_pattern, alarm_type)
    assert rca_004.confidence > rca_001.confidence


@pytest.fixture
def conn():
    """A connection whose rows are rolled back, with a four-cell test eNB."""
    try:
        c = psycopg.connect(settings.postgres_url.replace("+psycopg", ""))
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    (ready,) = c.execute(
        "SELECT to_regclass('dims.dim_vendor') IS NOT NULL"
        " AND to_regclass('analytics.anomalies') IS NOT NULL"
    ).fetchone()
    vendor = (
        c.execute("SELECT min(vendor_id) FROM dims.dim_vendor").fetchone()[0] if ready else None
    )
    if vendor is None:
        c.close()
        pytest.skip("dims and analytics.anomalies not loaded: run `make seed`")
    c.execute(
        "INSERT INTO dims.dim_enb (enb_id, enb_name, vendor_id) VALUES (%s, 'test', %s)",
        (ENB, vendor),
    )
    for cell in CELLS:
        c.execute(
            """
            INSERT INTO dims.dim_cell (cell_id, cell_name, enb_id, created_at)
            VALUES (%s, %s, %s, NOW())
            """,
            (cell, f"test_{cell}", ENB),
        )
    yield c
    c.rollback()
    c.close()


def _detect(conn, cell, minutes, severity="major"):
    conn.execute(
        """
        INSERT INTO analytics.anomalies (ts, cell_id, kpi_name, method, score, severity, detected_at)
        VALUES (%s, %s, 'k', 'statistical', 1, %s, NOW())
        """,
        (T0 + timedelta(minutes=minutes), cell, severity),
    )


def _resolve(conn):
    trigger = NeighbourAnomalyTrigger(neighbour_anomalies_min=2, within_minutes=15)
    return resolve_neighbour({"cell_id": CELLS[0], "ts_start": T0}, trigger, conn)


def test_neighbour_ignores_info_own_cell_and_late_detections(conn):
    _detect(conn, -21, 0)  # own cell
    _detect(conn, -22, 0)
    _detect(conn, -23, 0, "info")
    _detect(conn, -24, 16)  # outside the window
    assert _resolve(conn) is None


def test_neighbour_strength_is_the_share_of_the_enbs_other_cells(conn):
    _detect(conn, -22, -15)
    _detect(conn, -24, 15)
    _detect(conn, -24, 0)  # counted once
    match = _resolve(conn)
    assert match.strength == pytest.approx(2 / 3, abs=1e-4)
    assert match.evidence["neighbour_cell_count"] == 2
    assert match.evidence["neighbour_cells_total"] == 3
    assert sorted(match.evidence["neighbour_cell_ids"]) == [-24, -22]

    _detect(conn, -23, 5, "minor")
    assert _resolve(conn).strength == 1.0
