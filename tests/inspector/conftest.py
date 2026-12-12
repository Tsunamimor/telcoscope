"""Shared setup for the incident inspector tests.

Same pattern as ``tests/narrate/conftest.py``: the query and page tests
read the populated database, so they skip with a clear reason when
``analytics.incidents`` is missing or empty, and ``REQUIRE_DB_TESTS=1``
turns those skips into failures (see ``tests/conftest.py``). The view
tests need no database and always run.
"""

from __future__ import annotations

import psycopg
import pytest

from telcoscope.config import settings


def _analytics_incidents_available() -> bool:
    """Return True if analytics.incidents has >= 1 row."""
    try:
        with psycopg.connect(settings.postgres_url_libpq) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM analytics.incidents LIMIT 1")
            return cur.fetchone() is not None
    except Exception:
        return False


_SKIP_REASON = (
    "analytics.incidents not populated in this database — run "
    "`alembic upgrade head && make seed && make dbt && make detect && "
    "make incidents && make rca` before the inspector tests"
)

_DB_MODULES = frozenset({"test_queries.py", "test_app.py"})


def pytest_collection_modifyitems(config, items):
    """Skip the DB-driven inspector tests when analytics.incidents isn't ready."""
    if _analytics_incidents_available():
        return
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in items:
        if item.path.parent.name == "inspector" and item.path.name in _DB_MODULES:
            item.add_marker(skip)


@pytest.fixture(scope="module")
def conn():
    with psycopg.connect(settings.postgres_url_libpq) as connection:
        yield connection
