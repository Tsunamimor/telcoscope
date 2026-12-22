"""Tests for what happens to stored incidents when they are regrouped."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import psycopg
import pytest
from psycopg.rows import dict_row

from telcoscope.config import settings
from telcoscope.incidents import persistence, run
from telcoscope.incidents.grouper import Incident, group_anomalies
from telcoscope.incidents.persistence import Changes, plan_changes, write_incidents

_T0 = datetime(1970, 1, 1, tzinfo=UTC)
_CELL = -4  # no real cell has a negative id


def _at(hour: float) -> datetime:
    return _T0 + timedelta(hours=hour)


_SCOPE = (_at(0), _at(100))


def _new(start: float, end: float, cell: int = _CELL, severity: str = "minor") -> Incident:
    return Incident(cell, _at(start), _at(end), severity, 1, ("statistical",), None)


def _old(uid, start, end, notified=None, status="open", cell=_CELL):
    return (uid, cell, _at(start), _at(end), status, None if notified is None else _at(notified))


def _plan(existing, incidents):
    return plan_changes(existing, incidents, _SCOPE)


def test_unchanged_incidents_need_nothing():
    assert _plan([_old("a", 1, 2, 50)], [_new(1, 5)]) == Changes()


def test_stale_incident_is_deleted():
    assert _plan([_old("a", 1, 2), _old("b", 9, 9)], [_new(9, 9)]) == Changes(delete=["a"])


@pytest.mark.parametrize(("start", "deleted"), [(-1, 0), (0, 1), (100, 1), (101, 0)])
def test_only_incidents_starting_in_scope_are_deleted(start, deleted):
    assert len(_plan([_old("a", start, start + 1)], []).delete) == deleted


def test_incidents_not_open_are_kept():
    """Neither deleted nor taken over, but their notification still counts."""
    plan = _plan([_old("a", 1, 6, 50, status="closed")], [_new(2, 3)])
    assert plan == Changes(inherit={(_CELL, _at(2)): _at(50)})


@pytest.mark.parametrize(("start", "end"), [(2, 3), (0, 4), (4, 9), (0, 1)])
def test_new_start_takes_over_the_overlapping_incident(start, end):
    plan = _plan([_old("a", 1, 4, 50)], [_new(start, end)] if start != 1 else [])
    key = (_CELL, _at(start))
    assert plan == Changes(move={"a": key}, inherit={key: _at(50)})


@pytest.mark.parametrize("incident", [_new(5, 6), _new(0, 0.5), _new(2, 3, cell=-5)])
def test_no_overlap_means_a_new_incident(incident):
    assert _plan([_old("a", 1, 4, 50)], [incident]) == Changes(delete=["a"])


def test_unnotified_incident_stays_unnotified():
    plan = _plan([_old("a", 1, 4)], [_new(2, 3)])
    assert plan == Changes(move={"a": (_CELL, _at(2))})


def test_split_notifies_neither_part_again():
    """The second part is inside an incident that was already notified."""
    plan = _plan([_old("a", 1, 9, 50)], [_new(7, 9), _new(2, 3)])
    k2, k7 = (_CELL, _at(2)), (_CELL, _at(7))
    assert plan == Changes(move={"a": k2}, inherit={k2: _at(50), k7: _at(50)})


def test_split_that_keeps_its_start():
    plan = _plan([_old("a", 1, 9, 50)], [_new(1, 3), _new(7, 9)])
    assert plan == Changes(inherit={(_CELL, _at(7)): _at(50)})


def test_merge_keeps_the_notified_incident():
    existing = [_old("a", 1, 2), _old("b", 4, 5, 60), _old("c", 7, 8, 50)]
    plan = _plan(existing, [_new(0, 9)])
    key = (_CELL, _at(0))
    assert plan == Changes(move={"b": key}, inherit={key: _at(50)}, delete=["a", "c"])


def test_kept_incident_is_not_taken_over():
    plan = _plan([_old("a", 1, 9), _old("b", 8, 9)], [_new(1, 3), _new(7, 9)])
    assert plan == Changes(move={"b": (_CELL, _at(7))})


@pytest.fixture
def conn(monkeypatch):
    """A connection that ``write_incidents`` shares and whose work is undone.

    Incidents of other cells are outside the scope (1970), so they aren't touched.
    """
    try:
        c = psycopg.connect(settings.postgres_url.replace("+psycopg", ""))
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    if c.execute("SELECT to_regclass('analytics.incidents')").fetchone()[0] is None:
        c.close()
        pytest.skip("analytics.incidents not migrated: run `alembic upgrade head`")

    class Shared:
        def __enter__(self):
            return c

        def __exit__(self, *args):
            pass  # no commit

    monkeypatch.setattr(persistence.psycopg, "connect", lambda *a, **k: Shared())
    yield c
    c.rollback()
    c.close()


def _rows(conn):
    return conn.execute(
        """
        SELECT incident_id, ts_start, ts_end, severity, notified_at
        FROM analytics.incidents WHERE cell_id = %s ORDER BY ts_start
        """,
        (_CELL,),
    ).fetchall()


def _store(conn, *spans):
    write_incidents([_new(*s) for s in spans])
    conn.execute(
        "UPDATE analytics.incidents SET notified_at = %s WHERE cell_id = %s", (_at(50), _CELL)
    )
    return _rows(conn)


def test_write_moves_inherits_and_deletes(conn):
    moved, split, _ = _store(conn, (1, 4), (10, 20), (30, 31))

    incidents = [_new(2, 3, severity="major"), _new(10, 11), _new(18, 20), _new(60, 61)]
    assert write_incidents(incidents, _SCOPE) == 4

    rows = _rows(conn)
    assert [(r[1], r[2], r[3], r[4]) for r in rows] == [
        (_at(2), _at(3), "major", _at(50)),
        (_at(10), _at(11), "minor", _at(50)),
        (_at(18), _at(20), "minor", _at(50)),
        (_at(60), _at(61), "minor", None),  # genuinely new
    ]
    assert [r[0] for r in rows[:2]] == [moved[0], split[0]]
    assert len({r[0] for r in rows}) == 4

    assert write_incidents(incidents, _SCOPE) == 4
    assert _rows(conn) == rows


def test_write_outside_scope_or_without_one_deletes_nothing(conn):
    before = _store(conn, (1, 4), (10, 20))
    write_incidents([_new(60, 61)])
    write_incidents([_new(60, 61)], (_at(21), _at(100)))
    assert _rows(conn)[:2] == before
    assert write_incidents([], _SCOPE) == 0
    assert len(_rows(conn)) == 3


def test_deleting_an_incident_deletes_its_hypotheses(conn):
    (row,) = _store(conn, (1, 4))
    conn.execute(
        """
        INSERT INTO analytics.rca_hypotheses
            (incident_id, hypothesis_rank, rule_id, confidence, evidence)
        VALUES (%s, 1, 'r', 0.5, '{}')
        """,
        (row[0],),
    )
    write_incidents([_new(60, 61)], _SCOPE)
    (left,) = conn.execute(
        "SELECT count(*) FROM analytics.rca_hypotheses WHERE incident_id = %s", (row[0],)
    ).fetchone()
    assert left == 0


@pytest.mark.parametrize(
    ("scored", "scope"),
    [
        ({"ts_min": _at(0), "ts_max": _at(9)}, (_at(0), _at(9))),
        ({"ts_min": None, "ts_max": None}, None),  # empty mart
    ],
)
def test_run_passes_the_scored_range(monkeypatch, scored, scope):
    cur = MagicMock()
    cur.fetchall.return_value = []
    cur.fetchone.return_value = scored
    connect = MagicMock()
    connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cur
    monkeypatch.setattr(run, "psycopg", MagicMock(connect=connect))
    monkeypatch.setattr(run, "notify_unnotified", MagicMock())
    write = MagicMock(return_value=0)
    monkeypatch.setattr(run, "write_incidents", write)
    assert run.main() == 0
    write.assert_called_once_with([], scope)


def test_query_gives_the_grouper_scores(conn):
    """Two detections that tie on everything but |score|. Without the score,
    the name would pick erab_setup_sr."""
    for kpi, score in [("erab_setup_sr", -22.7), ("rrc_conn_setup_sr", -114.8)]:
        conn.execute(
            """
            INSERT INTO analytics.anomalies
                (ts, cell_id, kpi_name, method, score, severity, detected_at)
            VALUES (%s, %s, %s, 'statistical', %s, 'major', NOW())
            """,
            (_at(1), _CELL, kpi, score),
        )
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(run._QUERY_ANOMALIES)
        rows = [r for r in cur.fetchall() if r["cell_id"] == _CELL]
    [incident] = group_anomalies(rows)
    assert incident.dominant_kpi == "rrc_conn_setup_sr"
    assert incident.tied_kpis == ("rrc_conn_setup_sr", "erab_setup_sr")


def test_hypothesis_survives_a_move(conn):
    """A moved incident keeps its id, so its hypotheses stay until RCA reruns."""
    (row,) = _store(conn, (1, 4))
    conn.execute(
        """
        INSERT INTO analytics.rca_hypotheses
            (incident_id, hypothesis_rank, rule_id, confidence, evidence)
        VALUES (%s, 1, 'r', 0.5, '{}')
        """,
        (row[0],),
    )
    write_incidents([_new(2, 3)], _SCOPE)
    assert [r[0] for r in _rows(conn)] == [row[0]]
    (left,) = conn.execute(
        "SELECT count(*) FROM analytics.rca_hypotheses WHERE incident_id = %s", (row[0],)
    ).fetchone()
    assert left == 1


# --- narrative invalidation (BKL-020) ----------------------------------------


def _narratives(conn):
    return conn.execute(
        "SELECT narrative FROM analytics.incidents WHERE cell_id = %s ORDER BY ts_start",
        (_CELL,),
    ).fetchall()


def _narrated(conn, *incidents):
    write_incidents(list(incidents))
    conn.execute(
        "UPDATE analytics.incidents SET narrative = 'old text' WHERE cell_id = %s", (_CELL,)
    )


def test_unchanged_update_keeps_the_narrative(conn):
    """Every `make incidents` upserts every incident; the same values are no change."""
    incident = _new(1, 4)
    _narrated(conn, incident)
    write_incidents([incident], _SCOPE)
    assert _narratives(conn) == [("old text",)]


@pytest.mark.parametrize(
    "change",
    [
        {"ts_end": _at(5)},
        {"severity": "major"},
        {"detection_count": 2},
        {"methods": ("isolation_forest", "statistical")},
        {"dominant_kpi": "erab_setup_sr"},
    ],
    ids=lambda c: next(iter(c)),
)
def test_update_that_changes_what_the_narrator_reads_clears_it(conn, change):
    incident = _new(1, 4)
    _narrated(conn, incident)
    write_incidents([replace(incident, **change)], _SCOPE)
    assert _narratives(conn) == [(None,)]


def test_moved_incident_loses_its_narrative(conn):
    """The narrative gives the start time, which a move changes."""
    _narrated(conn, _new(1, 4))
    write_incidents([_new(2, 3)], _SCOPE)
    assert _narratives(conn) == [(None,)]
