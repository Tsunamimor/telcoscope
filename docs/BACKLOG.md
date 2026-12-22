# telcoscope — Backlog

> **This is the living backlog.** Items that aren't blocking current work
> but shouldn't be lost. Updated as items are added, worked, or dropped.
> See end for maintenance protocol.

---

## Status

| Field | Value |
|---|---|
| **Version** | v0.7 |
| **Last updated** | 2026-12-22 |
| **Current week** | 6 — backlog cleared, no open items (last closed: BKL-025 as CLS-028). Week 5 complete: the Streamlit incident inspector (`make app`, PR #43) and the read-only FastAPI service (`make api`, PR #45). Week 6: coverage measured over the whole suite in CI with a 90% gate, mypy gating (PR #47); ORM models dropped (PR #49); the `telcoscope` CLI runs every stage (PR #50). Week 6 complete with the README case study (`docs/case_study_accessibility_incident.md`) |

---

## 1. Open items

None.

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

### CLS-013 — Notifier rate limit and per-run cap added (was BKL-012)

Closed 2026-12-01 (Week 6). `INCIDENT_NOTIFY_SLEEP_SECONDS` (default 0.5)
and `INCIDENT_NOTIFY_MAX_PER_RUN` (default 100) now exist; `0` disables
either, and an invalid value exits 1 before anything is sent. The cap
counts attempts, oldest first, so incidents that always fail can hold
back newer ones. The same PR stopped `notify()` logging the webhook URL
when a POST fails.

### CLS-014 — Notify marks survive an interrupted run (was BKL-013)

Closed 2026-12-01 (Week 6). Each `notified_at` is committed as soon as its
POST succeeds, so an interrupted run can resend at most one incident.
Two runs at the same time can still send the same incident twice.

### CLS-015 — Dual-method incidents marked in Grafana (was BKL-005)

Closed 2026-12-01 (Week 6). The incident table in
`infra/grafana/dashboards/incidents_ops.json` shows "🔵 both detectors"
in `methods` when both detectors fired. The planned coloured cell was
not visible in Grafana 11.2, because the table's row colouring
(`applyToRow` on `occurrences_in_top50`) takes precedence, so a text
marker is used. Not mirrored on the timeline, which does not show
separate incidents properly (since reworked: CLS-016). The dashboard is now titled
"Incidents Ops". A follow-up the same day removed the malformed "All"
severity value, which broke the SQL of three charts, and widened the
default range from 90 to 180 days.

### CLS-016 — Incidents Ops charts corrected (was BKL-014)

Closed 2026-12-01 (Week 6). Both "Top N" charts show one bar per cell,
stacked by severity; the top-left one is retitled "by detection count".
Bar labels are off because they showed a segment's value, not the total.
The timeline is now "Detections over time, top N cells", split by cell
and following the Top N dropdown, so cells outside the top N are not
shown. It is crowded at Top 50 and above.

### CLS-017 — Synth generator injects causal RCA scenarios (was BKL-008)

Closed 2026-12-01 (Week 6). `synth/scenarios.py` injects transport,
hardware and configuration faults with their causes, labelled in
`synth_truth`, plus decoy alarms and CM changes up to the HLD §7
volumes; `mart_rca_evaluation` scores the hypotheses against them.

The original target (hypotheses on at least 30% of incidents) was
replaced: only 25 of 7,077 incidents touched an injected fault, so it
could only be met by chance matches. New targets, at 100 cells × 30 days:
right rule for at least 60% of injected windows, and chance matches on
at most 2% of unrelated incidents. Three seeds gave 65–73% and 0.6–0.7%.
Hardware faults alone reach only 47–58%. Follow-ups: BKL-015, BKL-016
and BKL-017.

### CLS-018 — RCA tries every detection time in an incident (was BKL-015)

Closed 2026-12-01 (Week 6). Rules were evaluated only at `ts_start`, so when
noise opened an incident early the cause fell after it and was missed.
The engine now tries each non-info detection time and keeps each rule's
strongest match (DEC-006 §3). At 100 cells × 30 days over three seeds the
right-rule rate rose from 65–73% to 87–93%, and chance matches from
0.6–0.7% to 0.8–0.9% (target at most 2%). Five other anchors were
compared, including the worst and the densest detection; all scored
lower. Stored hypotheses change only when `make rca` is rerun.

### CLS-019 — Statistical detector scores zero-spread KPIs (was BKL-017)

Closed 2026-12-01 (Week 6). A MAD of 0 scored 0, so availability drops were
missed. The detector now uses a fixed spread there: 0.2 points for
availability, 1.0 for the other percentage KPIs (DEC-005 amendment).
Availability is also converted from Decimal, which would otherwise crash
the detector. At 100 cells × 30 days over three seeds, hardware faults
detected rose from 46–48 to 60 of 60, and the right-rule rate from
87–93% to 96–99%, with no increase in unrelated incidents or chance
matches. Existing detections keep their scores. A minimum spread for
non-zero MADs is BKL-018.

### CLS-020 — Minimum spread for every KPI (was BKL-018)

Closed 2026-12-02 (Week 6). The statistical detector now divides by the MAD or a
per-KPI minimum, whichever is larger (0.25 / 0.2 / 0.03 / 0.07 points,
1% of median throughput, 0.2 availability; DEC-005 amendment). The
thresholds were not re-tuned as the item proposed: recalculating the
percentiles readmits the noise, so they stay at 7 / 50 / 300. At 100
cells × 30 days over five seeds (two unseen), unrelated incidents fell
from about 6,800–6,900 to 340–410 and statistical precision rose from
7–8% to about 20%; detected faults, the right-rule rate and hardware
detection (60 of 60) are unchanged, and chance matches are 0–1.5%. A
0.25-point drop-rate rise or 0.5-point handover drop is no longer minor.
Detectors now delete their own stale detections, and the grouper deletes
or moves stale open incidents without repeating notifications (DEC-004
amendment); `dominant_kpi` ties are now broken by KPI name. Rerunning
`make incidents` on existing data deletes most incidents and notifies
genuinely new ones.

### CLS-021 — `rca_004` is now a site outage rule (was BKL-016)

Closed 2026-12-02 (Week 6). The rule needed three anomalous neighbours, so on
three-cell eNBs it could never fire. It now needs at least 2 neighbours
with non-`info` detections, an availability drop of 10% or more and a
transport alarm on the eNB (S1, SCTP, Ethernet or IP), ranking above
`rca_001` when all neighbours are affected (DEC-006 amendment). Lowering
the threshold alone was rejected: `rca_004` then outranked the right rule
on a quarter to half of transport faults. `correlated_outage` is now a
causal scenario on one eNB, expected to be explained by `rca_004`. At 100
cells × 30 days over five seeds (two unseen), `rca_004` explains 30 of 30
outage windows, ranked first on 149 of 150; transport faults rank the
right rule first on all of them (`master`: 114–117 of 121–122 on seeds
42, 1 and 7); and `rca_004` makes no chance matches. The changed test
data shifts every seed's numbers.

### CLS-022 — `dominant_kpi` ties fixed, `kpis_affected` enforced (was BKL-022)

Closed 2026-12-08 (Week 6, PR #31). The grouper broke `dominant_kpi` ties by
name, so S1 transport faults read as throughput degradation (124 of 125
`rca_001` incidents). KPIs now rank by single-KPI detections, then all
detections, severity, |score| and name; the Isolation Forest's KPI decides
only when nothing else does, as it is nearly always throughput (BKL-023).
Severity first, as proposed, left all 124 on throughput. The engine skips a
rule whose `kpis_affected` shares no KPI with any the incident detected
(DEC-006 amendment), `rca_003`'s throughput KPI is spelt right, and the
lists follow the proposed audit. A test checks every rule KPI against
`mart_kpi_cell_hourly`. The mock narrator names every tied KPI. On dev
(seed 42) `rca_001` incidents now read `erab_setup_sr` (114) or
`rrc_conn_setup_sr` (10), hypotheses fall from 304 to 300, and
`mart_rca_evaluation` is unchanged: 272 of 272 windows rank the right rule
first, 0 chance matches in 331 unrelated incidents. Other seeds were not
run. `incidents/run.py` does not select `score`, so that tie-break is
inert in `make incidents`.

### CLS-023 — Isolation Forest KPI attribution scaled (was BKL-023)

Closed 2026-12-10 (Week 6, PR #35). The Isolation Forest named the KPI
furthest from its median in raw units, so throughput (kbps) labelled 1,439
of 1,440 detections. `dominant_kpis` in `isolation.py` now divides by each
KPI's standard deviation; a KPI with no spread is never named. MAD, as
proposed, is 0 for `cell_availability_pct`, and falling back to std for
that column alone labelled 0 of 66 site-outage rows availability (std
throughout: 54). On dev (seed 42) 615 of the 616 non-info IF detections in
fault windows name a KPI the fault moved (was 1; 339 name the exact
`kpi_affected`). Its vote then split ties the statistical detector left
level, so `tied_kpis` now compares single-KPI counts only (DEC-004
amendment); multi-KPI headlines stay at 182, and narratives saying "also
detected dl_user_throughput_kbps" fall from 159 to 2. One more `rca_005`
hypothesis fires, on a real handover fault (3, all on handover
injections); `mart_rca_evaluation` is unchanged. The grouper still ranks
IF after single-KPI detectors: dropping that changed 4 of 625 labels and
no accuracy, so it stays. Other seeds were not run.

### CLS-024 — Narrator confidence in three tiers (was BKL-019)

Closed 2026-12-10 (Week 6, PR #37). The narrator flagged every top
hypothesis under 0.5 as low confidence: 131 of 277 on dev (seed 42),
though 275 of 277 name the right rule, so the flag nearly always fired
on a right answer. Hypotheses now read "Most likely cause" from 0.60
(111), "Likely cause" from 0.30 (100) and "Possible cause" below (66),
and only that bottom tier carries the flag. The bands are the 25th
percentile and roughly the median of the top-hypothesis confidences
(`UNCERTAIN_BELOW`, `CONFIDENT_FROM` in `narrate/llm.py`). Live mode
gives each hypothesis a `confidence_tier`, and `SYSTEM_PROMPT` says how
to word each; it was not run against the API. No operator feedback
yet: the bands are a first cut to retune when there is some.

### CLS-025 — Local-inference narrator mode (was BKL-021)

Closed 2026-12-11 (Week 6, PR #39). `NARRATE_MODE=local` narrates through a
small open model on Ollama (`OLLAMA_URL`, default
`http://localhost:11434`; `OLLAMA_MODEL`, default `llama3.2:3b`) with
the same system prompt, at temperature 0 with a fixed seed, so the
whole pipeline can run on-prem with no external service
(ARCHITECTURE §5.5). It retries 429, 5xx and timeouts with the live
mode's backoff, and fails at once, saying what to do, when Ollama
isn't running or lacks the model; `make narrate` checks both before
touching the database. `httpx` is now a declared dependency: the
backlog item assumed it was already installed, but only JupyterLab
pulled it in. Tested with a fake HTTP transport; not yet run against
a real Ollama.

### CLS-026 — Narratives cleared when their inputs change (was BKL-020)

Closed 2026-12-12 (Week 6, PR #40). A narrative is now cleared when
what it was written from changes, so a stale one is never shown and
the next `make narrate` rewrites only those incidents. `make
incidents` clears it when the upsert changes `ts_end`, `severity`,
`detection_count`, `methods` or `dominant_kpi`, or when a regroup
moves `ts_start`. `make rca` clears it when the new hypotheses differ
from the stored ones in rank, rule, confidence (to 4 dp) or evidence,
including going from none to some. Both compare old and new values,
so an unchanged re-run keeps every narrative: 625 of 625 on dev (seed
42). The timestamp alternative was not needed. `NARRATE_FORCE_REFRESH=1`
is now only for replacing mock narratives with live ones, or after
changing `NARRATE_TOP_N`.

### CLS-027 — ORM models dropped, migrations hand-written (was BKL-024)

Closed 2026-12-22 (Week 6, PR #49). The ORM models stopped at
`analytics.anomalies`, so autogenerate would have dropped
`analytics.incidents`, `analytics.rca_hypotheses` and nine indexes.
Nothing read data through them, so they were deleted
(`src/telcoscope/db/`, 103 uncovered lines) rather than brought up to
date. `db/migrations/env.py` sets `target_metadata = None`, so
`alembic revision --autogenerate` and `alembic check` now stop with an
error instead of proposing destructive changes. `db/migrations/README.md`
says how to write a migration and check it both ways; ARCHITECTURE's
storage section and technology table say the same. CI's
`alembic upgrade head` passes with the new `env.py`; `alembic check`
against a live database was not re-run.

### CLS-028 — `telcoscope` CLI runs every pipeline stage (was BKL-025)

Closed 2026-12-22 (Week 6, PR #50). `telcoscope detect`, `incidents`,
`rca` and `narrate` call the stage module's `main()` and exit with its
code, configured by the same env vars as the `make` targets; the stubs,
the stale `--method robust_zscore` option and `rca`'s anomaly-ID
argument are gone. `detect/run.py` gained a `main()`, and
`incidents.main()` now returns 1 or 0 instead of calling `sys.exit(1)`,
like `rca` and `narrate`. `CliRunner` tests cover every command, exit
codes included (`cli.py` 0% → 100%). README and CHEATSHEET mention the
console script; the Makefile keeps calling the modules directly.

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
