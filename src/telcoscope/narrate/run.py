"""Narration pipeline orchestrator — entry point for ``make narrate``.

For each incident in ``analytics.incidents`` without a narrative, loads
its top-N ``analytics.rca_hypotheses`` rows by rank, has
``narrate.llm.narrate`` write one paragraph from them together, and
stores it in ``incidents.narrative``.

Options (env vars):

- ``NARRATE_MODE``: ``mock`` (default), ``live`` or ``local``. Live
  calls the Anthropic API and needs ``ANTHROPIC_API_KEY``. Local calls
  an Ollama server (``OLLAMA_URL``, ``OLLAMA_MODEL``), so nothing leaves
  the machine; the run stops before starting if Ollama isn't running or
  lacks the model. Only this variable turns either on: ``NARRATOR_MODE``
  in ``.env`` does not, so a pipeline run never spends money by
  accident.
- ``NARRATE_MAX_INCIDENTS``: cap on incidents narrated in one run
  (default 0 = unlimited), newest first.
- ``NARRATE_FORCE_REFRESH``: ``1`` narrates every incident again,
  replacing stored narratives (default 0). Needed to replace mock
  narratives with live ones, or after changing ``NARRATE_TOP_N``. Not
  needed after ``make incidents`` or ``make rca``: when either changes
  what the narrator reads, it clears that incident's narrative
  (BKL-020).
- ``NARRATE_TOP_N``: hypotheses per incident given to the narrator
  (default 5, RCA's default).

Safe to re-run: without ``NARRATE_FORCE_REFRESH`` a second run finds
nothing to do. Each narrative is committed as it is written, so an
interrupted run keeps what it finished.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence
from typing import Any

import psycopg
from loguru import logger

from telcoscope.config import settings
from telcoscope.narrate.llm import check_local, narrate
from telcoscope.rca.engine import DEFAULT_TOP_N

_INCIDENT_QUERY = """
    SELECT incident_id, cell_id, ts_start, ts_end, severity,
           detection_count, methods, dominant_kpi
    FROM analytics.incidents
    WHERE (%(force)s OR narrative IS NULL)
      AND (%(ids)s::uuid[] IS NULL OR incident_id = ANY(%(ids)s::uuid[]))
    ORDER BY ts_start DESC, incident_id
    {limit_clause}
"""

_HYPOTHESIS_QUERY = """
    SELECT hypothesis_rank, rule_id, confidence, evidence
    FROM analytics.rca_hypotheses
    WHERE incident_id = %(incident_id)s AND hypothesis_rank <= %(top_n)s
    ORDER BY hypothesis_rank
"""

_UPDATE_SQL = "UPDATE analytics.incidents SET narrative = %s WHERE incident_id = %s"

_INCIDENT_COLUMNS = (
    "incident_id",
    "cell_id",
    "ts_start",
    "ts_end",
    "severity",
    "detection_count",
    "methods",
    "dominant_kpi",
)


def build_incident(row: Sequence[Any], hypotheses: Sequence[Sequence[Any]]) -> dict[str, Any]:
    """The narrator's input: the incident row and its ranked hypotheses."""
    incident = dict(zip(_INCIDENT_COLUMNS, row, strict=True))
    incident["incident_id"] = str(incident["incident_id"])
    incident["methods"] = list(incident["methods"] or [])
    return {
        "incident": incident,
        "hypotheses": [
            {
                "hypothesis_rank": rank,
                "rule_id": rule_id,
                "confidence": float(confidence),
                "evidence": evidence,
            }
            for rank, rule_id, confidence, evidence in hypotheses
        ],
    }


def narrate_incidents(
    conn: psycopg.Connection,
    *,
    mode: str = "mock",
    top_n: int = DEFAULT_TOP_N,
    force: bool = False,
    max_incidents: int = 0,
    incident_ids: Sequence[str] | None = None,
    narrator: Callable[..., str] = narrate,
) -> int:
    """Narrate the incidents in scope and store the text. Returns the count.

    ``incident_ids`` limits the run to those incidents (tests use it to
    leave real rows alone).
    """
    limit_clause = f"LIMIT {int(max_incidents)}" if max_incidents > 0 else ""
    ids = [str(i) for i in incident_ids] if incident_ids is not None else None
    with conn.cursor() as cur:
        cur.execute(_INCIDENT_QUERY.format(limit_clause=limit_clause), {"force": force, "ids": ids})
        rows = cur.fetchall()
    conn.commit()

    logger.info(
        "Narration starting: {} incidents in scope (mode={}, top_n={}, force={}, limit={})",
        len(rows),
        mode,
        top_n,
        force,
        max_incidents or "unlimited",
    )

    written = 0
    for row in rows:
        with conn.cursor() as cur:
            cur.execute(_HYPOTHESIS_QUERY, {"incident_id": row[0], "top_n": top_n})
            incident = build_incident(row, cur.fetchall())
            text = narrator(incident, mode=mode)
            cur.execute(_UPDATE_SQL, (text, row[0]))
        conn.commit()
        written += 1
        if written % 100 == 0:
            logger.info("Progress: {}/{} incidents narrated", written, len(rows))

    logger.info("Narration complete: {} incidents narrated", written)
    return written


def main() -> int:
    """Run the narration pipeline end-to-end. Returns a process exit code."""
    mode = os.getenv("NARRATE_MODE", "mock").strip().lower() or "mock"
    if mode not in ("mock", "live", "local"):
        logger.error("NARRATE_MODE must be 'mock', 'live' or 'local', not {!r}", mode)
        return 2
    if mode == "live" and not settings.anthropic_api_key:
        logger.error("NARRATE_MODE=live needs ANTHROPIC_API_KEY")
        return 2
    if mode == "local":
        problem = check_local()
        if problem:
            logger.error("NARRATE_MODE=local: {}", problem)
            return 2
        logger.info("Local narrator: {} at {}", settings.ollama_model, settings.ollama_url)
    top_n = int(os.getenv("NARRATE_TOP_N", str(DEFAULT_TOP_N)))
    force = os.getenv("NARRATE_FORCE_REFRESH", "0").strip() == "1"
    max_incidents = int(os.getenv("NARRATE_MAX_INCIDENTS", "0"))

    with psycopg.connect(settings.postgres_url_libpq) as conn:
        narrate_incidents(conn, mode=mode, top_n=top_n, force=force, max_incidents=max_incidents)
    return 0


if __name__ == "__main__":
    sys.exit(main())
