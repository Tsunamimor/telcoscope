"""Unit tests for the Isolation Forest detector and its KPI attribution. No database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl

from telcoscope.detect.base import DETECTION_SCHEMA
from telcoscope.detect.isolation import _FEATURE_COLS, IsolationForestDetector, dominant_kpis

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


# --- IsolationForestDetector.detect -----------------------------------------


def _kpi_frame(faults: dict[int, dict[str, float]] | None = None, hours: int = 48) -> pl.DataFrame:
    """Four cells of normal hours with a little noise; ``faults`` overrides rows."""
    rng = np.random.default_rng(0)
    start = datetime(2026, 11, 1, tzinfo=UTC)
    rows = []
    for cell_id in range(1, 5):
        for h in range(hours):
            rows.append(
                {
                    "ts": start + timedelta(hours=h),
                    "cell_id": cell_id,
                    **{k: _NORMAL[k] + rng.normal(0, _SPREAD[k] / 10) for k in _FEATURE_COLS},
                }
            )
    for index, moved in (faults or {}).items():
        rows[index].update(moved)
    return pl.DataFrame(rows).with_columns(pl.col("ts").dt.replace_time_zone("UTC"))


def test_detect_flags_the_faulty_hours_and_names_the_kpi():
    faults = {10: {"erab_setup_sr": 40.0}, 70: {"cell_availability_pct": 60.0}}
    result = IsolationForestDetector().detect(_kpi_frame(faults))
    assert result.columns == list(DETECTION_SCHEMA)
    flagged = {(r["cell_id"], r["kpi_name"]) for r in result.iter_rows(named=True)}
    assert (1, "erab_setup_sr") in flagged  # row 10: cell 1
    assert (2, "cell_availability_pct") in flagged  # row 70: cell 2
    assert (result["score"] > 0).all()


def test_detect_grades_severity_from_the_score():
    result = IsolationForestDetector().detect(_kpi_frame({10: {"erab_setup_sr": 5.0}}))
    detector = IsolationForestDetector()
    for row in result.iter_rows(named=True):
        assert row["severity"] == detector._score_to_severity(row["score"])
    worst = result.sort("score", descending=True).row(0, named=True)
    assert worst["kpi_name"] == "erab_setup_sr"
    assert worst["severity"] in ("major", "critical")


def test_detect_records_every_kpi_in_the_context():
    result = IsolationForestDetector().detect(_kpi_frame({10: {"erab_setup_sr": 40.0}}))
    row = result.sort("score", descending=True).row(0, named=True)
    assert set(row["context"]) == set(_FEATURE_COLS)
    assert row["context"]["erab_setup_sr"] == 40.0


def test_detect_skips_rows_with_a_missing_kpi():
    frame = _kpi_frame({10: {"erab_setup_sr": None}, 11: {"erab_setup_sr": 1.0}})
    result = IsolationForestDetector().detect(frame)
    hours = set(result.filter(pl.col("cell_id") == 1)["ts"].to_list())
    start = frame["ts"][0]
    assert start + timedelta(hours=10) not in hours  # dropped, not scored
    assert start + timedelta(hours=11) in hours


def test_detect_accepts_availability_as_decimal():
    """The mart's cell_availability_pct is NUMERIC, so it arrives as Decimal."""
    frame = _kpi_frame({10: {"erab_setup_sr": 40.0}}).with_columns(
        pl.col("cell_availability_pct").cast(pl.Decimal(scale=4))
    )
    assert len(IsolationForestDetector().detect(frame)) > 0


def test_detect_is_repeatable_for_a_seed():
    frame = _kpi_frame({10: {"erab_setup_sr": 40.0}})
    first = IsolationForestDetector(random_state=7).detect(frame)
    second = IsolationForestDetector(random_state=7).detect(frame)
    assert first.select("ts", "cell_id", "kpi_name", "score").equals(
        second.select("ts", "cell_id", "kpi_name", "score")
    )


def test_detect_with_nothing_anomalous_returns_an_empty_frame(monkeypatch):
    class _AllNormal:
        def __init__(self, **kwargs):
            pass

        def fit(self, X):  # noqa: N803 - sklearn's name
            return self

        def decision_function(self, X):  # noqa: N803
            return np.ones(len(X))

        def predict(self, X):  # noqa: N803
            return np.ones(len(X), dtype=int)

    monkeypatch.setattr("telcoscope.detect.isolation.IsolationForest", _AllNormal)
    result = IsolationForestDetector().detect(_kpi_frame())
    assert result.is_empty()
    assert result.columns == list(DETECTION_SCHEMA)
