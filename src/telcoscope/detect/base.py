"""Common detector interface and severity mapping.

All detectors implement `detect()` returning a Polars DataFrame with a
consistent schema; a separate `persist()` helper writes to Postgres.
This decoupling means the same detector can be used in batch mode
(evaluate against historical data) or online (append fresh detections
periodically).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar

import polars as pl

DETECTION_SCHEMA = {
    "ts": pl.Datetime(time_zone="UTC"),
    "cell_id": pl.Int64,
    "kpi_name": pl.Utf8,
    "score": pl.Float64,
    "severity": pl.Utf8,
    "context": pl.Object,  # dict, serialised to JSONB on persist
}


class Detector(ABC):
    """Abstract base for all anomaly detectors."""

    #: Method name, persisted to `analytics.anomalies.method`.
    method_name: str = "abstract"

    #: Lower score bound of the "minor", "major" and "critical" bands. Every
    #: subclass must set its own: score scales differ between detectors.
    _SEVERITY_THRESHOLDS: ClassVar[dict[str, float]]

    @abstractmethod
    def detect(self, kpis: pl.DataFrame) -> pl.DataFrame:
        """Run detection over the given KPI data.

        Parameters
        ----------
        kpis
            Polars DataFrame with columns matching
            ``mart_kpi_cell_hourly``. Must include ``ts``, ``cell_id``,
            and at least one KPI column.

        Returns:
        -------
        A DataFrame conforming to :data:`DETECTION_SCHEMA`.
        """
        raise NotImplementedError

    def _score_to_severity(self, score: float) -> str:
        """Map a raw score to a severity band using this detector's thresholds."""
        abs_score = abs(score)
        for severity in ("critical", "major", "minor"):
            if abs_score >= self._SEVERITY_THRESHOLDS[severity]:
                return severity
        return "info"
