"""The synthetic data loader: load order, and COPY's round trip.

``bulk_load`` truncates every raw and dimension table, so it never runs
against a real database here: a fake connection records what it would
do. ``_copy_dataframe`` is checked for real, into a temporary table
that only this connection can see.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import polars as pl
import psycopg
import pytest

from telcoscope.config import settings
from telcoscope.synth import loader


@dataclass
class _Recorder:
    """Stands in for both connection and cursor; records statements."""

    statements: list[str] = field(default_factory=list)
    committed: bool = False

    def __enter__(self) -> _Recorder:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _Recorder:
        return self

    def execute(self, sql: str) -> None:
        self.statements.append(sql)

    def commit(self) -> None:
        self.committed = True


class _Data:
    """A GeneratedData with one row in every table but cm_changes."""

    def __getattr__(self, name: str) -> pl.DataFrame:
        return pl.DataFrame() if name == "cm_changes" else pl.DataFrame({"x": [1]})


def test_bulk_load_truncates_in_reverse_and_loads_in_dependency_order(monkeypatch):
    recorder = _Recorder()
    loaded: list[str] = []
    monkeypatch.setattr(loader.psycopg, "connect", lambda dsn: recorder)
    monkeypatch.setattr(loader, "_copy_dataframe", lambda cur, table, df: loaded.append(table))

    loader.bulk_load(_Data())  # type: ignore[arg-type]

    tables = [table for table, _ in loader.LOAD_ORDER]
    assert recorder.statements == [f"TRUNCATE TABLE {t} CASCADE;" for t in reversed(tables)]
    assert loaded == [t for t in tables if t != "raw.cm_changes"]  # empty: skipped
    assert loaded.index("dims.dim_cell") < loaded.index("raw.pm_measurements")
    assert recorder.committed


def _database_available() -> bool:
    try:
        with psycopg.connect(settings.postgres_url_libpq, connect_timeout=3):
            return True
    except Exception:
        return False


@pytest.mark.skipif(not _database_available(), reason="no database to COPY into")
def test_copy_round_trips_timestamps_nulls_and_text():
    frame = pl.DataFrame(
        {
            "ts": [datetime(2026, 11, 1, 3, tzinfo=UTC), datetime(2026, 11, 1, 4, tzinfo=UTC)],
            "cell_id": [1, 2],
            "value": [1.5, None],
            "note": ['has "quotes", and a comma', None],
        }
    )
    with psycopg.connect(settings.postgres_url_libpq) as conn, conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE loader_probe "
            "(ts timestamptz, cell_id bigint, value double precision, note text)"
        )
        loader._copy_dataframe(cur, "loader_probe", frame)
        cur.execute("SELECT ts, cell_id, value, note FROM loader_probe ORDER BY cell_id")
        rows: list[tuple[Any, ...]] = cur.fetchall()
        conn.rollback()
    assert rows == [
        (datetime(2026, 11, 1, 3, tzinfo=UTC), 1, 1.5, 'has "quotes", and a comma'),
        (datetime(2026, 11, 1, 4, tzinfo=UTC), 2, None, None),
    ]
