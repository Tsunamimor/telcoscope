"""Unit tests for the incident grouper.

Pure-function tests — no DB, no I/O, no fixtures. Each test builds its
inputs inline so a failing test tells you exactly what it exercises.
"""

from datetime import UTC, datetime, timedelta

from telcoscope.incidents.grouper import GAP_THRESHOLD, Incident, group_anomalies

T0 = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)


def _anom(
    cell: int = 1001,
    offset_hours: float = 0,
    severity: str = "minor",
    method: str = "statistical",
    kpi: str | None = "rrc_conn_setup_sr",
    score: float | None = None,
) -> dict:
    anom = {
        "cell_id": cell,
        "ts": T0 + timedelta(hours=offset_hours),
        "severity": severity,
        "method": method,
        "kpi_name": kpi,
    }
    if score is not None:
        anom["score"] = score
    return anom


def test_empty_input_returns_empty_list():
    assert group_anomalies([]) == []


def test_single_anomaly_produces_one_incident():
    result = group_anomalies([_anom()])
    assert len(result) == 1
    inc = result[0]
    assert inc.cell_id == 1001
    assert inc.ts_start == T0
    assert inc.ts_end == T0
    assert inc.detection_count == 1


def test_two_anomalies_within_gap_group_into_one_incident():
    anoms = [_anom(offset_hours=0), _anom(offset_hours=1)]
    result = group_anomalies(anoms)
    assert len(result) == 1
    assert result[0].detection_count == 2
    assert result[0].ts_start == T0
    assert result[0].ts_end == T0 + timedelta(hours=1)


def test_two_anomalies_beyond_gap_split_into_two_incidents():
    anoms = [_anom(offset_hours=0), _anom(offset_hours=3)]
    result = group_anomalies(anoms)
    assert len(result) == 2
    assert all(i.detection_count == 1 for i in result)


def test_different_cells_always_split():
    anoms = [_anom(cell=1001), _anom(cell=1002)]
    result = group_anomalies(anoms)
    assert len(result) == 2
    assert {i.cell_id for i in result} == {1001, 1002}


def test_mixed_severity_rolls_up_to_max():
    anoms = [
        _anom(offset_hours=0, severity="minor"),
        _anom(offset_hours=1, severity="critical"),
        _anom(offset_hours=1.5, severity="major"),
    ]
    result = group_anomalies(anoms)
    assert len(result) == 1
    assert result[0].severity == "critical"


def test_methods_deduplicated_and_sorted():
    anoms = [
        _anom(offset_hours=0, method="statistical"),
        _anom(offset_hours=1, method="isolation_forest"),
        _anom(offset_hours=1.5, method="statistical"),
    ]
    result = group_anomalies(anoms)
    assert result[0].methods == ("isolation_forest", "statistical")


def test_dominant_kpi_is_most_frequent():
    anoms = [
        _anom(offset_hours=0, kpi="erab_drop_rate"),
        _anom(offset_hours=0.5, kpi="erab_drop_rate"),
        _anom(offset_hours=1, kpi="rrc_conn_setup_sr"),
    ]
    result = group_anomalies(anoms)
    assert result[0].dominant_kpi == "erab_drop_rate"


def test_ts_span_covers_min_to_max_regardless_of_input_order():
    anoms = [
        _anom(offset_hours=1),
        _anom(offset_hours=0),  # out of order on purpose
        _anom(offset_hours=2),
    ]
    result = group_anomalies(anoms)
    assert result[0].ts_start == T0
    assert result[0].ts_end == T0 + timedelta(hours=2)


def test_exact_gap_boundary_still_groups():
    """A gap of exactly GAP_THRESHOLD should still count as 'within gap'."""
    anoms = [
        _anom(offset_hours=0),
        _anom(offset_hours=GAP_THRESHOLD.total_seconds() / 3600),
    ]
    result = group_anomalies(anoms)
    assert len(result) == 1


def test_returns_frozen_incident_instances():
    result = group_anomalies([_anom()])
    assert isinstance(result[0], Incident)


def test_dominant_kpi_tie_does_not_depend_on_input_order():
    anoms = [_anom(kpi="rrc_conn_setup_sr"), _anom(kpi="erab_drop_rate"), _anom(kpi=None)]
    assert group_anomalies(anoms) == group_anomalies(anoms[::-1])
    assert group_anomalies(anoms)[0].dominant_kpi == "erab_drop_rate"


# ---------------------------------------------------------------------
# dominant_kpi tie-break (BKL-022): single-KPI detections, then count,
# then severity, then |score|, then name. tied_kpis: same single-KPI
# count as the dominant KPI (BKL-023)
# ---------------------------------------------------------------------


def _iforest(kpi: str = "dl_user_throughput_kbps", **kw) -> dict:
    return _anom(method="isolation_forest", kpi=kpi, **kw)


def test_tie_severity_wins():
    anoms = [
        _anom(offset_hours=0, kpi="dl_user_throughput_kbps", severity="minor"),
        _anom(offset_hours=1, kpi="rrc_conn_setup_sr", severity="major"),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "rrc_conn_setup_sr"
    assert inc.tied_kpis == ("rrc_conn_setup_sr", "dl_user_throughput_kbps")


def test_tie_score_wins_when_severity_ties():
    anoms = [
        _anom(offset_hours=0, kpi="dl_user_throughput_kbps", severity="major", score=-60.0),
        _anom(offset_hours=1, kpi="erab_setup_sr", severity="major", score=-114.8),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "erab_setup_sr"  # |score| counts, not its sign
    assert inc.tied_kpis == ("erab_setup_sr", "dl_user_throughput_kbps")


def test_tie_name_wins_when_everything_else_ties():
    anoms = [
        _anom(offset_hours=0, kpi="rrc_conn_setup_sr", score=10.0),
        _anom(offset_hours=1, kpi="erab_setup_sr", score=-10.0),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "erab_setup_sr"
    assert inc.tied_kpis == ("erab_setup_sr", "rrc_conn_setup_sr")


def test_missing_score_counts_as_zero():
    anoms = [
        _anom(offset_hours=0, kpi="erab_setup_sr"),
        _anom(offset_hours=1, kpi="rrc_conn_setup_sr", score=0.5),
    ]
    assert group_anomalies(anoms)[0].dominant_kpi == "rrc_conn_setup_sr"


def test_single_kpi_detections_beat_the_isolation_forest_guess():
    """Isolation Forest's KPI is a guess; a critical one still loses the tie.

    The dev data's cell 18 S1 fault: two throughput detections from the
    Isolation Forest (critical), two each of rrc and erab from the
    statistical detector.
    """
    anoms = [
        _anom(offset_hours=0, kpi="rrc_conn_setup_sr", severity="minor", score=-22.7),
        _anom(offset_hours=0, kpi="erab_setup_sr", severity="major", score=-114.8),
        _iforest(offset_hours=0, severity="critical"),
        _anom(offset_hours=1, kpi="rrc_conn_setup_sr", severity="minor", score=-20.1),
        _anom(offset_hours=1, kpi="erab_setup_sr", severity="major", score=-114.3),
        _iforest(offset_hours=1, severity="critical"),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "erab_setup_sr"
    assert inc.tied_kpis == ("erab_setup_sr", "rrc_conn_setup_sr")


def test_isolation_forest_picks_the_dominant_kpi_but_keeps_the_tie():
    """A transport fault: statistical flags rrc and erab once each, and the
    Isolation Forest names erab. Both stay tied for the narrative."""
    anoms = [
        _anom(offset_hours=0, kpi="rrc_conn_setup_sr"),
        _anom(offset_hours=0, kpi="erab_setup_sr"),
        _iforest(offset_hours=0, kpi="erab_setup_sr"),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "erab_setup_sr"
    assert inc.tied_kpis == ("erab_setup_sr", "rrc_conn_setup_sr")


def test_isolation_forest_decides_when_nothing_else_does():
    anoms = [
        _iforest(offset_hours=0),
        _iforest(offset_hours=1),
        _iforest(offset_hours=1.5, kpi="intra_lte_ho_sr"),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "dl_user_throughput_kbps"
    assert inc.tied_kpis == ("dl_user_throughput_kbps",)


def test_more_detections_beat_a_higher_severity():
    anoms = [
        _anom(offset_hours=0, kpi="erab_drop_rate"),
        _anom(offset_hours=0.5, kpi="erab_drop_rate"),
        _anom(offset_hours=1, kpi="rrc_conn_setup_sr", severity="critical"),
    ]
    [inc] = group_anomalies(anoms)
    assert inc.dominant_kpi == "erab_drop_rate"
    assert inc.tied_kpis == ("erab_drop_rate",)


def test_no_kpi_means_no_dominant_or_tied_kpis():
    [inc] = group_anomalies([_anom(kpi=None)])
    assert (inc.dominant_kpi, inc.tied_kpis) == (None, ())
