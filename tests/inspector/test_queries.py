"""The inspector's queries against the populated database (read-only)."""

from __future__ import annotations

from datetime import timedelta
from itertools import pairwise

import polars as pl
import pytest

from telcoscope.inspector import queries as q


def _first(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


@pytest.fixture(scope="module")
def incident(conn):
    """The incident with the most hypotheses, on a cell with an eNB."""
    (incident_id,) = _first(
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
    return q.get_incident(conn, incident_id)


# --- list_incidents -------------------------------------------------------


def test_unfiltered_list_is_every_incident_newest_first(conn):
    (total,) = _first(conn, "SELECT count(*) FROM analytics.incidents")
    rows = q.list_incidents(conn, limit=100_000)
    assert len(rows) == total
    starts = [r["ts_start"] for r in rows]
    assert starts == sorted(starts, reverse=True)


def test_list_rows_carry_the_top_hypothesis(conn, incident):
    [row] = q.list_incidents(conn, cell_id=incident["cell_id"], since=incident["ts_start"],
                             until=incident["ts_end"] + timedelta(hours=1))  # fmt: skip
    top = q.get_hypotheses(conn, incident["incident_id"])[0]
    assert row["incident_id"] == incident["incident_id"]
    assert row["top_rule"] == top["rule_id"]
    assert row["top_confidence"] == pytest.approx(top["confidence"])
    assert row["enb_id"] == incident["enb_id"]


@pytest.mark.parametrize(
    ("filters", "check"),
    [
        ({"severities": ["critical"]}, lambda r: r["severity"] == "critical"),
        ({"kpis": ["erab_drop_rate", "intra_lte_ho_sr"]},
         lambda r: r["dominant_kpi"] in ("erab_drop_rate", "intra_lte_ho_sr")),
        ({"rules": ["rca_004"]}, lambda r: r["top_rule"] == "rca_004"),
        ({"rules": [q.NO_RULE]}, lambda r: r["top_rule"] is None),
    ],
    ids=["severity", "kpi", "rule", "no-rule"],
)  # fmt: skip
def test_list_filters_keep_only_matching_incidents(conn, filters, check):
    rows = q.list_incidents(conn, limit=100_000, **filters)
    assert rows, f"dev data should have incidents for {filters}"
    assert all(check(r) for r in rows)


def test_rule_and_no_rule_together_is_their_union(conn):
    both = q.list_incidents(conn, rules=["rca_004", q.NO_RULE], limit=100_000)
    one = q.list_incidents(conn, rules=["rca_004"], limit=100_000)
    none = q.list_incidents(conn, rules=[q.NO_RULE], limit=100_000)
    assert len(both) == len(one) + len(none)


def test_date_filter_keeps_incidents_that_overlap(conn, incident):
    # A range that starts inside the incident still finds it.
    rows = q.list_incidents(
        conn,
        cell_id=incident["cell_id"],
        since=incident["ts_end"],
        until=incident["ts_end"] + timedelta(hours=1),
    )
    assert incident["incident_id"] in {r["incident_id"] for r in rows}
    assert all(r["ts_end"] >= incident["ts_end"] for r in rows)


def test_filter_options_cover_the_incidents(conn):
    options = q.filter_options(conn)
    first, last = _first(conn, "SELECT min(ts_start), max(ts_end) FROM analytics.incidents")
    assert (options["first_start"], options["last_end"]) == (first, last)
    assert options["rules"] == sorted(options["rules"]) and options["rules"]


# --- get_incident and get_hypotheses ----------------------------------------


def test_incident_joins_cell_enb_and_vendor(incident):
    assert incident["cell_name"] and incident["enb_name"] and incident["vendor_name"]
    assert isinstance(incident["methods"], list)


@pytest.mark.parametrize("bad_id", ["not-a-uuid", "00000000-0000-0000-0000-000000000000"])
def test_unknown_incident_is_none(conn, bad_id):
    assert q.get_incident(conn, bad_id) is None
    # The connection is still usable after a malformed ID.
    assert _first(conn, "SELECT 1") == (1,)


def test_hypotheses_come_best_first(conn, incident):
    hyps = q.get_hypotheses(conn, incident["incident_id"])
    assert [h["hypothesis_rank"] for h in hyps] == list(range(1, len(hyps) + 1))
    assert all(isinstance(h["confidence"], float) for h in hyps)


# --- surroundings -------------------------------------------------------------


def test_kpi_baseline_is_the_detectors_hour_of_week_median(conn, incident):
    """The timeline's baseline groups as the statistical detector does.

    Recomputed with polars' weekday and hour, the detector's own grouping,
    over the cell's whole history, and compared at every hour.
    """
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT ts, {', '.join(f'{k}::double precision AS {k}' for k in q.KPIS)} "
            "FROM dbt_dev_marts.mart_kpi_cell_hourly WHERE cell_id = %s",
            (incident["cell_id"],),
        )
        mart = pl.DataFrame(cur.fetchall(), schema=["ts", *q.KPIS], orient="row")
    keyed = mart.with_columns(
        pl.col("ts").dt.weekday().alias("_dow"), pl.col("ts").dt.hour().alias("_hod")
    )
    medians = keyed.group_by(["_dow", "_hod"]).agg(
        [pl.col(k).median().alias(f"{k}_baseline") for k in q.KPIS]
    )
    expected = keyed.join(medians, on=["_dow", "_hod"]).sort("ts")
    series = q.get_kpi_series(conn, incident["cell_id"], mart["ts"].min(), mart["ts"].max())
    assert len(series) == expected.height > 0
    for got, want in zip(series, expected.iter_rows(named=True), strict=True):
        for k in q.KPIS:
            assert got[f"{k}_baseline"] == pytest.approx(want[f"{k}_baseline"]), (want["ts"], k)


def test_kpi_baseline_matches_the_detectors_stored_median(conn):
    """Where the detector flagged something, its stored median is the baseline.

    CI's database (a week of data) has no statistical detections, so
    there this checks nothing; the test above covers it.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT cell_id, ts, kpi_name, (context->>'baseline_median')::float
            FROM analytics.anomalies
            WHERE method = 'statistical'
            ORDER BY anomaly_uid
            LIMIT 25
            """
        )
        rows = cur.fetchall()
    for cell_id, ts, kpi, median in rows:
        [point] = q.get_kpi_series(conn, cell_id, ts, ts)
        assert point[f"{kpi}_baseline"] == pytest.approx(median), (cell_id, ts, kpi)


def test_kpi_series_spans_the_view_hourly(conn, incident):
    window = q.Window(incident["ts_start"], incident["ts_end"])
    series = q.get_kpi_series(conn, incident["cell_id"], window.view_start, window.view_end)
    times = [r["ts"] for r in series]
    assert times[0] >= window.view_start and times[-1] <= window.view_end
    assert all(b - a == timedelta(hours=1) for a, b in pairwise(times))
    assert set(q.KPIS) <= set(series[0])


def test_detections_cover_the_incidents_count(conn, incident):
    detections = q.get_detections(
        conn, incident["cell_id"], incident["ts_start"], incident["ts_end"]
    )
    non_info = [d for d in detections if d["severity"] != "info"]
    assert len(non_info) == incident["detection_count"]


def test_alarms_are_on_the_enb_and_active_near_the_incident(conn, incident):
    window = q.Window(incident["ts_start"], incident["ts_end"])
    alarms = q.get_alarms(conn, incident["enb_id"], window)
    (expected,) = _first(
        conn,
        """
        SELECT count(*) FROM raw.fm_alarms
        WHERE enb_id = %s AND raised_at <= %s AND coalesce(cleared_at, 'infinity') >= %s
        """,
        (incident["enb_id"], window.ts_end + q.ALARM_MARGIN, window.ts_start - q.ALARM_MARGIN),
    )
    assert len(alarms) == expected


def test_cm_changes_are_on_the_enbs_cells_in_the_day_before(conn, incident):
    window = q.Window(incident["ts_start"], incident["ts_end"])
    changes = q.get_cm_changes(conn, incident["enb_id"], window)
    with conn.cursor() as cur:
        cur.execute("SELECT cell_id FROM dims.dim_cell WHERE enb_id = %s", (incident["enb_id"],))
        cells = {r[0] for r in cur.fetchall()}
    for c in changes:
        assert c["cell_id"] in cells
        assert window.ts_start - q.CM_LOOKBACK <= c["changed_at"] <= window.ts_end


def test_neighbours_are_the_enbs_other_cells(conn, incident):
    window = q.Window(incident["ts_start"], incident["ts_end"])
    neighbours = q.get_neighbours(conn, incident["enb_id"], incident["cell_id"], window)
    (others,) = _first(
        conn,
        "SELECT count(*) FROM dims.dim_cell WHERE enb_id = %s AND cell_id <> %s",
        (incident["enb_id"], incident["cell_id"]),
    )
    assert len(neighbours) == others
    assert all(n["detections"] >= 0 and isinstance(n["kpis"], list) for n in neighbours)
