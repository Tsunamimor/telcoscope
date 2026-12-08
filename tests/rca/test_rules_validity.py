"""Every KPI name in rules.yaml must be a real mart_kpi_cell_hourly column.

``kpis_affected`` is a filter in the engine, so a misspelt name (as
rca_003 once had ``dl_user_throughput``) silently stops a rule firing.
The columns come from the dbt model's select list, so this runs without
a database; a second check reads the live table when there is one.
"""

from __future__ import annotations

import re
from pathlib import Path

import psycopg
import pytest
import yaml

from telcoscope.config import settings
from telcoscope.rca.engine import DEFAULT_RULES_PATH

_MART_SQL = (
    Path(__file__).resolve().parents[2] / "dbt" / "models" / "marts" / "mart_kpi_cell_hourly.sql"
)
_KEYS = {"ts", "cell_id"}


def _mart_columns() -> set[str]:
    """The columns the model selects: ts, cell_id and each ``as <alias>``."""
    sql = _MART_SQL.read_text(encoding="utf-8")
    return _KEYS | set(re.findall(r"\bas\s+([a-z_][a-z0-9_]*)\s*,?\s*$", sql, re.M | re.I))


def _rules() -> list[dict]:
    return yaml.safe_load(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))["rules"]


def _named_kpis() -> list[tuple[str, str]]:
    """(rule id, KPI) for every kpis_affected entry and kpi_pattern trigger."""
    named = []
    for rule in _rules():
        named += [(rule["id"], kpi) for kpi in rule.get("kpis_affected") or []]
        named += [(rule["id"], t["kpi"]) for t in rule["triggers"] if t.get("kpi")]
    return named


def test_mart_columns_parse_to_the_six_kpis():
    """Guards the parser: if the model changes shape, this fails first."""
    assert _mart_columns() - _KEYS == {
        "rrc_conn_setup_sr",
        "erab_setup_sr",
        "erab_drop_rate",
        "intra_lte_ho_sr",
        "dl_user_throughput_kbps",
        "cell_availability_pct",
    }


@pytest.mark.parametrize(("rule_id", "kpi"), _named_kpis())
def test_rule_kpi_is_a_mart_column(rule_id, kpi):
    assert kpi in _mart_columns() - _KEYS, f"{rule_id}: {kpi!r} is not a KPI column"


def test_every_rule_names_its_kpis():
    """An empty kpis_affected switches the filter off: none ships empty."""
    assert all(rule.get("kpis_affected") for rule in _rules())


def test_kpis_affected_match_the_telecom_audit():
    """BKL-022 audit: which KPIs each cause can explain."""
    affected = {rule["id"]: set(rule["kpis_affected"]) for rule in _rules()}
    assert affected == {
        "rca_001": {"rrc_conn_setup_sr", "erab_setup_sr", "cell_availability_pct"},
        "rca_002": {"cell_availability_pct", "erab_drop_rate"},
        "rca_003": _mart_columns() - _KEYS,
        "rca_004": {"cell_availability_pct", "rrc_conn_setup_sr", "erab_setup_sr"},
        "rca_005": {"intra_lte_ho_sr"},
    }


def test_rule_kpis_exist_in_the_database():
    dsn = settings.postgres_url.replace("+psycopg", "")
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            rows = conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'dbt_dev_marts' AND table_name = 'mart_kpi_cell_hourly'
                """
            ).fetchall()
    except psycopg.OperationalError:
        pytest.skip("no database")
    if not rows:
        pytest.skip("mart_kpi_cell_hourly not built — run `make dbt` first")
    columns = {r[0] for r in rows}
    assert {kpi for _, kpi in _named_kpis()} <= columns
