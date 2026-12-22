# telcoscope — Cheatsheet

## Startup (every session)

```bash
docker info | grep "Server Version"   # verify Docker up (else launch Docker Desktop, wait 90s)
cd /d/Paddy/GitHub/Telcoscope
conda activate telcoscope             # prompt shows (telcoscope)
make up                               # bring up stack
```

## Access

| Service | URL | Credentials / notes |
|---|---|---|
| Grafana | http://localhost:3000 | `admin` / `admin` — set time range to **Last 30 days** |
| Adminer | http://localhost:8080 | Server=`postgres`, DB/user/pw = `telcoscope` |
| dbt docs | http://localhost:8081 | `cd dbt && dbt docs generate --profiles-dir . && dbt docs serve --profiles-dir . --port 8081` |
| Webhook-tester (NAS) | `http://192.168.68.5:<port>/<uuid>` | Set `INCIDENT_WEBHOOK_URL` to the UUID path before `make incidents` |
| GitHub Actions | https://github.com/Tsunamimor/telcoscope/actions | Fires on push/PR to `master` or `main` |
| Incident inspector (Streamlit) | http://localhost:8501 | `make app`; link to one incident with `?incident=<uuid>` |
| HTTP API (FastAPI) | http://localhost:8000/docs | `make api`; read-only, e.g. `curl 'localhost:8000/incidents?severity=critical&limit=5'` |

**Coming soon:** AWS deploy (Wk 7 stretch).

## Full pipeline — one session

```bash
make up                     # bring up docker stack
make seed                   # generate + load 30 days of synthetic data
make dbt                    # deps + run + test (stg → int → marts)
make detect                 # statistical + isolation_forest → analytics.anomalies
make incidents              # group anomalies → analytics.incidents + webhook notify
make rca                    # evaluate rules against incidents → analytics.rca_hypotheses
make narrate                # top-N hypotheses → analytics.incidents.narrative (mock, no API calls)
cd dbt && dbt build --select mart_detector_evaluation mart_rca_evaluation && cd ..   # score the results
```

Reseeding replaces the raw data, dims and `synth_truth` only. Truncate `analytics.anomalies`, `analytics.incidents` and `analytics.rca_hypotheses` as well, or old results stay alongside the new data.

Each step is idempotent on its own — re-running `make incidents` or `make rca` with no upstream changes produces the same DB state. A second `make narrate` does nothing. When `make incidents` or `make rca` changes what an incident's narrative was written from, that narrative is cleared, and the next `make narrate` rewrites only those.

## Postgres via psql

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "SELECT ..."   # one-shot
winpty docker exec -it telcoscope-postgres psql -U telcoscope -d telcoscope        # interactive; \q
```

Handy: `\dn` (schemas) · `\dt raw.*` (tables) · `SELECT count(*) FROM raw.pm_measurements;` (~1M rows) · `SELECT extname FROM pg_extension;` (TimescaleDB check)

**Pipeline health — row counts at each stage:**

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "
  SELECT 'anomalies' AS stage, COUNT(*) FROM analytics.anomalies
  UNION ALL SELECT 'incidents (all)', COUNT(*) FROM analytics.incidents
  UNION ALL SELECT 'incidents (non-info)', COUNT(*) FROM analytics.incidents WHERE severity != 'info'
  UNION ALL SELECT 'incidents (notified)', COUNT(*) FROM analytics.incidents WHERE notified_at IS NOT NULL
  UNION ALL SELECT 'rca_hypotheses', COUNT(*) FROM analytics.rca_hypotheses
  UNION ALL SELECT 'rca_hypotheses (distinct incidents)', COUNT(DISTINCT incident_id) FROM analytics.rca_hypotheses;"
```

**Verify `cell_id` type across schemas** (post-BKL-004 / CLS-005 — all should be `bigint`):

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "
  SELECT table_schema, table_name, data_type
  FROM information_schema.columns
  WHERE column_name='cell_id'
  ORDER BY table_schema, table_name;"
```

**Top-confidence RCA hypothesis right now:**

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "
  SELECT incident_id, hypothesis_rank, rule_id, confidence,
         jsonb_pretty(evidence) AS evidence
  FROM analytics.rca_hypotheses
  ORDER BY confidence DESC
  LIMIT 1;"
```

**Rule firing frequency** (which rules match most often — spot the one carrying all the load):

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "
  SELECT rule_id, COUNT(*) AS fires, ROUND(AVG(confidence)::numeric, 3) AS avg_conf
  FROM analytics.rca_hypotheses
  GROUP BY rule_id
  ORDER BY fires DESC;"
```

**Read incident narratives** (newest first, with the top hypothesis):

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "
  SELECT i.ts_start, i.cell_id, i.severity, h.rule_id, h.confidence, i.narrative
  FROM analytics.incidents i
  LEFT JOIN analytics.rca_hypotheses h
    ON h.incident_id = i.incident_id AND h.hypothesis_rank = 1
  WHERE i.narrative IS NOT NULL
  ORDER BY i.ts_start DESC
  LIMIT 5;"
```

Count what's left to narrate: `SELECT COUNT(*) FILTER (WHERE narrative IS NULL) AS pending, COUNT(*) FILTER (WHERE narrative LIKE '[MOCK]%') AS mock FROM analytics.incidents;`

**Reset the notified_at trail** (safe — doesn't delete incidents, just clears the "has been sent" mark):

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "
  UPDATE analytics.incidents SET notified_at = NULL;"
```

## dbt — day-to-day

```bash
cd dbt
dbt build --target dev                            # full run: seeds + models + tests
dbt build --select mart_incidents_timeline        # one model only (fastest iteration)
dbt test --select source:analytics                # the new relationships guards + source tests
dbt test --select source:analytics.incidents      # one source only
cd ..
```

**Remember.** A dbt model file cannot end with `;` — dbt wraps the SELECT and the semicolon breaks the wrap. Column names in models must match the actual mart (`\d dbt_dev_marts.mart_kpi_cell_hourly` before writing SQL).

## Make targets

`make up`/`down`/`destroy` (destroy wipes volume) · `seed` (load 30d data) · `dbt` (deps + run + test) · `detect` (run all detectors) · `incidents` (group + notify) · `rca` (evaluate rules → rca_hypotheses) · `narrate` (hypotheses → incidents.narrative) · `lint`/`format`/`test`

**Console script.** `telcoscope seed|detect|incidents|rca|narrate` runs the same code as the matching `make` target, reads the same env vars below, and exits with the stage's code. `telcoscope seed` also takes `--days`, `--cells`, `--seed`; `telcoscope --help` lists the commands.

**RCA env vars** (defaults OK for a full run):
- `RCA_TOP_N` — hypotheses to keep per incident (default `5`)
- `RCA_INCIDENT_SEVERITY_FILTER` — comma-separated (default `minor,major,critical`, skips `info`)
- `RCA_MAX_INCIDENTS` — cap for a staged run (default `0` = unlimited, useful: `RCA_MAX_INCIDENTS=10 make rca`)
- `RCA_RULES_PATH` — override the shipped `rca/rules.yaml` for a custom library

**Narrator env vars** (defaults: mock mode, every un-narrated incident):
- `NARRATE_MODE` — `mock` (default, no model calls), `live` (Anthropic API, needs `ANTHROPIC_API_KEY`, billed) or `local` (Ollama on this machine or the LAN, free, nothing leaves the network). `NARRATOR_MODE` in `.env` does not switch `make narrate` to either
- `OLLAMA_URL` — Ollama server for `local` (default `http://localhost:11434`)
- `OLLAMA_MODEL` — model for `local` (default `llama3.2:3b`; `phi3:mini` is another small one)
- `NARRATE_TOP_N` — hypotheses per incident given to the narrator (default `5`)
- `NARRATE_MAX_INCIDENTS` — cap, newest first (default `0` = unlimited; try `NARRATE_MODE=live NARRATE_MAX_INCIDENTS=3 make narrate` before a full live run)
- `NARRATE_FORCE_REFRESH` — `1` rewrites every narrative, e.g. to replace mock text with live or after changing `NARRATE_TOP_N` (default `0`)

**Local narrator (no external services):**

```bash
winget install Ollama.Ollama                 # Windows; Linux: curl -fsSL https://ollama.com/install.sh | sh
ollama pull llama3.2:3b                      # ~2 GB, once
NARRATE_MODE=local NARRATE_MAX_INCIDENTS=3 make narrate   # try a few first: ~1 min each on a laptop CPU
NARRATE_MODE=local NARRATE_FORCE_REFRESH=1 make narrate   # then replace every narrative
```

`make narrate` stops before touching the database if Ollama isn't running (`ollama serve`, or start the Ollama app) or hasn't pulled `OLLAMA_MODEL`.

**Incident webhook env vars** (set once per session):
- `INCIDENT_WEBHOOK_URL` — the exact UUID path on webhook-tester / your endpoint
- `INCIDENT_WEBHOOK_VERIFY_HEADER` — response header the endpoint must send (default `X-Wh-Request-Id`, for webhook-tester); set empty for endpoints that send none, e.g. Slack
- `INCIDENT_NOTIFY_SLEEP_SECONDS` — pause between POSTs (default `0.5`, `0` = none)
- `INCIDENT_NOTIFY_MAX_PER_RUN` — POST cap per invocation, failures included (default `100`, `0` = no cap); rerun `make incidents` to send more

## Git — daily flow

```bash
git status                                      # see what's changed
git diff <file>                                 # inspect changes before staging
git pull --rebase                               # sync with GitHub before starting work
git add <file>                                  # stage specific files
git commit -m "wk<N>(day<M>): short description"
git push                                        # or `git push -u origin <branch>` on first push
```

**Branch naming:** `wk<N>/<slug>` (e.g. `wk5/day2-rca-engine`).

**PR flow:** push → `gh pr create --title "..." --body "..."` → `gh pr checks <num> --watch` → `gh pr merge <num> --squash --delete-branch`.

**Stuck on pull with uncommitted changes:** `git stash -u && git pull --rebase && git stash pop`
**Undo last commit but keep changes:** `git reset --soft HEAD~1` · **Discard local file changes:** `git restore <file>` (no undo)
**See history:** `git log --oneline -10` · **See what's in a commit:** `git show <hash>`

## Running individual tests

```bash
pytest                                              # whole suite, coverage of src/ and apps/
pytest --cov-fail-under=90                          # as CI's dbt-build job does (needs the populated DB)
pytest -x --tb=short                                # stop on first failure, concise traceback
pytest tests/rca/                                   # one directory
pytest tests/rca/test_engine.py -v                  # one file
pytest tests/rca/test_engine.py::test_top_n_truncates   # one test
```

## Lint / format

```bash
ruff format src tests apps                      # format files in place
ruff check --fix src tests apps                 # auto-fix lint errors
ruff format --check src tests apps              # CI check mode (no changes)
mypy src                                        # type-check (CI fails on any error)
```

CI runs all three on every PR. If a pre-commit or local lint pass reformats files, commit the diff (don't amend — the project prefers new commits per fix).

## Common fixes

| Symptom | Fix |
|---|---|
| `docker info` errors | Task Mgr → end all Docker Desktop procs → PowerShell (Admin) `wsl --shutdown` → relaunch → 90s |
| `bash: make: not found` | Install GnuWin32 make + add `C:\Program Files (x86)\GnuWin32\bin` to PATH manually. Or run the underlying `python -m telcoscope.<module>.run` directly. |
| `docker exec -it` TTY error | Drop `-t`, or prefix with `winpty` |
| Path resolves to `C:/Program Files/Git/...` | Prefix container paths with `//` (e.g. `//etc/foo`) |
| `couldn't find env file: .env` | `cp .env.example .env` |
| Grafana datasource missing | UI: PostgreSQL, host `postgres:5432`, DB/user/pw all `telcoscope`, TLS `disable`, TimescaleDB **ON** |
| TimescaleDB/schemas missing after `make up` | Run restore block below |
| CI not triggering | `.github/workflows/ci.yml` needs `branches: [main, master]` |
| `LF will be replaced by CRLF` warnings on `git add` | Harmless on Windows — just continue with `git commit` |
| `git pull` fails with "unstaged changes" | `git stash -u && git pull --rebase && git stash pop` |
| Heredoc paste into Git Bash truncates / sticks on `>` prompt | Use Notepad++ or a small Python script to write multi-line content; Git Bash has a paste-buffer limit |
| Alembic `cannot alter type of a column used by a view` | DROP the dependent dbt artefact first (TABLE for `mart_detector_evaluation`, VIEW for `mart_incidents_timeline`) in the migration's upgrade(), then recreate via `dbt build` |
| `Webhook not verified` from `make incidents` | Wrong `INCIDENT_WEBHOOK_URL`, or an endpoint that doesn't send `X-Wh-Request-Id` — set `INCIDENT_WEBHOOK_VERIFY_HEADER` to one it does send, or empty to skip the check |

## Manual DB restore

```bash
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE; CREATE EXTENSION IF NOT EXISTS pg_stat_statements; CREATE SCHEMA IF NOT EXISTS raw; CREATE SCHEMA IF NOT EXISTS dims; CREATE SCHEMA IF NOT EXISTS marts; CREATE SCHEMA IF NOT EXISTS analytics;"
alembic upgrade head && make seed && make dbt && make detect && make incidents && make rca && make narrate
```

## Clean-room test — prove the quickstart still holds

Run in a **fresh terminal**. Take your normal stack down first (`make down` in the real project) to avoid port conflicts on 3000/8080/5432.

```bash
cd /tmp
git clone https://github.com/Tsunamimor/telcoscope.git verify && cd verify
cp .env.example .env
conda env create -f environment.yml && conda activate telcoscope
make up && sleep 30
docker exec telcoscope-postgres psql -U telcoscope -d telcoscope -c "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE; CREATE SCHEMA IF NOT EXISTS raw; CREATE SCHEMA IF NOT EXISTS dims; CREATE SCHEMA IF NOT EXISTS marts; CREATE SCHEMA IF NOT EXISTS analytics;"
alembic upgrade head && make seed && make dbt && make detect && make incidents && make rca && make narrate
```

Target: under 7 minutes from `git clone` to green `make narrate`. Then check Grafana at http://localhost:3000.

**Cleanup after test:**
```bash
cd /tmp && docker compose -f verify/infra/docker/docker-compose.yml down -v && rm -rf verify && conda env remove -n telcoscope
```

*Update this block as new weeks add steps. `make narrate` runs in mock mode here; the clean-room test needs no `ANTHROPIC_API_KEY`.*

## Working with agents

Use a sub-agent (fresh `claude` session in a worktree) for well-bounded, mechanically verifiable tasks — where "success" is objective (tests pass, no warnings, expected output format). Keep interactive work (design decisions, prose writing, UI iteration) in a direct Claude session.

### When to use one vs not

**Good agent tasks:** mechanical refactors (BKL-007 YAML rewrap), well-scoped feature work with a clear interface (BKL-022 narrator correction), backlog audits, coverage improvements, dependency bumps, docs sync.

**Not good agent tasks:** design decisions with real trade-offs, UI iteration, essay / case-study writing, anything your telecom domain judgement is the only check for.

### Per-task flow

```bash
# 1. Create isolated worktree off master
cd /d/Paddy/GitHub/Telcoscope
git worktree add ../Telcoscope-xxx -b wk6/xxx master

# 2. Enter + launch (winpty needed on Git Bash for interactive TTY)
cd /d/Paddy/GitHub/Telcoscope-xxx
winpty claude

# 3. Paste brief at the > prompt
#    If Enter doesn't submit: Ctrl+J

# 4. Review agent reports + PR on GitHub as you would a colleague's

# 5. After merge, clean up
cd /d/Paddy/GitHub/Telcoscope
git worktree remove ../Telcoscope-xxx
git branch -D wk6/xxx
```

### Brief template

Every brief should have:

1. **Goal** — one line, references the backlog item or ADR
2. **Context** — what already exists, pointer to git log pattern if relevant
3. **Design decisions** — what's confirmed (so the agent doesn't ask)
4. **What to build** — files to create/modify, concrete shapes
5. **Success criteria** — objective, testable
6. **Scope — do NOT** — explicit no-go list
7. **Git flow** — commit shape, PR body expectations, "STOP do not merge"

### Auto vs manual mode

- **Manual** (default): agent asks approval per tool call. Slow but catches surprises. Use for first-time task patterns.
- **Auto** (`Shift+Tab`): agent runs through without stopping. Faster, use once you trust the pattern. Always still review the final PR.

### Known Git Bash gotchas

| Symptom | Fix |
|---|---|
| `claude: command not found` after install | `export PATH="$HOME/.local/bin:$PATH"` in `~/.bashrc`, then `source ~/.bashrc` |
| `claude` runs non-interactively ("no stdin data received") | prefix with `winpty claude` |
| Enter doesn't submit at agent `>` prompt | Try `Ctrl+J`, or restart with `winpty claude --continue` |
| `md` not found trying to create a dir | Use `mkdir` (Windows `md` is cmd-only) |

### Reviewing agent PRs

Treat like a colleague's PR:
- Read the full diff on GitHub
- Confirm scope — did it touch anything outside the brief?
- Run tests locally if the PR affects code
- Sample output (narratives, charts) if the change affects user-visible content
- Check the agent's self-report for honest limits (did it skip anything? did it run deliberate-breakage tests to prove coverage?)

### Observed collaboration pattern

Human domain expertise + agent code-reading + architectural judgement = better than any one alone. Example: BKL-022 — human spotted telecom-wrong narrative output; agent read code and found the real bug was in the grouper tie-breaking, not where I'd first proposed; corrected fix landed upstream of both intuitions.

### Known failure modes

- Agent can't catch domain-wrong output (e.g. telecom-implausible narratives) that you'd spot immediately. Always sample.
- Context exhaustion on long sessions — start fresh for unrelated new tasks.
- Scaffold vs greenfield conventions — agents respect existing scaffold conventions (e.g. "mock-default"); call it out in the brief if a convention should change.
- Whimsical status messages (`Zigzagging…`, `Bunning…`, `Sautéed…`) are the model thinking, not errors.
