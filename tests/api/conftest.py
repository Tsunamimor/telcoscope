"""Shared setup for the HTTP API tests.

``test_endpoints.py`` reads the populated database, so it skips with a
clear reason when ``analytics.incidents`` is missing or empty, and
``REQUIRE_DB_TESTS=1`` turns those skips into failures (see
``tests/conftest.py``). ``test_service.py`` replaces the database
connection and always runs.
"""

from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient

from apps.api.main import app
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
    "make incidents && make rca` before the API tests"
)


def pytest_collection_modifyitems(config, items):
    """Skip the DB-driven API tests when analytics.incidents isn't ready."""
    if _analytics_incidents_available():
        return
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in items:
        if item.path.parent.name == "api" and item.path.name == "test_endpoints.py":
            item.add_marker(skip)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
