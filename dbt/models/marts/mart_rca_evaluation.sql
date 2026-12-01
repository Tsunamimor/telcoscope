-- mart_rca_evaluation
--
-- RCA hypotheses vs the causal scenarios in synth_truth: one row per
-- scenario type, plus an 'all' row. Counts cell windows, so a transport
-- fault on a three-cell eNB counts three times.
--
-- A window is matched to the first incident on its cell that overlaps it.
-- Incidents more than 1 hour from every injection window are "unrelated";
-- a hypothesis on one of those is a chance match.

{{ config(materialized='table') }}

with windows as (
    select
        t.truth_uid,
        t.pattern_type as scenario,
        t.cell_id,
        t.ts_start,
        t.ts_end,
        e.expected_rule_id
    from {{ source('analytics', 'synth_truth') }} t
    inner join {{ ref('rca_expected_rules') }} e on e.pattern_type = t.pattern_type
),

matched as (
    select distinct on (w.truth_uid)
        w.truth_uid,
        w.scenario,
        w.expected_rule_id,
        w.ts_start as window_start,
        i.incident_id,
        i.ts_start as incident_start
    from windows w
    left join {{ source('analytics', 'incidents') }} i
        on i.cell_id = w.cell_id
        and i.ts_start < w.ts_end
        and i.ts_end >= w.ts_start
    order by w.truth_uid, i.ts_start
),

scored as (
    select
        m.*,
        -- rank of the expected rule among the incident's hypotheses, if present
        (
            select min(h.hypothesis_rank)
            from {{ source('analytics', 'rca_hypotheses') }} h
            where h.incident_id = m.incident_id
              and h.rule_id = m.expected_rule_id
        ) as expected_rule_rank
    from matched m
),

per_scenario as (
    select
        coalesce(scenario, 'all') as scenario,
        count(*) as injected,
        count(incident_id) as detected,
        -- incidents that noise opened before the fault; the engine tries each
        -- detection time, so it can still find a cause after the incident start
        count(*) filter (where incident_start < window_start) as opened_early,
        count(expected_rule_rank) as right_rule,
        count(*) filter (where expected_rule_rank = 1) as ranked_first
    from scored
    group by grouping sets ((scenario), ())
    having count(*) > 0
),

unrelated as (
    select
        count(*) as unrelated_incidents,
        count(*) filter (
            where exists (
                select 1
                from {{ source('analytics', 'rca_hypotheses') }} h
                where h.incident_id = i.incident_id
            )
        ) as chance_matches
    from {{ source('analytics', 'incidents') }} i
    where not exists (
        select 1
        from {{ source('analytics', 'synth_truth') }} t
        where t.cell_id = i.cell_id
          and i.ts_start <= t.ts_end + interval '1 hour'
          and i.ts_end >= t.ts_start - interval '1 hour'
    )
)

select
    p.scenario,
    p.injected,
    p.detected,
    p.opened_early,
    p.right_rule,
    p.ranked_first,
    round(p.detected::numeric / p.injected, 3) as detection_rate,
    round(p.right_rule::numeric / p.injected, 3) as right_rule_rate,
    round(p.ranked_first::numeric / p.injected, 3) as ranked_first_rate,

    -- Overall, the same on every row
    u.unrelated_incidents,
    u.chance_matches,
    round(u.chance_matches::numeric / nullif(u.unrelated_incidents, 0), 4) as chance_match_rate

from per_scenario p
cross join unrelated u
order by p.scenario
