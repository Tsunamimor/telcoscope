"""The Streamlit page, run headless against the populated database."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parents[2] / "apps" / "streamlit" / "app.py"


def _first(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchone()


@pytest.fixture
def app():
    return AppTest.from_file(str(APP), default_timeout=60)


def test_page_lists_every_incident(app, conn):
    (total,) = _first(conn, "SELECT count(*) FROM analytics.incidents")
    app.run()
    assert not app.exception
    assert app.subheader[0].value == f"Incidents ({total})"


def test_incident_in_the_url_opens_it(app, conn):
    incident_id, detections = _first(
        conn,
        """
        SELECT i.incident_id::text, i.detection_count
        FROM analytics.incidents i
        WHERE EXISTS (SELECT 1 FROM analytics.rca_hypotheses h
                      WHERE h.incident_id = i.incident_id)
        ORDER BY i.ts_start DESC
        LIMIT 1
        """,
    )
    app.query_params["incident"] = incident_id
    app.run()
    assert not app.exception
    assert any(m.label == "Detections" and m.value == str(detections) for m in app.metric)
    markdown = [m.value for m in app.markdown]
    assert "#### RCA hypotheses" in markdown
    assert any(v.startswith("**#1 ") for v in markdown)
    assert len(app.tabs) == 4


def test_unknown_incident_in_the_url_warns(app):
    app.query_params["incident"] = "not-a-uuid"
    app.run()
    assert not app.exception
    assert app.warning[0].value == "No incident with ID `not-a-uuid`."


def test_filters_narrow_the_list(app, conn):
    (critical,) = _first(
        conn, "SELECT count(*) FROM analytics.incidents WHERE severity = 'critical'"
    )
    app.run()
    app.sidebar.multiselect[0].set_value(["critical"]).run()
    assert not app.exception
    assert app.subheader[0].value == f"Incidents ({critical})"
