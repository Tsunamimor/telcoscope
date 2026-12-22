# Case study: an S1 transport failure, from counters to narrative

One incident followed through every stage of telcoscope: PM counters,
detection, incident grouping, root-cause analysis, narrative and
notification. Then the result is checked against the fault that was
injected. Every number below comes from the dev database, built from
seed 42 with the default 100 cells and a 30-day window starting
2 November 2026. How to reproduce it is at the end.

## In one paragraph

At 13:53 UTC on 6 November, eNB 12 raised a major
`S1_TRANSPORT_FAILURE` alarm. In the 14:00 hour, RRC and E-RAB setup
success on all three of its cells fell from about 99% to about 36%,
while availability, throughput and handover stayed normal. Both
detectors flagged the drop. The grouper opened one critical incident per
cell. The RCA engine named S1 transport degradation as the most likely
cause on every cell. On cell 45 it also had to outrank a decoy: an
automatic pMax change made 26 minutes before the drop, which had nothing
to do with it. It did, but by a margin that comes down to timing. That
margin is the most useful thing this case study shows.

## The fault

The synthetic generator injected a `transport_fault` on eNB 12 (urban,
region west) for the 14:00 hour, and recorded it in
`analytics.synth_truth` on cells 12, 45 and 78 (truth rows 30–32,
magnitude 0.64). A transport fault cuts the S1 link between the eNB and
the core network. The cells stay on air, so availability holds, but UEs
can't complete RRC or E-RAB setup. The raw data has what an operator
would see:

- **FM:** alarm 437, `S1_TRANSPORT_FAILURE`, major, raised at the eNB
  level (no cell) at 13:53 and cleared at 15:09.
- **CM:** change 113 on cell 45, `pMax` 0 → 5 by `sonauto` at 13:34.
  It isn't part of the injected fault. It's background SON activity that
  happened to land 26 minutes before the drop, as real ones do.

## What the counters showed

Cell 45, hourly KPIs from `mart_kpi_cell_hourly`:

| Hour | RRC setup SR | E-RAB setup SR | E-RAB drop | HO SR | Availability | DL Mbps |
|---|---|---|---|---|---|---|
| 12:00 | 100.0 | 99.9 | 0.26 | 98.6 | 100.0 | 44.6 |
| 13:00 | 99.1 | 98.9 | 0.23 | 98.8 | 100.0 | 45.8 |
| **14:00** | **35.7** | **35.8** | 0.28 | 98.8 | 100.0 | 46.2 |
| 15:00 | 99.2 | 98.8 | 0.26 | 98.9 | 100.0 | 44.9 |

That is a pure accessibility signature. Setup fails, but sessions that
already exist keep running: drop rate, handover and throughput are
unchanged. Cells 12 and 78 fell to the same level (RRC 35.9% and 35.4%,
availability 100%).

## Detection

Two detectors run over the mart (`telcoscope detect`):

- **Statistical** compares each KPI with its own robust baseline for the
  same hour of the week over the previous four weeks. It flagged RRC
  setup SR (score −56.6 against a baseline median of 98.8%) and E-RAB
  setup SR (−70.3 against 98.7%), both `major`.
- **Isolation Forest** scores all six KPIs together and attributes the
  detection to the KPI that contributes most. It flagged the hour as
  `critical`, attributed to E-RAB setup SR.

The PM data is hourly, so the counters can't show the drop until the
14:00 period closes. The alarm was raised seven minutes before that
period began, which is why the FM data is the first and strongest
evidence.

## Grouping into an incident

`telcoscope incidents` grouped the three detections into incident
`d320ca20-…` on cell 45 (14:00–14:00, three detections, both methods).
Severity takes the worst detection, so the incident is `critical`. The
statistical detector flagged both setup KPIs once each. Isolation
Forest's detection, attributed to E-RAB setup SR, breaks that tie, so
the incident's `dominant_kpi` is `erab_setup_sr`, with both KPIs kept as
`tied_kpis` for RCA and the narrator (BKL-022). The injected truth names
`rrc_conn_setup_sr`. Both describe the same failure (E-RAB setup can't
succeed without RRC), and the evaluation scores the cause, not the KPI.

The other two cells on eNB 12 each opened their own critical incident at
the same hour, with the same shape of detections.

## Root-cause analysis

`telcoscope rca` evaluates the rule library (`rca/rules.yaml`) against
each incident. A hypothesis's confidence is the rule's base confidence
multiplied by its weakest trigger's strength. For an alarm or CM change,
strength falls linearly from 1 at the detection time to 0 at the edge of
the rule's window. On cell 45 two rules matched:

| Rank | Rule | Trigger | Strength | Confidence |
|---|---|---|---|---|
| 1 | `rca_001` S1 transport | `S1_TRANSPORT_FAILURE` on the same eNB, 7 min before (15 min window) | 1 − 7/15 = 0.53 | 0.85 × 0.53 = **0.45** |
| 2 | `rca_003` recent CM change | `pMax` change on the same cell, 26 min before (60 min window) | 1 − 26/60 = 0.57 | 0.60 × 0.57 = **0.34** |

`rca_001` ranks first. It is also the right answer: the evaluation mart
counts this window as a match with the expected rule ranked first. On
cells 12 and 78, which had no CM change, `rca_001` is the only
hypothesis.

## Narrative and notification

`telcoscope narrate` wrote this to `analytics.incidents.narrative` in
mock mode, which is deterministic and makes no model calls:

> [MOCK] Critical erab_setup_sr and rrc_conn_setup_sr degradation on
> cell 45 at 2026-11-06 14:00 UTC, 3 detections. Likely cause: S1
> transport degradation between eNB and EPC (rca_001, confidence 45%).
> Evidence: major S1_TRANSPORT_FAILURE on eNB 12 raised 2026-11-06 13:53
> UTC. Suggested action: Check S1 transport link status and recent error
> counters. Other candidates: rca_003 (34%).

At 45%, the top hypothesis falls in the middle confidence tier, so it
reads "Likely cause" rather than "Most likely cause". The runner-up is
named instead of hidden. The incident's webhook notification has gone
out (`notified_at` is set). `make app` (the Streamlit
inspector) and `GET /incidents/{id}` on the API show the same incident
with its detections, alarms, CM changes and KPIs.

## Scored against the truth

For this seed, `mart_rca_evaluation` reports:

| Scenario | Injected | Detected | Right rule ranked first |
|---|---|---|---|
| transport_fault | 122 | 122 | 122 |
| hardware_fault | 60 | 60 | 60 |
| config_regression | 60 | 60 | 60 |
| correlated_outage | 30 | 30 | 30 |
| **all** | **272** | **272** | **272** |

Counts are cell windows, so this eNB's fault counts three times. 331 of
the 625 incidents are more than an hour from any injected pattern, so
they are detector noise on normal traffic. The RCA engine named a cause
on none of them, so its chance-match rate is 0. That's the behaviour you want, an empty
hypothesis list rather than a confident wrong one, but it also means a
third of the incident queue carries no explanation.

## What this case exposed

- **The margin over the decoy is timing, not evidence.** `rca_001` beat
  `rca_003` by 0.11 only because the alarm was closer to the detection
  than the CM change. If the SON change had landed 10 minutes before the
  drop instead of 26, `rca_003` would have scored 0.60 × (1 − 10/60) =
  0.50 and ranked first. That would be wrong.
- **The engine doesn't use the site-wide pattern.** All three cells on
  eNB 12 dropped in the same hour with the same signature. Only one of
  them had a CM change. A change on one cell can't explain identical
  failures on its two siblings, but each incident is analysed alone. A
  trigger that looks at sibling cells, or a penalty on cell-scoped
  causes when the whole site is affected, would separate these cleanly.
  `rca_004` (whole site out of service) doesn't apply, because it keys
  on availability, which held.
- **The weights are human-assigned.** The base confidences (0.85, 0.60)
  and the linear decay are judgement calls, not fitted to data. They
  rank every injected scenario correctly on this seed, but other seeds
  weren't scored, and there is no operator feedback to tune against.
- **The narrative shown is the mock.** The live (Anthropic API) and local
  (Ollama) narrators use the same inputs and system prompt, but neither
  was run for this write-up.

## Reproduce it

```bash
make up && alembic upgrade head
make seed && make dbt
telcoscope detect && telcoscope incidents && telcoscope rca && telcoscope narrate
cd dbt && dbt build --select mart_detector_evaluation mart_rca_evaluation && cd ..
```

Then find the incident and its hypotheses:

```sql
SELECT i.incident_id, i.severity, i.dominant_kpi, i.detection_count,
       h.hypothesis_rank, h.rule_id, h.confidence
FROM analytics.incidents i
JOIN analytics.rca_hypotheses h USING (incident_id)
WHERE i.cell_id IN (12, 45, 78)
  AND i.ts_start = '2026-11-06 14:00+00'
ORDER BY i.cell_id, h.hypothesis_rank;
```

Incident IDs are generated per database, so look yours up with this
query rather than using `d320ca20-…`.

**The dates won't match on a fresh seed.** `make seed` starts its
window 30 days before today, and nothing on the command line pins it, so
a reseed shifts every timestamp. The day of the week each hour falls on
changes too, which moves the statistical baselines, so scores and
confidences can differ a little. The generator is seeded, so the same
fault should land on the same cells, at the same offset into the window
(not checked). To find it, look for the `transport_fault` rows in
`analytics.synth_truth` on cells 12, 45 and 78, and use their `ts_start`
in the query above.
