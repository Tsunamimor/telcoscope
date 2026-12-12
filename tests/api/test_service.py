"""API behaviour that needs no database: probes, validation, errors, schema."""

from __future__ import annotations

import psycopg
import pytest

from apps.api.main import app, get_conn
from telcoscope import __version__

INCIDENT = "c297e1a9-b904-49d2-950d-c7d82690ba47"


class _NoQueries:
    """Stands in for the connection: any query is a test failure."""

    def __getattr__(self, name):
        raise AssertionError(f"the request should not reach the database ({name})")


def _no_db():
    yield _NoQueries()


def _db_down():
    raise psycopg.OperationalError("connection refused")
    yield  # pragma: no cover - makes this a generator, like get_conn


@pytest.fixture
def offline(client):
    app.dependency_overrides[get_conn] = _no_db
    return client


@pytest.fixture
def db_down(client):
    app.dependency_overrides[get_conn] = _db_down
    return client


def test_health_does_not_touch_the_database(db_down):
    response = db_down.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_version(offline):
    assert offline.get("/version").json() == {"version": __version__}


@pytest.mark.parametrize(
    "path",
    ["/ready", "/incidents", f"/incidents/{INCIDENT}", f"/incidents/{INCIDENT}/kpis", "/anomalies"],
)
def test_unreachable_database_is_a_503(db_down, path):
    response = db_down.get(path)
    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}


@pytest.mark.parametrize(
    "path",
    [
        "/incidents/not-a-uuid",
        "/incidents/42/alarms",
        "/incidents?limit=0",
        "/incidents?limit=1001",
        "/incidents?offset=-1",
        "/incidents?severity=info",
        "/incidents?kpi=not_a_kpi",
        "/incidents?since=yesterday",
        "/anomalies?method=zscore",
        "/anomalies?severity=bogus",
        "/anomalies?cell_id=abc",
    ],
)
def test_bad_parameters_are_a_422_before_any_query(offline, path):
    assert offline.get(path).status_code == 422


def test_openapi_schema_lists_every_endpoint(offline):
    paths = offline.get("/openapi.json").json()["paths"]
    assert set(paths) == {
        "/health",
        "/ready",
        "/version",
        "/incidents",
        "/incidents/{incident_id}",
        "/incidents/{incident_id}/detections",
        "/incidents/{incident_id}/alarms",
        "/incidents/{incident_id}/cm-changes",
        "/incidents/{incident_id}/kpis",
        "/anomalies",
    }
    assert all(set(ops) == {"get"} for ops in paths.values())  # read-only
