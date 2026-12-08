"""Shared setup for narration tests against the database.

Same pattern as ``tests/rca/conftest.py``: probe ``analytics.incidents``
at collection time and skip the DB-dependent tests with a clear reason
when it is missing or empty. ``REQUIRE_DB_TESTS=1`` turns these skips
into failures (see ``tests/conftest.py``).
"""

from __future__ import annotations

import psycopg
import pytest

from telcoscope.config import settings


def _analytics_incidents_available() -> bool:
    """Return True if analytics.incidents has >= 1 row and a narrative column."""
    try:
        with psycopg.connect(settings.postgres_url_libpq) as conn, conn.cursor() as cur:
            cur.execute("SELECT narrative FROM analytics.incidents LIMIT 1")
            return cur.fetchone() is not None
    except Exception:
        return False


_SKIP_REASON = (
    "analytics.incidents not populated, or without its narrative column, in this "
    "database — run `alembic upgrade head && make seed && make detect && "
    "make incidents && make rca` before the narration integration tests"
)

_DB_TEST_NAMES = frozenset(
    {
        # test_narrator_persistence.py
        "test_run_writes_the_narrative_column",
        "test_rerun_without_force_is_a_no_op",
        "test_force_refresh_regenerates",
        "test_narrates_an_incident_without_hypotheses",
        "test_passes_the_top_n_hypotheses_by_rank",
        "test_max_incidents_caps_the_run",
    }
)


def pytest_collection_modifyitems(config, items):
    """Skip DB-driven narration tests when analytics.incidents isn't ready."""
    if _analytics_incidents_available():
        return
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in items:
        if item.name in _DB_TEST_NAMES:
            item.add_marker(skip)
