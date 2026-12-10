"""Isolation Forest anomaly detector.

Multivariate — considers all six KPIs jointly per (cell, hour) row.
Uses scikit-learn's IsolationForest with hyperparameters tuned for
telecoms KPI data (many rows per cell, seasonal, mostly-clean).
"""

from __future__ import annotations

from typing import ClassVar

import numpy as np
import polars as pl
from loguru import logger
from sklearn.ensemble import IsolationForest

from telcoscope.detect.base import DETECTION_SCHEMA, Detector

_FEATURE_COLS = [
    "rrc_conn_setup_sr",
    "erab_setup_sr",
    "erab_drop_rate",
    "intra_lte_ho_sr",
    "dl_user_throughput_kbps",
    "cell_availability_pct",
]


def dominant_kpis(rows: pl.DataFrame, reference: pl.DataFrame) -> pl.Series:
    """Name, per row, the KPI furthest from its median in standard deviations.

    The forest scores a whole row, so this is a guess at which KPI it
    reacted to. Scaling puts kbps and % KPIs on one footing: unscaled,
    throughput won every row (BKL-023). Standard deviation rather than
    MAD: cell_availability_pct sits at 100 so its MAD is 0, and mixing
    scales let erab_setup_sr outrank availability on site outages. A KPI
    with no spread in ``reference`` is never named.
    """
    centre = np.array(reference.select(_FEATURE_COLS).median().row(0), dtype=float)
    spread = np.array(reference.select(_FEATURE_COLS).std().row(0), dtype=float)
    spread = np.where(np.nan_to_num(spread) > 0, spread, np.inf)
    distance = np.abs(rows.select(_FEATURE_COLS).to_numpy().astype(float) - centre) / spread
    return pl.Series("kpi_name", np.array(_FEATURE_COLS)[distance.argmax(axis=1)], dtype=pl.Utf8)


class IsolationForestDetector(Detector):
    """Isolation Forest applied to the KPI marts, one model for all cells."""

    method_name = "isolation_forest"

    # For IF, we invert scores so that positive = more anomalous, matching
    # the statistical detector's convention. sklearn's decision_function
    # returns positive for normal, negative for anomalous — we flip.
    _SEVERITY_THRESHOLDS: ClassVar[dict[str, float]] = {
        "minor": 0.030,
        "major": 0.059,
        "critical": 0.093,
    }

    def __init__(
        self,
        contamination: float = 0.02,
        n_estimators: int = 200,
        random_state: int = 42,
    ) -> None:
        self.contamination = contamination
        self.n_estimators = n_estimators
        self.random_state = random_state

    def detect(self, kpis: pl.DataFrame) -> pl.DataFrame:
        """Fit a global model, then score every point."""
        logger.info("IF detector: preparing features from {} rows", len(kpis))

        # Filter out rows where any feature is null — IF can't handle NaN
        clean = kpis.drop_nulls(subset=_FEATURE_COLS)
        # Cast Decimal -> Float64 so median() and downstream ops behave
        clean = clean.with_columns([pl.col(c).cast(pl.Float64) for c in _FEATURE_COLS])
        logger.info(
            "Dropped {} rows with null KPIs, {} remaining",
            len(kpis) - len(clean),
            len(clean),
        )

        X = clean.select(_FEATURE_COLS).to_numpy()  # noqa: N806

        logger.info(
            "Fitting IsolationForest: n_estimators={}, contamination={}",
            self.n_estimators,
            self.contamination,
        )
        model = IsolationForest(
            n_estimators=self.n_estimators,
            contamination=self.contamination,
            random_state=self.random_state,
            n_jobs=-1,  # use all cores
        )
        model.fit(X)

        # decision_function: positive = normal, negative = anomalous
        # We invert so positive = anomalous, matching statistical convention
        raw_scores = -model.decision_function(X)
        predictions = model.predict(X)  # 1 = normal, -1 = anomalous

        # Filter to only the anomalous predictions
        anomalous_mask = predictions == -1

        if not anomalous_mask.any():
            logger.info("IF detector: no anomalies found")
            return pl.DataFrame(schema=DETECTION_SCHEMA)  # type: ignore[arg-type]

        anomalous = clean.filter(pl.Series(anomalous_mask)).with_columns(
            pl.Series("_score", raw_scores[anomalous_mask]),
        )

        detections = anomalous.with_columns(
            dominant_kpis(anomalous, clean),
            pl.col("_score").alias("score"),
            pl.col("_score")
            .map_elements(
                self._score_to_severity,
                return_dtype=pl.Utf8,
            )
            .alias("severity"),
        )

        # Assemble context — record all six KPI values
        detections = detections.with_columns(
            pl.struct(_FEATURE_COLS).alias("context"),
        )

        result = detections.select(["ts", "cell_id", "kpi_name", "score", "severity", "context"])
        logger.info("IF detector: {} anomalies flagged", len(result))
        return result
