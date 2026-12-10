"""Unit tests for the Isolation Forest KPI attribution. No database."""

from __future__ import annotations

import polars as pl

from telcoscope.detect.isolation import _FEATURE_COLS, dominant_kpis

# Medians and rough spreads like the dev mart's (seed 42)
_NORMAL = {
    "rrc_conn_setup_sr": 99.4,
    "erab_setup_sr": 99.3,
    "erab_drop_rate": 0.18,
    "intra_lte_ho_sr": 98.8,
    "dl_user_throughput_kbps": 48_400.0,
    "cell_availability_pct": 100.0,
}
_SPREAD = {
    "rrc_conn_setup_sr": 3.9,
    "erab_setup_sr": 3.7,
    "erab_drop_rate": 0.13,
    "intra_lte_ho_sr": 1.7,
    "dl_user_throughput_kbps": 12_600.0,
    "cell_availability_pct": 3.0,
}


def _reference(**spread: float) -> pl.DataFrame:
    """Rows at median minus, median and median plus each KPI's spread."""
    spread = {**_SPREAD, **spread}
    return pl.DataFrame(
        {k: [_NORMAL[k] - spread[k], _NORMAL[k], _NORMAL[k] + spread[k]] for k in _FEATURE_COLS}
    )


def _label(reference: pl.DataFrame, **moved: float) -> str:
    row = pl.DataFrame([{**_NORMAL, **moved}])
    [kpi] = dominant_kpis(row, reference).to_list()
    return kpi


def test_a_few_points_of_rrc_beats_throughput_at_its_median():
    assert _label(_reference(), rrc_conn_setup_sr=93.0) == "rrc_conn_setup_sr"


def test_kbps_scale_does_not_swamp_percent_kpis():
    """Throughput 2,000 kbps off (under 0.2 sd) loses to handover 1 sd off."""
    row = {"dl_user_throughput_kbps": 46_400.0, "intra_lte_ho_sr": 97.1}
    assert _label(_reference(), **row) == "intra_lte_ho_sr"


def test_throughput_is_named_when_it_moves_most():
    row = {"dl_user_throughput_kbps": 20_000.0, "rrc_conn_setup_sr": 97.0}
    assert _label(_reference(), **row) == "dl_user_throughput_kbps"


def test_an_outage_is_named_by_availability():
    """A site outage: availability and the setup KPIs all fall hard."""
    row = {"cell_availability_pct": 40.0, "rrc_conn_setup_sr": 60.0, "erab_setup_sr": 60.0}
    assert _label(_reference(), **row) == "cell_availability_pct"


def test_a_kpi_with_no_spread_is_never_named():
    reference = _reference(cell_availability_pct=0.0)
    row = {"cell_availability_pct": 10.0, "erab_drop_rate": 0.2}
    assert _label(reference, **row) == "erab_drop_rate"


def test_one_label_per_row():
    rows = pl.DataFrame(
        [{**_NORMAL, "intra_lte_ho_sr": 80.0}, {**_NORMAL, "erab_drop_rate": 1.5}, _NORMAL]
    )
    labels = dominant_kpis(rows, _reference())
    assert labels.name == "kpi_name"
    assert labels.to_list()[:2] == ["intra_lte_ho_sr", "erab_drop_rate"]
