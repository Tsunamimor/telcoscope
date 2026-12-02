"""Unit tests for the statistical detector. No database."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import polars as pl
import pytest

from telcoscope.detect.statistical import StatisticalDetector

_START = datetime(2026, 7, 27, tzinfo=UTC)
_AVAILABILITY = "cell_availability_pct"


def _weeks(kpi: str, values: list, cell_id: int = 1, hour: int = 0) -> pl.DataFrame:
    """One value per week at the same hour of the week."""
    ts = [_START + timedelta(weeks=i, hours=hour) for i in range(len(values))]
    return pl.DataFrame({"ts": ts, "cell_id": [cell_id] * len(values), kpi: values})


def _detect(kpis: pl.DataFrame, *names: str) -> list[dict]:
    return StatisticalDetector(kpis=list(names)).detect(kpis).to_dicts()


@pytest.mark.parametrize(
    ("drop", "severity"),
    [
        (0.0, None),
        (1.0, None),
        (1.05, "info"),
        (2.0, "info"),
        (2.1, "minor"),
        (14.8, "minor"),
        (14.9, "major"),
        (88.9, "major"),
        (89.0, "critical"),
        (100.0, "critical"),
    ],
)
def test_availability_drop_severity(drop, severity):
    kpis = _weeks(_AVAILABILITY, [100.0, 100.0, 100.0 - drop, 100.0, 100.0])
    found = _detect(kpis, _AVAILABILITY)
    assert [d["severity"] for d in found] == ([] if severity is None else [severity])


def test_zero_mad_detection_row():
    (row,) = _detect(_weeks(_AVAILABILITY, [100.0, 100.0, 60.0, 100.0]), _AVAILABILITY)
    assert row["ts"] == _START + timedelta(weeks=2)
    assert row["cell_id"] == 1
    assert row["kpi_name"] == _AVAILABILITY
    assert row["score"] == pytest.approx(-0.6745 * 40 / 0.2)
    assert row["context"] == {
        "baseline_median": 100.0,
        "baseline_mad": 0.0,
        "baseline_spread": 0.2,
        "observed_value": 60.0,
    }


@pytest.mark.parametrize("values", [(90.0, 90.0, 90.0), (90.0, 90.001, 89.999)])
@pytest.mark.parametrize(
    ("kpi", "spread"),
    [
        ("rrc_conn_setup_sr", 0.25),
        ("erab_setup_sr", 0.2),
        ("erab_drop_rate", 0.03),
        ("intra_lte_ho_sr", 0.07),
        ("dl_user_throughput_kbps", 0.9),  # 1% of the median
        (_AVAILABILITY, 0.2),
    ],
)
def test_minimum_spread(kpi, spread, values):
    """It applies to a zero MAD and to a small one."""
    (row,) = _detect(_weeks(kpi, [*values, 90.0, 90.0 - 10 * spread]), kpi)
    assert row["score"] == pytest.approx(-6.745)
    assert row["severity"] == "info"
    assert row["context"]["baseline_spread"] == pytest.approx(spread)
    (row,) = _detect(_weeks(kpi, [*values, 90.0, 90.0 - 10.5 * spread]), kpi)
    assert row["severity"] == "minor"
    assert _detect(_weeks(kpi, [*values, 90.0, 90.0 - 5 * spread]), kpi) == []


def test_throughput_minimum_scales_with_each_baseline():
    kpi = "dl_user_throughput_kbps"
    kpis = pl.concat([_weeks(kpi, [9e4] * 4 + [8e4]), _weeks(kpi, [50.0] * 4 + [40.0], cell_id=2)])
    spreads = {d["cell_id"]: d["context"]["baseline_spread"] for d in _detect(kpis, kpi)}
    assert spreads == {1: pytest.approx(900.0), 2: pytest.approx(0.5)}


def test_unlisted_kpi_has_no_minimum():
    assert _detect(_weeks("other", [90.0, 90.0, 1.0, 90.0]), "other") == []


@pytest.mark.parametrize("kpi", [_AVAILABILITY, "erab_drop_rate", "dl_user_throughput_kbps"])
def test_larger_mad_is_kept(kpi):
    (row,) = _detect(_weeks(kpi, [90.0, 92.0, 88.0, 90.0, 10.0]), kpi)
    assert row["context"]["baseline_mad"] == pytest.approx(2.0)
    assert row["context"]["baseline_spread"] == pytest.approx(2.0)
    assert row["score"] == pytest.approx(-0.6745 * 80 / 2)


def test_baselines_are_per_cell_and_hour_of_week():
    kpis = pl.concat(
        [
            _weeks(_AVAILABILITY, [100.0, 100.0, 80.0, 100.0]),
            _weeks(_AVAILABILITY, [80.0] * 4, cell_id=2),
            _weeks(_AVAILABILITY, [70.0] * 4, hour=1),
            _weeks(_AVAILABILITY, [60.0] * 4, hour=24),
        ]
    )
    assert [(d["ts"], d["cell_id"]) for d in _detect(kpis, _AVAILABILITY)] == [
        (_START + timedelta(weeks=2), 1)
    ]


def test_decimal_availability_mixes_with_float_kpis():
    """The mart's availability is Decimal; detections must concat and serialise."""
    kpis = _weeks(_AVAILABILITY, [Decimal(v) for v in ("100", "100", "50", "100")])
    kpis = kpis.with_columns(pl.Series("erab_drop_rate", [0.5, 0.5, 20.0, 0.5]))
    assert kpis.schema[_AVAILABILITY].is_decimal()
    found = _detect(kpis, "erab_drop_rate", _AVAILABILITY)
    assert {d["kpi_name"] for d in found} == {"erab_drop_rate", _AVAILABILITY}
    for row in found:
        json.dumps(row["context"])


def test_nulls_and_single_week_groups():
    assert _detect(_weeks(_AVAILABILITY, [50.0]), _AVAILABILITY) == []
    kpi = "rrc_conn_setup_sr"
    assert _detect(_weeks(kpi, [None] * 4), kpi) == []
    (row,) = _detect(_weeks(kpi, [90.0, None, 90.0, 50.0, 90.0]), kpi)
    assert row["ts"] == _START + timedelta(weeks=3)
