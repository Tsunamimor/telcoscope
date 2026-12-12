"""The API against the populated database (read-only)."""

from __future__ import annotations

from datetime import datetime, timedelta

import psycopg
import pytest

from apps.api.main import get_conn
from telcoscope.config import settings


@pytest.fixture(scope="module")
def conn():
    with psycopg.connect(settings.postgres_url_libpq) as connection:
        yield connection


def _one(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


@pytest.fixture(scope="module")
def incident_id(conn):
    """The incident with the most hypotheses, on a cell with an eNB."""
    (incident_id,) = _one(
        conn,
        """
        SELECT h.incident_id::text
        FROM analytics.rca_hypotheses h
        JOIN analytics.incidents i USING (incident_id)
        JOIN dims.dim_cell c ON c.cell_id = i.cell_id
        GROUP BY h.incident_id
        ORDER BY count(*) DESC, h.incident_id
        LIMIT 1
        """,
    )
    return incident_id


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


# --- service ------------------------------------------------------------------


def test_ready_when_the_database_answers(client):
    assert client.get("/ready").json() == {"status": "ready"}


# --- incident list ------------------------------------------------------------


def test_incidents_page_through_every_incident_newest_first(client, conn):
    (total,) = _one(conn, "SELECT count(*) FROM analytics.incidents")
    seen, offset = [], 0
    while offset is not None:
        page = client.get("/incidents", params={"limit": 1000, "offset": offset}).json()
        seen += page["items"]
        offset = page["next_offset"]
    assert len(seen) == total
    assert len({i["incident_id"] for i in seen}) == total
    starts = [_ts(i["ts_start"]) for i in seen]
    assert starts == sorted(starts, reverse=True)


def test_incident_pages_do_not_overlap(client):
    first = client.get("/incidents", params={"limit": 5}).json()
    second = client.get("/incidents", params={"limit": 5, "offset": 5}).json()
    assert first["next_offset"] == 5
    ids = [i["incident_id"] for i in first["items"] + second["items"]]
    assert len(set(ids)) == 10


@pytest.mark.parametrize(
    ("params", "check"),
    [
        ([("severity", "critical"), ("severity", "major")],
         lambda i: i["severity"] in ("critical", "major")),
        ([("kpi", "erab_drop_rate"), ("kpi", "intra_lte_ho_sr")],
         lambda i: i["dominant_kpi"] in ("erab_drop_rate", "intra_lte_ho_sr")),
        ([("rule", "rca_004")], lambda i: i["top_rule"] == "rca_004"),
        ([("rule", "none")], lambda i: i["top_rule"] is None),
    ],
    ids=["severities", "kpi", "rule", "no-rule"],
)  # fmt: skip
def test_incident_filters(client, params, check):
    items = client.get("/incidents", params=[*params, ("limit", 1000)]).json()["items"]
    assert items, f"dev data should have incidents for {params}"
    assert all(check(i) for i in items)


def test_incident_cell_and_date_filters(client, conn, incident_id):
    cell_id, ts_start, ts_end = _one(
        conn,
        "SELECT cell_id, ts_start, ts_end FROM analytics.incidents WHERE incident_id = %s",
        (incident_id,),
    )
    params = {
        "cell_id": cell_id,
        "since": ts_start.isoformat(),
        "until": (ts_end + timedelta(hours=1)).isoformat(),
    }
    items = client.get("/incidents", params=params).json()["items"]
    assert incident_id in {i["incident_id"] for i in items}
    assert all(i["cell_id"] == cell_id for i in items)


# --- one incident -------------------------------------------------------------


def test_incident_detail_carries_its_hypotheses_in_rank_order(client, conn, incident_id):
    body = client.get(f"/incidents/{incident_id}").json()
    (count,) = _one(
        conn, "SELECT count(*) FROM analytics.rca_hypotheses WHERE incident_id = %s", (incident_id,)
    )
    assert body["incident_id"] == incident_id
    assert body["cell_name"] and body["enb_name"]
    ranks = [h["rank"] for h in body["hypotheses"]]
    assert ranks == list(range(1, count + 1))
    top = body["hypotheses"][0]
    assert top["name"] and top["likely_cause"] and top["evidence_summary"]
    assert top["lead"] in ("Most likely cause", "Likely cause", "Possible cause")


def test_confidence_tiers_follow_the_narrator(client, incident_id):
    for h in client.get(f"/incidents/{incident_id}").json()["hypotheses"]:
        expected = (
            "confident"
            if h["confidence"] >= 0.6
            else "likely"
            if h["confidence"] >= 0.3
            else "uncertain"
        )
        assert h["confidence_tier"] == expected


def test_unknown_incident_is_a_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    for path in ("", "/detections", "/alarms", "/cm-changes", "/kpis"):
        response = client.get(f"/incidents/{missing}{path}")
        assert response.status_code == 404, path
        assert response.json() == {"detail": f"No incident {missing}"}


def test_incident_detections_match_its_count(client, conn, incident_id):
    (count,) = _one(
        conn,
        "SELECT detection_count FROM analytics.incidents WHERE incident_id = %s",
        (incident_id,),
    )
    detections = client.get(f"/incidents/{incident_id}/detections").json()
    assert sum(d["severity"] != "info" for d in detections) == count
    assert all(d["anomaly_uid"] and d["cell_id"] for d in detections)


def test_incident_surroundings_are_lists(client, incident_id):
    alarms = client.get(f"/incidents/{incident_id}/alarms").json()
    changes = client.get(f"/incidents/{incident_id}/cm-changes").json()
    assert isinstance(alarms, list) and isinstance(changes, list)
    for a in alarms:
        assert {"alarm_uid", "raised_at", "alarm_type", "severity"} <= set(a)
    for c in changes:
        assert {"change_uid", "changed_at", "parameter", "new_value"} <= set(c)


def test_incident_kpis_span_the_context_window(client, conn, incident_id):
    ts_start, ts_end = _one(
        conn,
        "SELECT ts_start, ts_end FROM analytics.incidents WHERE incident_id = %s",
        (incident_id,),
    )
    points = client.get(f"/incidents/{incident_id}/kpis").json()
    assert points
    assert _ts(points[0]["ts"]) >= ts_start - timedelta(hours=24)
    assert _ts(points[-1]["ts"]) <= ts_end + timedelta(hours=12)
    assert set(points[0]["values"]) == set(points[0]["baselines"])
    assert len(points[0]["values"]) == 6


# --- anomalies ----------------------------------------------------------------


def test_anomalies_filters_and_order(client):
    # Filter on a severity the data has, so this holds on CI's small dataset.
    [first] = client.get("/anomalies", params={"method": "isolation_forest", "limit": 1}).json()[
        "items"
    ]
    params = [("method", "isolation_forest"), ("severity", first["severity"]), ("limit", 50)]
    items = client.get("/anomalies", params=params).json()["items"]
    assert first["anomaly_uid"] in {a["anomaly_uid"] for a in items}
    assert all(
        a["method"] == "isolation_forest" and a["severity"] == first["severity"] for a in items
    )
    times = [_ts(a["ts"]) for a in items]
    assert times == sorted(times, reverse=True)


def test_anomalies_time_range_is_half_open(client):
    newest = client.get("/anomalies", params={"limit": 1}).json()["items"][0]
    ts = newest["ts"]
    included = client.get("/anomalies", params={"since": ts, "limit": 1000}).json()["items"]
    excluded = client.get("/anomalies", params={"until": ts, "limit": 1000}).json()["items"]
    assert newest["anomaly_uid"] in {a["anomaly_uid"] for a in included}
    assert all(_ts(a["ts"]) < _ts(ts) for a in excluded)


def test_api_connections_refuse_writes():
    """The API's connection is read-only, so no endpoint can change data."""
    connections = get_conn()
    api_conn = next(connections)
    try:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            api_conn.execute("UPDATE analytics.incidents SET status = status WHERE false")
    finally:
        connections.close()
