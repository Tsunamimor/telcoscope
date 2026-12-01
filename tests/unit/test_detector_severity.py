"""Unit tests for the severity mapping shared by all detectors."""

from __future__ import annotations

import pytest

from telcoscope.detect.isolation import IsolationForestDetector
from telcoscope.detect.statistical import StatisticalDetector


@pytest.mark.parametrize(
    ("detector", "minor", "major", "critical"),
    [
        (StatisticalDetector(), 7.0, 50.0, 300.0),
        (IsolationForestDetector(), 0.030, 0.059, 0.093),
    ],
    ids=["statistical", "isolation_forest"],
)
def test_severity_bands(detector, minor, major, critical):
    """Bands start at their threshold, ignore sign, and fall back to info."""
    below = 1 - 1e-6
    cases = [
        (0.0, "info"),
        (minor * below, "info"),
        (minor, "minor"),
        (major * below, "minor"),
        (major, "major"),
        (critical * below, "major"),
        (critical, "critical"),
        (critical * 10, "critical"),
    ]
    for score, expected in cases:
        assert detector._score_to_severity(score) == expected
        assert detector._score_to_severity(-score) == expected
