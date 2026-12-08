# telcoscope — Backlog

> **This is the living backlog.** Items that aren't blocking current work
> but shouldn't be lost. Updated as items are added, worked, or dropped.
> See end for maintenance protocol.

---

## Status

| Field | Value |
|---|---|
| **Version** | v0.7 |
| **Last updated** | 2026-12-08 |
| **Current week** | 5 — Day 3 complete (LLM narrator shipped on `wk5/day3-narrator`: `make narrate` writes one paragraph per incident to `analytics.incidents.narrative` from its top-N RCA hypotheses, mock by default; 625 of 625 dev incidents narrated) |

---

## 1. Open items

### BKL-019 — Tune low-confidence flag threshold in narrator

**Opened:** 2026-12-08 (surfaced during Week 5 Day 3 agent run)
**Priority:** Low — v1 default is defensible; tuning needs operator input
**Area:** `src/telcoscope/narrate/llm.py` mock template + live SYSTEM_PROMPT guidance

**Context.** The narrator currently flags any hypothesis below 50%
confidence as low-confidence. In practice, average hypothesis
confidence runs lower than expected (as the top hypothesis on dev,
seed 42: rca_003 averages 0.31 and rca_004 0.49, with 53 of 60 and
15 of 30 flagged), so correctly-ranked top hypotheses get the
uncertainty flag. An operator reading "likely cause X, but confidence is low"
every time degrades the signal value of the flag.

**Actions when picked up:**
- Gather distribution of top-hypothesis confidences across the
  current 625 incidents.
- Pick threshold at the 25th or 33rd percentile rather than a
  fixed 50%, OR move to a three-tier signal ("confident" / "likely"
  / "uncertain") rather than a binary flag.
- Pair with real operator triage feedback if available — ultimately
  a UX decision, not an engineering one.

### BKL-020 — Invalidate narratives when upstream data changes

**Opened:** 2026-12-08 (surfaced during Week 5 Day 3 agent run)
**Priority:** Low — correctness-adjacent but not blocking
**Area:** `src/telcoscope/incidents/persistence.py`, `src/telcoscope/rca/persistence.py`

**Context.** `incidents.narrative` is written by `make narrate` and
not touched by other pipeline stages. When `make incidents`
reclassifies an incident or `make rca` re-ranks its hypotheses,
the narrative becomes stale — pointing to a cause the current
hypothesis set may no longer agree with.

Today's workaround: `NARRATE_FORCE_REFRESH=1 make narrate` after
upstream changes. Fine for a one-operator laptop; not scalable.

**Actions when picked up:**
- On `incidents/persistence.py` UPDATE: clear `narrative` if any
  field the narrator reads has changed (severity, ts_start, ts_end,
  dominant_kpi, detection_count, methods). The upsert runs for every
  incident on every `make incidents`, so compare old and new values
  rather than clearing on every write.
- On `rca/persistence.py` DELETE+INSERT: clear `narrative` for the
  affected `incident_id` only if the new hypotheses differ from the
  old ones (rule_id, rank, confidence, evidence). Every `make rca`
  rewrites every incident's hypotheses, so clearing unconditionally
  would re-narrate everything after each run, and in live mode pay
  for it.
- Alternative: a `narrative_generated_at` column + compare against
  `incidents.updated_at` and `rca_hypotheses.generated_at`. Needs
  those timestamps to move only on real changes: today the upsert
  sets `updated_at = NOW()` on every conflict and every RCA run
  resets `generated_at`, so everything would look stale. A
  fingerprint of the narrator's inputs stored beside the narrative
  avoids that.

### BKL-021 — Add local-inference narrator mode

**Opened:** 2026-12-08 (raised post Week 5 Day 3 PR #26)
**Priority:** Medium — architecturally aligned with project goals, meaningful portfolio signal
**Area:** `src/telcoscope/narrate/llm.py`, `src/telcoscope/narrate/run.py`, `src/telcoscope/config.py`

**Context.** The narrator today has two modes: `mock` (template,
deterministic, zero cost) and `live` (Anthropic API via Haiku). Live
mode requires an external API call per incident — fine for a demo
but incompatible with how real mobile operators deploy OSS tooling
(data residency, regulatory, latency). Operators ship on-prem; our
narrator should be able to as well.

Add a third mode `NARRATE_MODE=local` that runs a small open-source
LLM via Ollama (easiest OpenAI-compatible endpoint). Running it
directly via transformers was considered and set aside: it would
pull in torch, far heavier than calling a running Ollama. Keep the
same `narrate(incident: dict) -> str` contract, so run.py's
narration loop doesn't change; only its mode check does.

**Actions when picked up:**
- Call Ollama's HTTP API with `httpx`, already installed (no new
  dependency). The `ollama` client package (published as `ollama`,
  not `ollama-python`) would also do, as an optional dependency.
- Accept `local` in `run.py`'s `NARRATE_MODE` check (it rejects
  anything but `mock` and `live`) and in `settings.narrator_mode`'s
  `Literal`.
- New `_narrate_local(incident)` branch in llm.py that routes to an
  Ollama endpoint (env var: `OLLAMA_URL`, default
  `http://localhost:11434`; `OLLAMA_MODEL`, default
  `llama3.2:3b` or `phi3:mini`).
- Pin the same SYSTEM_PROMPT and temperature=0, passed in Ollama's
  `options` with a fixed `seed` so output repeats.
- Retries: the live retries catch Anthropic SDK errors, which an
  Ollama call never raises. Back off on timeouts and 5xx the same
  way, and fail fast with a clear message on connection refused
  (Ollama not running) or an unknown model.
- Cheatsheet: document `make narrate` with `NARRATE_MODE=local`
  requiring a running Ollama; add the one-line Ollama install.
- Update ARCHITECTURE.md §6 Narration + §5 architectural pillars
  (consider adding a sub-pillar "operator-ready deployment: all
  inference can run on-prem").
- Tests: existing tests stay as they are, since mock mode already
  covers the integration surface. Local mode gets unit tests with
  a fake HTTP client (request shape, retries, Ollama not running);
  no test needs a running Ollama.

**Rationale for portfolio signal.** A rules-first RCA (DEC-006)
plus a narrator that doesn't require phoning home to a cloud API
is a more coherent story for a telecom operator audience than
"local except for the narrator step". Also lets the elevator
pitch upgrade from "small enough to run on a laptop" to "runs
entirely on a laptop with no external services".

### BKL-022 — Fix `dominant_kpi` ties and enforce `rule.kpis_affected`

**Opened:** 2026-12-08 (surfaced during Week 5 Day 3 narrator review)
**Priority:** HIGH — telecom correctness bug visible in narrator output
**Area:** `src/telcoscope/incidents/grouper.py`, `src/telcoscope/rca/engine.py`, `src/telcoscope/rca/rules.yaml`, `src/telcoscope/narrate/llm.py`

**Context.** The narrator review surfaced narratives such as:
- Incident: `dl_user_throughput_kbps` degradation on cell 18
- Fired: rca_001 (S1 transport failure)
- Narrator output: "Most likely cause: S1 transport degradation
  between eNB and EPC"

Read literally, that is wrong: S1 transport failures show up as
accessibility problems (RRC/ERAB setup failures, cell outages), not
as throughput degradation on a working service. A 3GPP ops engineer
reading it would lose confidence in the whole system.

On dev (seed 42) the cause is right and the KPI label is wrong. Each
of the six cell 18 incidents topped by rca_001 has as many
`rrc_conn_setup_sr` and `erab_setup_sr` detections as
`dl_user_throughput_kbps` ones (2 or 3 each), and 122 of the 125
incidents topped by rca_001 overlap an injected transport fault. The
grouper picks `dominant_kpi` as the most detected KPI, and breaks ties
alphabetically, so `dl_user_throughput_kbps` wins: 220 of 625
incidents have a tie, and 124 of the 125 rca_001 incidents are
labelled throughput.

Separately, `Rule.kpis_affected` is declared per rule but never
enforced, so a rule can fire on an incident whose KPIs it cannot
explain.

Enforcing `kpis_affected` against `dominant_kpi` as it stands would
make rca_001 skip 124 of its 125 incidents, and right-rule-first on
transport faults would fall from 122 of 122 to about zero. The tie
has to be fixed first, and the filter should look at every KPI the
incident detected.

**Actions when picked up:**
- Grouper: break `dominant_kpi` ties by the strongest detection
  (severity, then score) instead of by name, or store every KPI the
  incident detected (e.g. a `kpis` array) next to `dominant_kpi`.
- Engine: in `evaluate_incident`, skip a rule whose `kpis_affected`
  is non-empty and shares no KPI with the incident's detected KPIs
  (not just `dominant_kpi`).
- `rules.yaml`: fix `rca_003`'s `dl_user_throughput` to
  `dl_user_throughput_kbps` (the filter would never match it), and
  audit each rule's list against telecom reality. Proposed:
  - rca_001 S1: `[rrc_conn_setup_sr, erab_setup_sr, cell_availability_pct]`
  - rca_002 hardware: `[cell_availability_pct, erab_drop_rate]`
  - rca_003 CM change: all 6 KPIs (config changes can touch
    anything; it lists 4 today)
  - rca_004 site outage: `[cell_availability_pct, rrc_conn_setup_sr, erab_setup_sr]`
  - rca_005 handover: `[intra_lte_ho_sr]` only
- A test that the KPI names in `rules.yaml` exist in the KPI
  definitions.
- Narrator: name the KPIs that tied rather than one picked by
  alphabet, so the narrative's "what" matches the evidence.
- Engine unit test: a rule declaring `kpis_affected: ["foo"]` does
  NOT fire for an incident whose KPIs are `["bar"]`, even if its
  triggers would otherwise match.
- Re-run `make incidents && make rca && NARRATE_FORCE_REFRESH=1 make narrate`
  and `mart_rca_evaluation` over the usual seeds: right rule first
  and chance matches must not get worse. Sample 5 narratives and
  confirm the causal associations hold up to a telecom read.
- Update DEC-006 (the rule schema in §2.2 and §3) to note that
  `kpis_affected` is a *filter*, not documentation.

### BKL-023 — Fix Isolation Forest KPI attribution (`kpi_name`)

**Opened:** 2026-12-08 (surfaced while implementing BKL-022, PR #31)
**Priority:** Medium — correctness bug in detector output, but once BKL-022 (PR #31) lands it no longer sets the narratives' headline KPI
**Area:** `src/telcoscope/detect/isolation.py`, `src/telcoscope/incidents/grouper.py`

**Context.** The Isolation Forest scores a whole row of KPIs, then
labels each detection with the KPI that "most contributed": the one
with the largest `|value - column median|` (`dominant_kpi()` in
`isolation.py`). The distance is unscaled, so throughput (median about
48,400 kbps, IQR about 12,400) always beats the % KPIs (median about
99). On dev (seed 42), 1,439 of 1,440 IF detections are labelled
`dl_user_throughput_kbps`. Of the 616 non-info IF detections inside
an injected fault window, 1 names the injected KPI; the statistical
detector gets 810 of 1,391.

This is what made rca_001 incidents read as throughput problems:
critical IF "throughput" detections tied with real `rrc_conn_setup_sr`
/ `erab_setup_sr` ones. BKL-022 works around it: the grouper ranks
single-KPI detections ahead of IF's guess (`_MULTIVARIATE_METHODS`),
and the RCA filter still counts IF's KPI as detected. So narratives
say "also detected dl_user_throughput_kbps" on transport faults, and
`mart_detector_evaluation` per-KPI views inherit the wrong label.

**Actions when picked up:**
- Scale each KPI's distance before taking the max: robust z-score
  (`|value - median| / MAD`, or IQR), with medians and spreads per
  cell type, matching the per-cell-type models. Guard zero spread.
- Consider the model's own attribution instead (e.g. per-feature
  path-length contribution or SHAP). Heavier; only if scaling isn't
  good enough.
- Test: a row where only `rrc_conn_setup_sr` moves (a few % points)
  while throughput is at its median is labelled `rrc_conn_setup_sr`.
- Measure attribution against `analytics.synth_truth.kpi_affected`
  before and after. Note that synth uses the logical name
  `dl_user_throughput` (`synth/anomalies.py`, `generator.py`,
  `scenarios.py`), not the mart column `dl_user_throughput_kbps`, so
  map it (or rename it in synth) before comparing.
- Re-run `make detect && make incidents && make rca &&
  NARRATE_FORCE_REFRESH=1 make narrate`. Then decide whether the
  grouper still needs to demote IF (`_MULTIVARIATE_METHODS`) or can
  treat it like the other detectors.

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
