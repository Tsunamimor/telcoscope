# telcoscope — Backlog

> **This is the living backlog.** Items that aren't blocking current work
> but shouldn't be lost. Updated as items are added, worked, or dropped.
> See end for maintenance protocol.

---

## Status

| Field | Value |
|---|---|
| **Version** | v0.5 |
| **Last updated** | 2026-12-01 |
| **Current week** | 5 — Day 2 complete (DEC-006 RCA engine shipped end-to-end on `wk5/day2-rca-engine`, 28 hypotheses firing across 4 rules on real data) |

---

## 1. Open items

### BKL-005 — Highlight dual-method confirmed incidents in Grafana

**Opened:** 2026-10-21 (Week 4 Day 3)
**Priority:** Low — dashboard polish
**Area:** `grafana/dashboards/incidents_ops.json`

**Context.** When an incident has `methods = {statistical, isolation_forest}`
both detectors agreed, which is a stronger signal than either alone
(see HLD §10.2 and DEC-003). The current incident table doesn't visually
distinguish single-method from dual-method incidents, so operators lose
that confidence signal when triaging. A field override on the `methods`
column — different cell colour when both detectors are present — would
make dual-confirmed incidents jump out at a glance.

**Actions when picked up:**
- On the "Incident table (last 50)" panel, add a field override on
  `methods` column.
- Cell type: coloured background; value mapping or regex match for
  rows containing both `statistical` AND `isolation_forest`.
- Pick a colour distinct from the severity palette so the two signals
  (severity × confidence) read independently.
- Add a one-line note in the panel description: "Methods coloured when
  both detectors fired on the same incident".
- Mirror on the "Incident timeline" if it shows per-incident bars.

---

### BKL-008 — Synth generator should inject correlated RCA scenarios

**Opened:** 2026-11-27 (Week 5 Day 2 close)
**Priority:** Medium — gates meaningful RCA precision/recall evaluation
**Area:** `src/telcoscope/synth/generator.py`, `src/telcoscope/synth/anomalies.py`, `src/telcoscope/rca/rules.yaml`

**Context.** The synth generator today injects anomalies, FM alarms,
and CM changes independently of each other. Result: when the Week 5
Day 2 RCA engine runs across all 7077 incidents, only 28 (0.4%)
produce any hypothesis — rca_003 (10), rca_004 (7), rca_001 (6),
rca_005 (5). In real operator data, RCA fires on 60–80% of incidents
because alarms / CM / KPI behaviour are causally linked to service
degradation. Without that linkage in synth, the RCA engine's
precision/recall is unmeasurable — we can't tell a true-positive
hypothesis from a chance correlation.

Also surfaced during diagnosis: hardware-fault rule `rca_002` has
**zero matches** because the synth vocabulary is `TEMPERATURE_HIGH`
and `VSWR_MINOR`, not the `BOARD_*` / `RRU_*` / `RU_*` prefixes the
rule regex expects. Similarly FM alarm total (436) is ~7× lower than
HLD §7 claims ("~100/day for 100 cells" = ~3000 expected), and CM
changes stop ~1 day before the latest incident (42 total, latest
`2026-08-24`).

**Actions when picked up:**
- Extend the generator with three scenario classes, each labelled in
  `synth_truth` so detector AND RCA precision/recall can both be
  measured against ground truth:
  - **Transport-fault scenario** — inject an `S1_LINK_DOWN` /
    `S1_FAILURE` alarm at major+ severity, then a correlated
    accessibility drop (RRC/ERAB setup SR) on the same eNB cluster
    within 2–15 minutes.
  - **Hardware-fault scenario** — inject a `BOARD_FAULT` /
    `RRU_FAILURE` / `RU_TEMPERATURE` alarm at minor+ severity, then
    an availability drop on the single affected cell within ~0 min.
  - **Config-regression scenario** — inject a CM change on a
    parameter known to affect a specific KPI, then a KPI drop on
    the same cell within 60 minutes.
- Widen hardware alarm vocabulary (`BOARD_*`, `RRU_*`, `RU_*`) so
  `rca_002` has matching inputs.
- Raise FM alarm volume closer to the HLD §7 target (~100/day/100
  cells).
- Extend CM change generation to cover the full synthetic window.
- Target: after regeneration, RCA engine fires on >= 30% of
  non-info incidents, and `mart_detector_evaluation` gains an RCA
  equivalent (`mart_rca_evaluation`) comparing the ranked
  hypotheses against the injected scenario labels.

---

### BKL-012 — Notifier rate limit and per-run cap don't exist

**Opened:** 2026-12-01 (Week 6, found during BKL-006)
**Priority:** Medium — one run can flood the webhook
**Area:** `src/telcoscope/incidents/notifier.py` + `run.py`

**Context.** The Week 4 retro says `INCIDENT_NOTIFY_SLEEP_SECONDS`
(default 0.5) and `INCIDENT_NOTIFY_MAX_PER_RUN` (default 100) were added
after webhook.site returned 429s, and ARCHITECTURE and the cheatsheet
described them as working. No commit has ever had them in `src`.
`make incidents` sends everything pending, unthrottled.

**Actions when picked up:**
- Implement both variables with the documented defaults, and log how
  many incidents the cap left pending.
- Add tests, and restore the two entries in the cheatsheet and
  ARCHITECTURE.

---

### BKL-013 — An interrupted notify run forgets what it sent

**Opened:** 2026-12-01 (Week 6, found during BKL-006)
**Priority:** Medium — duplicate notifications
**Area:** `src/telcoscope/incidents/run.py`

**Context.** `notify_unnotified` marks incidents inside one transaction
that commits when the loop ends. If the run is interrupted or crashes,
every mark rolls back, so the next run resends incidents that were
already delivered.

**Actions when picked up:**
- Commit after each successful send, so at most one incident can be
  resent.
- Add a test that interrupts the loop and checks earlier marks persist.

---

## 2. Recently closed

### CLS-001 — Alembic migration path corrected

Closed 2026-10-12 (Week 4 Day 1). The Week 4 guide had said migrations live
at `src/telcoscope/db/alembic/versions/`; actual path is
`db/migrations/versions/` with `alembic.ini` at the repo root. Cheatsheet
and Week 4 guide updated.

### CLS-002 — Container name convention

Closed 2026-10-12. Discovered during psql verify that container names are
`telcoscope-postgres`, `telcoscope-grafana`, `telcoscope-adminer` (no `-1`
suffix) because `docker-compose.yml` pins them explicitly via
`container_name:`. Cheatsheet updated.

### CLS-003 — Interactive psql on Git Bash

Closed 2026-10-12. `docker exec -it` fails on Git Bash with "cannot attach
stdin to a TTY-enabled container" because MINGW64 doesn't present stdin
as a real TTY. Fix: use `winpty docker exec -it ...` for interactive, or
drop `-it` entirely for `-c` / heredoc / pipe. Cheatsheet §2.6 documents
this.

### CLS-004 — Severity threshold reconciliation (was BKL-001)

Closed 2026-10-19 (Week 4 Day 2 close). Root cause was that
`wk3/severity-threshold-tune` branch had never been merged — the Day 2
branch was still running pre-tune thresholds (3.5/7/10 and
0.05/0.15/0.30). After merging that branch and rebasing, statistical
distribution flipped to a textbook ~50% minor / ~40% major / ~1%
critical. IF's wider info bucket (~75%) is now documented as
intentional in **DEC-005** — IF deliberately uses a tighter minor
threshold to preserve its precision role, not an oversight to be fixed.

### CLS-005 — cell_id type harmonisation (was BKL-004)

Closed 2026-10-31 (Week 5 Day 1). `cell_id` was `TEXT` in
`analytics.anomalies` and `analytics.incidents` but `BIGINT` everywhere
else, forcing an explicit `::text` cast on every join against KPI marts
(surfaced in `mart_incidents_timeline` on Week 4 Day 3). Alembic
migration `cce4fb944f55_harmonise_cell_id_to_bigint_on_analytics_tables.py`
alters both columns to `BIGINT`, drops/recreates the dependent dbt
marts (`mart_detector_evaluation` as a table, `mart_incidents_timeline`
as a view) and the `uq_incidents_cell_ts_start` unique index. The
`::text` casts in `mart_incidents_timeline.sql` were removed, the
`Incident` dataclass in `grouper.py` now uses `cell_id: int`, grouper
tests were updated to pass int cell_ids (11/11 pass, 100% coverage),
and two new `relationships` tests were added in `_sources.yml`
guarding `analytics.anomalies.cell_id` and `analytics.incidents.cell_id`
against `dim_cell.cell_id` — both pass, locking the type in place.
Gotcha found during rollout: `mart_detector_evaluation` is materialised
as a dbt **table**, not a view, so `DROP VIEW IF EXISTS` fails on it —
the migration uses `DROP TABLE IF EXISTS` for that one and `DROP VIEW
IF EXISTS` for `mart_incidents_timeline`. Follow-on backlog item
**BKL-007** opened for the project-wide dbt generic test syntax
modernisation that surfaced during the same work.

### CLS-006 — dbt generic test syntax modernised (was BKL-007)

Closed 2026-11-28. All 22 remaining old-style generic tests (5 in
`_sources.yml`, 17 in `_marts.yml`; the item had estimated 21) now nest
their args under `arguments:`, and `dim_vendor` is registered as a `dims`
source. `dbt test` on dbt 1.12.3:
`MissingArgumentsPropertyInGenericTestDeprecation` 22 → 0, orphan-source
warning gone, 61 → 66 tests passing. The 5 extra are
`dim_enb.vendor_id` → `dim_vendor`, previously a silent no-op, plus
`unique`/`not_null` on both `dim_vendor` columns; kwargs and compiled
SQL of the other 61 are unchanged.

### CLS-007 — RCA persistence tests isolated from real data (was BKL-010)

Closed 2026-12-01 (Week 6). The tests borrowed the latest real incident and
deleted its `rca_hypotheses`. Each now inserts and deletes its own
throwaway incident (`cell_id = -1`), and a guard fails any test that
changes other `incidents` or `rca_hypotheses` rows. Checked against a
disposable DB, where the old tests deleted a seeded hypothesis and the
new ones kept it. CI still skips these tests until BKL-009. Don't run
them alongside `make incidents` or `make rca`, or the guard can fail
falsely.

### CLS-008 — CI runs the DB-driven RCA tests (was BKL-009)

Closed 2026-12-01 (Week 6). The `dbt-build` job now groups incidents after
detection and runs `tests/rca` against the populated database with
`REQUIRE_DB_TESTS=1`, which turns any skip there into a failure.
`lint-and-test` still reports 10 skips because its database is empty by
design. The resolver smoke tests accept "no match", so this catches
broken SQL rather than wrong results.

### CLS-009 — dbt-core floor raised to 1.11.2 (was BKL-011)

Closed 2026-12-01 (Week 6). `pyproject.toml` now requires
`dbt-core>=1.11.2`, because the nested `arguments:` test syntax doesn't
compile on 1.10.5 or older tested versions. The floor is 1.11.2 rather
than 1.11 because 1.11.0 and 1.11.1 were yanked from PyPI for install
problems. `dbt-postgres>=1.8` is unchanged: `dbt build` passes 73/73
with core 1.11.2 on adapters 1.8.0 and 1.11.0, and on a clean install
of the `dbt` extra (core 1.12.7).

### CLS-010 — Detect persistence made idempotent (was BKL-002)

Closed 2026-12-01 (Week 6). `persist_detections` now upserts on
`(ts, cell_id, kpi_name, method)`, backed by a unique index (migration
`dbaff8178349`), so rerunning `make detect` updates rows instead of
doubling them. Run `alembic upgrade head` before `make detect`. The
migration refuses to run if duplicates exist: truncate
`analytics.anomalies`, upgrade, then rerun detect. An upsert doesn't
remove detections a later run no longer produces, so truncate before
rerunning after a threshold or model change.

### CLS-011 — Severity mapping moved onto `Detector` (was BKL-003)

Closed 2026-12-01 (Week 6). The item's premise was wrong: the mapping was
never duplicated (`base.py` had one shared function from the start), and
the smoke tests it cited didn't exist. The real gap was that thresholds
were module globals, although DEC-003 says each detector class owns
them. `_SEVERITY_THRESHOLDS` is now a class attribute read by
`Detector._score_to_severity`, with unit tests pinning the bands.
Detector output is unchanged on all 22,314 dev detections. A missing
threshold now raises instead of falling back to 5/7/10.

### CLS-012 — Notifier verifies the webhook endpoint (was BKL-006)

Closed 2026-12-01 (Week 6). When incidents are pending, `make incidents`
first pings the webhook and requires a 2xx carrying
`INCIDENT_WEBHOOK_VERIFY_HEADER` (default `X-Wh-Request-Id`) and no
`X-Wh-Created-Automatically`. If that fails it exits 1 with nothing sent
or marked notified. Endpoints that send no such header (Slack, for
example) need another header name, or an empty value to opt out.
Tested against a local stub, not a real webhook-tester: the header names
come from its source. A wrong URL that is another live session still
passes.

---

## 3. Maintenance protocol

**When to open an item.** Something came up in-flight that isn't blocking
current work but shouldn't be forgotten: a workaround that needs to
become a proper fix, a design decision deferred, a known bug to triage
later.

**Format.** `BKL-NNN — Short title`, status, priority, area, context (why
it matters), actions when picked up. One screen per item max. If it needs
more, link out to an HLD section or an ADR.

**When to close.** Move the item to §2 "Recently closed" with a one-line
summary. Prune §2 to the most recent 10 entries during HLD version bumps.

**Priority rough guide:**
- **High** — correctness bug, security issue, data loss risk.
- **Medium** — ergonomics problem, gotcha that catches you more than once,
  foreseeable future blocker.
- **Low** — cosmetic refactor, nice-to-have, speculative.

Nothing in this doc should imply a deadline — if a backlog item has one,
it's not a backlog item, it's a task.
