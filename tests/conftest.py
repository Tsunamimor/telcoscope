"""Shared pytest fixtures."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest


@pytest.fixture
def sample_incident() -> dict:
    """A minimal incident record suitable for narrator tests."""
    return {
        "anomaly": {
            "kpi_name": "rrc_conn_setup_sr",
            "cell_id": 42,
            "severity": "major",
            "kpi_value": 87.3,
            "baseline": 99.4,
            "ts": datetime(2026, 5, 23, 14, 0, tzinfo=UTC),
        },
        "hypotheses": [
            {
                "rule_id": "rca_001",
                "likely_cause": "S1 transport degradation between eNB and EPC",
                "confidence": 0.85,
                "evidence": ["S1_LINK_DOWN alarm on eNB 7"],
            }
        ],
        "alarms": [{"alarm_type": "S1_LINK_DOWN", "severity": "major", "raised_at": "..."}],
        "cm_changes": [],
        "neighbour_anomalies": [],
        "cell_context": {"archetype": "urban", "enb_id": 7},
    }


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """Report skips as failures when REQUIRE_DB_TESTS=1.

    CI's ``dbt-build`` job sets it, having populated the database.
    """
    report = yield
    required = os.getenv("REQUIRE_DB_TESTS") == "1"
    if required and report.skipped and not hasattr(report, "wasxfail"):
        report.outcome = "failed"
        report.longrepr = f"skipped, but REQUIRE_DB_TESTS=1: {report.longrepr[2]}"
    return report
