"""The inspector's view helpers: plain Python, no database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from telcoscope.inspector.queries import KPIS, Window
from telcoscope.inspector.view import (
    duration_hours,
    hypothesis_cards,
    kpi_figure,
    kpi_order,
)

T0 = datetime(2026, 11, 11, 19, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _hypothesis(rank=1, confidence=0.72, evidence=None, rule_id="rca_004"):
    if evidence is None:
        evidence = {
            "triggers": [
                {
                    "type": "concurrent_fm_alarm",
                    "enb_id": 2,
                    "severity": "major",
                    "alarm_type": "ETH_LINK_DOWN",
                    "raised_at": "2026-11-11T18:57:00+00:00",
                }
            ],
            "tied_kpis": ["erab_setup_sr", "rrc_conn_setup_sr"],
            "detected_kpis": ["cell_availability_pct", "erab_setup_sr", "rrc_conn_setup_sr"],
            "rule_snapshot": {
                "name": "Site-wide outage with transport alarm",
                "likely_cause": "Transport or EPC connectivity lost for the whole site",
                "suggested_actions": ["Check transport ring", "Engage NOC"],
            },
        }
    return {
        "hypothesis_rank": rank,
        "rule_id": rule_id,
        "confidence": confidence,
        "evidence": evidence,
    }


# --- kpi_order ------------------------------------------------------------


def test_kpi_order_puts_dominant_then_tied_then_detected_first():
    order = kpi_order({"dominant_kpi": "erab_setup_sr"}, [_hypothesis()])
    assert order[:3] == ["erab_setup_sr", "rrc_conn_setup_sr", "cell_availability_pct"]
    assert sorted(order) == sorted(KPIS)


def test_kpi_order_without_hypotheses_is_dominant_then_the_mart_order():
    order = kpi_order({"dominant_kpi": "intra_lte_ho_sr"}, [])
    assert order == ["intra_lte_ho_sr", *(k for k in KPIS if k != "intra_lte_ho_sr")]


def test_kpi_order_ignores_unknown_kpis():
    hyp = _hypothesis(evidence={"tied_kpis": ["not_a_kpi"]})
    assert kpi_order({"dominant_kpi": None}, [hyp]) == list(KPIS)


# --- hypothesis_cards -----------------------------------------------------


def test_cards_carry_the_rule_snapshot_and_evidence_phrases():
    [card] = hypothesis_cards([_hypothesis()])
    assert card["rank"] == 1
    assert card["rule_id"] == "rca_004"
    assert card["name"] == "Site-wide outage with transport alarm"
    assert card["cause"] == "Transport or EPC connectivity lost for the whole site"
    assert card["evidence"] == ["major ETH_LINK_DOWN on eNB 2 raised 2026-11-11 18:57 UTC"]
    assert card["actions"] == ["Check transport ring", "Engage NOC"]


def test_cards_use_the_narrators_confidence_tiers():
    cards = hypothesis_cards([_hypothesis(confidence=c) for c in (0.72, 0.45, 0.12)])
    assert [(c["tier"], c["lead"]) for c in cards] == [
        ("confident", "Most likely cause"),
        ("likely", "Likely cause"),
        ("uncertain", "Possible cause"),
    ]


def test_cards_tolerate_evidence_without_a_snapshot():
    [card] = hypothesis_cards([_hypothesis(evidence=["S1 alarm on eNB 7"], rule_id="rca_001")])
    assert card["name"] == "rca_001"
    assert card["cause"] == ""
    assert card["evidence"] == ["S1 alarm on eNB 7"]
    assert card["actions"] == []


# --- duration_hours -------------------------------------------------------


def test_duration_counts_the_last_hour():
    assert duration_hours({"ts_start": T0, "ts_end": T0}) == 1
    assert duration_hours({"ts_start": T0, "ts_end": T0 + 2 * HOUR}) == 3


# --- kpi_figure -----------------------------------------------------------


def _series(hours=range(-3, 4)):
    return [
        {
            "ts": T0 + h * HOUR,
            "erab_setup_sr": 40.0 if h == 0 else 99.0,
            "erab_setup_sr_baseline": 99.5,
        }
        for h in hours
    ]


def _detection(method, severity="major", offset=0):
    return {
        "ts": T0 + offset * HOUR,
        "kpi_name": "erab_setup_sr",
        "method": method,
        "score": -12.0,
        "severity": severity,
        "context": {},
    }


def _figure(detections=(), alarms=(), cm_changes=()):
    return kpi_figure(
        "erab_setup_sr", _series(), list(detections), list(alarms), list(cm_changes), Window(T0, T0)
    )


def test_figure_draws_the_kpi_and_its_baseline():
    fig = _figure()
    names = [t.name for t in fig.data]
    assert "E-RAB setup success rate (%)" in names
    assert "Baseline (median for this hour of the week)" in names
    kpi = next(t for t in fig.data if t.name == "E-RAB setup success rate (%)")
    assert list(kpi.y) == [99.0, 99.0, 99.0, 40.0, 99.0, 99.0, 99.0]


def test_figure_marks_each_method_at_the_kpi_value():
    fig = _figure([_detection("statistical"), _detection("isolation_forest")])
    stat = next(t for t in fig.data if t.name == "Statistical detection")
    iforest = next(t for t in fig.data if t.name == "Isolation Forest detection")
    assert list(stat.y) == [40.0] and list(iforest.y) == [40.0]
    assert stat.marker.symbol != iforest.marker.symbol  # never colour alone


def test_figure_fades_info_detections_and_skips_other_kpis():
    other_kpi = {**_detection("statistical"), "kpi_name": "rrc_conn_setup_sr"}
    fig = _figure(
        [_detection("statistical", "info", offset=-2), _detection("statistical"), other_kpi]
    )
    stat = next(t for t in fig.data if t.name == "Statistical detection")
    assert len(stat.x) == 2
    assert list(stat.marker.opacity) == [0.4, 1.0]


def test_figure_without_detections_has_no_detection_traces():
    names = {t.name for t in _figure().data}
    assert not {"Statistical detection", "Isolation Forest detection"} & names


def test_figure_shades_the_incidents_hours():
    [shade] = [s for s in _figure().layout.shapes if s.type == "rect"][:1]
    assert shade.x0 == T0 and shade.x1 == T0 + HOUR


def test_figure_draws_alarms_until_cleared_and_active_ones_to_the_edge():
    alarms = [
        {
            "raised_at": T0 - 30 * timedelta(minutes=1),
            "cleared_at": T0 + HOUR,
            "cell_id": None,
            "alarm_type": "ETH_LINK_DOWN",
            "severity": "major",
        },
        {
            "raised_at": T0,
            "cleared_at": None,
            "cell_id": 35,
            "alarm_type": "S1_LINK_DOWN",
            "severity": "critical",
        },
    ]
    fig = _figure(alarms=alarms)
    window = Window(T0, T0)
    line = next(t for t in fig.data if t.mode == "lines" and t.y and "Alarms" in t.y)
    assert list(line.x) == [alarms[0]["raised_at"], T0 + HOUR, None, T0, window.view_end, None]
    marks = next(t for t in fig.data if t.mode == "markers" and t.marker.symbol == "triangle-up")
    assert [c[2] for c in marks.customdata] == ["eNB-level", "cell 35"]
    assert marks.customdata[1][3] == "still active"


def test_figure_keeps_both_event_rows_when_there_are_no_events():
    fig = _figure()
    rows = {y for t in fig.data if t.yaxis == "y2" for y in t.y}
    assert rows == {"Alarms", "CM changes"}


def test_figure_shows_the_context_window():
    fig = _figure()
    window = Window(T0, T0)
    assert tuple(fig.layout.xaxis.range) == (window.view_start, window.view_end)
