# DEC-004 — Incident grouping model

## Status

Accepted — 2026-10-13 (Week 4 Day 1)

## Context

Week 3 produced per-row detections in `analytics.anomalies`: one row per
fired flag per cell per hour per KPI per method. That's dense and noisy —
nobody operates a NOC off raw rows. Operators think in incidents: a
time-bounded cluster of related detections on the same site.

Week 4 needs a grouping model that turns raw detections into actionable
incidents. The model has to answer four questions:

1. What counts as "the same incident"?
2. What severity does the incident inherit from its constituent
   detections?
3. When does an incident close?
4. How do we stay idempotent when the grouper reruns?

## Decision

**Grouping key.** Group detections by `(cell_id, time proximity)`
regardless of which method flagged them. Multi-method agreement on the
same cell-time cluster raises confidence; it does not create duplicate
incidents.

**Silence threshold.** 2 hours. If no further detection fires on the
cell within 2 hours of the last detection in a group, the incident
closes at that last detection's timestamp. Otherwise the group extends.

**Severity rollup.** `severity = max(severity_rank)` over the group's
detections. One critical detection in a group of ten → incident is
critical. Worst-case drives on-call priority.

**Lifecycle.** `open` → `resolved`. Auto-resolution happens when no
detection fires on the cell for 2 hours (same threshold as the group-
splitting rule).

**Idempotency.** `analytics.incidents` has a UNIQUE index on
`(cell_id, ts_start)`. The grouper upserts via `ON CONFLICT (...) DO
UPDATE`, so rerunning on the same anomaly set produces the same incident
set.

**Stale incidents (BKL-018 amendment).** Detectors now delete detections
they no longer produce (same method, cells and time range), so
regrouping can change or lose incidents. In one transaction the grouper:

- deletes an `open` incident it no longer produces, with its hypotheses,
  if it starts in the time range of the KPI mart;
- or, if a regrouped incident with a new start overlaps it on the same
  cell, moves it to that start, so it keeps its id;
- copies the notified mark to any incident with a new start that overlaps
  a notified one, so regrouping never repeats a notification. A higher
  severity does not trigger a new one either, as before.

Incidents with another status, or outside that range, are kept. If there
are no detections at all, nothing is deleted: it more likely means that
detection has not run.

**Info filter.** Detections with `severity = 'info'` are excluded from
grouping at the SQL layer in `run.py`. Info-level flags are preserved in
`analytics.anomalies` for inspection but don't form incidents.

**Dominant KPI (BKL-022 amendment).** `dominant_kpi` is the group's KPI
with the most single-KPI detections, then the most detections, then the
highest severity, the largest |score| and finally the name. Ties were
broken by name alone, so throughput won 220 of 625 dev incidents. The
Isolation Forest's KPI is its guess at the largest contributor, so it
counts after the single-KPI detections. The grouper's
`Incident.tied_kpis` lists the KPIs tied on detection counts; it is not
persisted.

**Tied KPIs (BKL-023 amendment).** Once the Isolation Forest named real
KPIs rather than throughput, its one vote split ties between KPIs the
statistical detector flagged equally: on dev, multi-KPI narrative
headlines fell from 182 to 23. `tied_kpis` now lists the KPIs with as
many single-KPI detections as `dominant_kpi`; the forest's vote still
picks which comes first. Only when no single-KPI detector names a KPI do
the total counts decide.

Detailed schema and column list in HLD §7.

## Alternatives considered

- **Per-method incidents** (statistical and IF kept separate). Rejected:
  real-world events fire on both methods simultaneously; two methods on
  the same cell at the same time are one event, not two. Would also
  double-notify downstream consumers in Week 4 Day 4.
- **Fixed-time windows** (hourly, 4-hourly bucketing). Rejected: splits
  a sustained 3-hour outage into three artificial incidents, and
  compresses two unrelated 10-minute blips into one.
- **Topology-aware grouping** (sector-level, neighbour-cell correlation).
  Deferred to post-Week 4. A cascading failure across neighbour cells
  will currently produce one incident per cell; acceptable for v1
  because the sector grouping is a separate roll-up that can layer
  over this one without changing the primary incident model.
- **Weighted or modal severity rollup** instead of max. Rejected: in
  ops, "critical anywhere in the window" demands critical response;
  a weighted average would soften a legitimate critical event just
  because it was surrounded by minors.
- **Keep info in grouping**. Rejected: info-level detections aren't
  actionable by definition; letting them extend an incident's window
  would stretch resolution times without adding operational value.

## Consequences

- One incident per real-world event, regardless of how many detectors
  or KPIs tripped during it.
- Simple to implement — a single sorted walk with a gap check. Pure
  function, trivially testable.
- Max-severity rollup matches the ops escalation model directly.
- 2h threshold is a heuristic derived from NOC shift cadence; it will
  need recalibration against real incident data when telcoscope ingests
  live PM feeds. Flagged in HLD §11.
- No sector-level correlation — a cascading failure appears as multiple
  parallel incidents. Acceptable for v1; sector grouping is a separate
  future artifact that joins this incidents table to a topology
  dimension.
- Idempotency depends on the UNIQUE index on `(cell_id, ts_start)`;
  the schema migration enforces this, so the grouper can safely be
  rerun on cron or via `make incidents` without doubling.
- Observed compression on synthetic data is ~1.6×–2.1× (dependent on
  severity thresholds and whether info is filtered). Real data is
  expected to compress more because real cell outages degrade over
  many hours before intervention.