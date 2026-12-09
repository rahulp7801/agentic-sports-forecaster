# Agentic EV Analytics

Player-prop research for the NFL, NBA and college football. It estimates how often a player clears a stat line, compares that estimate with real sportsbook and Kalshi prices, and only flags a pick when the edge holds up under its uncertainty, freshness and risk checks. It never places orders.

- **Live site:** https://agentic-ev-analytics-platform.vercel.app (public landing, demo and waitlist). Live research is restricted to GitHub owner `rahulp7801`; the contained preview denies live routes and does not verify owner sign-in.
- **Models:** deterministic Python nodes in a LangGraph pipeline. No LLM API key is used.

## How it works

```mermaid
flowchart LR
    subgraph Sources
        H[Game history<br/>nflverse, NBA.com, ESPN, SportsDataverse]
        Q[Prices<br/>The Odds API, Kalshi]
        A[Injuries and rosters<br/>ESPN]
    end
    H --> DB[(PostgreSQL)]
    Q --> G
    A --> G
    DB --> G[LangGraph pipeline]
    G --> L[(Prediction ledger)]
    L --> W[Dashboard snapshots]
    W --> UI[Next.js dashboard on Vercel]
```

1. **Collect.** Scheduled GitHub Actions jobs refresh game history and capture prices, schedules and injury reports.
2. **Estimate.** For each quoted line the graph looks at the player's last 40 games before kickoff and estimates the chance of going over or under, with a 95% interval.
3. **Price.** The estimate is compared with the quote's break-even probability. A pick needs the lower end of the interval to clear break-even; stake size uses fractional Kelly on that lower bound.
4. **Guard.** Quotes older than five minutes, started games, injured players or unmodeled teammate absences, thin samples, correlated picks and the daily exposure cap all block a recommendation.
5. **Record.** Every evaluated line, accepted or not, is written to an append-only ledger and graded later against official final stats.
6. **Publish.** Workers write sanitized snapshots; the website only reads them and cannot start scans or spend API credits.

## Results to date

The main prospective test froze its model, picks and thresholds before kickoff and graded them after the games against official results. It covers an NFL slate in October 2026: paper picks on Kalshi player-stat contracts, with no money staked. Source: [fixed results](docs/verification/2026-10-06-fixed-results-and-recent-gap-validation.md).

| Pre-registered group | Win rate |
| --- | --- |
| Model probability at least 75% | 72.7% |
| Model at least 5 percentage points above its recent-form baseline | 65.2% |
| All selected picks | 56.5% |

- Sportsbook picks in the settled ledger had a 50% win rate as of October 4, 2026 (NFL 50%, CFB 50%) ([settlement log](docs/verification/2026-10-06-kalshi-stat-only-settlement.md)).
- The earlier recorded NFL forecast cohort had a 50.0% win rate ([dashboard verification](docs/verification/2026-09-18-public-dashboard.md)).

## Quick start

Requires Python 3.12, [uv](https://docs.astral.sh/uv/), Node 24 and PostgreSQL 16.

```sh
cp .env.example .env              # add your database URLs and Odds API key
uv sync --locked --extra dev
uv run alembic upgrade head
uv run python -m sportsbet.refresh --sport both --backfill   # first run only
cd frontend && npm ci && npm run dev
```

Paste the exact database URLs from your provider (URL-encode the password and keep its SSL settings). On Windows use `npm.cmd` if PowerShell blocks `npm.ps1`. Backend commands run from the repository root.

Common commands:

| Task | Command |
| --- | --- |
| Run backend tests | `uv run pytest -q` |
| Run frontend tests | `cd frontend && npm test` |
| Refresh history | `uv run python -m sportsbet.refresh --sport both` |
| Scan props (spends Odds API credits) | `uv run python -m sportsbet.scan --sport nfl` |
| Inspect the prediction ledger | `uv run python -m sportsbet.ledger --list` |

## Project layout

| Path | What lives there |
| --- | --- |
| `src/sportsbet/graph/` | LangGraph state, router and agent nodes |
| `src/sportsbet/quant/` | Probability estimators, backtests and walk-forward evaluation |
| `src/sportsbet/ingestion/` | History, schedule, injury, Kalshi and PrizePicks collectors |
| `src/sportsbet/arbitrage/` | Cross-venue comparison and portfolio optimizer |
| `src/sportsbet/scan.py`, `daily.py`, `refresh.py` | Worker entry points used by GitHub Actions |
| `src/sportsbet/ledger.py`, `settlement.py` | Prediction audit trail and grading |
| `alembic/` | Database migrations |
| `frontend/` | Next.js dashboard and public API routes |
| `.github/workflows/` | CI, deployment and scheduled data jobs |
| `docs/` | Model, market and verification write-ups |

---

# Reference

The sections below are the detailed operating contract.

## Environment settings

| Setting | Where | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | Python `.env`; GitHub Actions secret for workers | Writable SQLAlchemy URL, `postgresql+psycopg://...` |
| `DATABASE_URL_ASYNC` | Python `.env`; GitHub Actions secret for workers | Same database, `postgresql+asyncpg://...` |
| `ODDS_API_KEY` | Python `.env`; GitHub Actions secret for workers | Live bookmaker quotes |
| `ANALYTICS_DATABASE_URL` | Python `.env` for hosted workers | Writable PostgreSQL audit/exposure storage; unset uses local SQLite. Actions sets this from `DATABASE_URL`. |
| `DATABASE_URL` | Vercel production environment | Server-only connection using a dedicated read-only database role, `postgresql://...` |
| `VERCEL_TOKEN` | GitHub Actions repository secret | Project-scoped deployment token |
| `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID` | GitHub Actions repository variables | Vercel team/project identifiers |
| `DATA_PIPELINE_ENABLED` | GitHub Actions repository variable | Set `true` only after migration, backfill, and live-data checks |
| `PUBLIC_DATA_PIPELINE_ENABLED` | GitHub Actions repository variable | Enable verified public-only Kalshi/schedule collection and daily stat refresh without supplying `ODDS_API_KEY` |
| `ODDS_DAILY_CREDIT_LIMIT` | GitHub Actions repository variable | Shared daily provider credit ceiling; 20 |
| `ODDS_ROLLING_CREDIT_LIMIT` | Worker environment / GitHub Actions repository variable | Shared ceiling across 31 UTC dates; 450 |

Optional Python settings are documented in `.env.example`: bankroll, Kelly multiplier, vig method, and experimental adjustments (off by default). Never use `NEXT_PUBLIC_` for credentials. Local `.env` files are not automatically uploaded to GitHub or Vercel.

The Vercel role needs SELECT only on `dashboard_snapshots` and the `dashboard_gamelogs` view; access to underlying game-log tables is denied. It does not need write or migration privileges. Keep owner/migration, restricted worker and read-only dashboard credentials separate.

## Data operations

For a new database, migrate and backfill history before its first scan. Existing production history is already populated; do not repeat a backfill to refresh the dashboard:

```sh
uv run python -m sportsbet.refresh --sport both --backfill
uv run python -m sportsbet.refresh --sport cfb --backfill
```

`refresh` selects season years from the current date, uses regular-season samples, and upserts stats to apply provider corrections. Initial NFL and CFB backfills cover three season years; NBA covers current/prior season. Daily refresh covers the active season. NFL schedules must be present for pre-game cutoffs. CFB history comes from the public versioned SportsDataverse ESPN player-box and schedule releases and needs no additional API key. CFB uses exact ESPN athlete/game IDs and never reads NFL player tables.

The **Live paid market data** Actions workflow offers `daily`, `monitor`, `public_daily`, `public_monitor`, `scan`, `watch`, `refresh`, and `backfill` dispatches. With `DATA_PIPELINE_ENABLED=true`, the 12:17 UTC daily run and 00:19, 16:19 and 20:19 UTC scan attempts include NBA, NFL and CFB (`all`). Free NFL history/NGS recovery is scheduled for 10:29 UTC on Tuesday and Friday. GitHub scheduling is best-effort. Scans share a persistent 20-credit daily limit, 450-credit rolling limit and recommendation-exposure ledger. Keep the staged pregame reserve enabled and use only existing free API-key quota; do not purchase credits, activate billing, raise these limits or clear usage records. No redundant quote collection is needed to refresh the dashboard. Published quotes older than five minutes cannot recommend a stake. A completed worker with partial provider/model coverage leaves a GitHub warning and keeps the published dashboard state degraded; crashes, configuration errors, schema drift, and evidence-scan failures still fail the workflow.

Each successful scan also publishes a bounded pregame pick board from immutable accepted prediction rows. Before one hour to kickoff, the board retains the newest approved capture per player and labels its recorded price for repricing. Exactly 60 minutes before kickoff, that selection freezes; captures after the cutoff and all in-game lines are excluded. The separate **Past results** view starts only with these prospective records and shows a win, loss or push only after the existing source-bound final-stat verifier reproduces it. Missing or unverified results, including voids without reproducible final-stat evidence, stay pending. The public API recomputes record identities, lock times, eligibility, totals and win rate before displaying them.

The public website only reads results. It cannot start scans or spend provider credits. The older `scan_game_ev.py` remains a local NBA CLI; use `sportsbet.scan` for durable hosted snapshots. Paid discovery and event responses are retained in a private, hash-verified PostgreSQL cache for five minutes. Database leases coalesce concurrent workers, and an event response is cached before modeling so an interrupted run can resume without purchasing the same response again. Cache reuse never extends the five-minute quote-eligibility rule.

## Model and metric contract

- NBA uses `empirical-jeffreys-v4`; NFL uses `empirical-jeffreys-v4-nfl-history-v1`; CFB uses `empirical-jeffreys-v4-cfb-history-v1`. All use the shared finite-sample estimator for per-game prop outcomes. The NFL/CFB versions admit authenticated explicit receiving supplements under their separate frozen history policies. Older forecasts retain their original model version and evidence; version-specific evaluations remain separate. The estimator preserves observed push mass and uses a fixed Jeffreys half-count for decided Over/Under outcomes, preventing exact 0%/100% forecasts from finite histories. NBA matchup/availability cohorts below the 20-observation signal gate fall back to the same cutoff-safe rolling window. See [model and validation details](docs/model-validation.md).
- Free NFL Next Gen Stats are ingested from nflverse with raw-file and row commitments, an exclusive pregame cutoff, and a bounded local cache. Valid tracking metrics appear as explanatory evidence only; the existing experimental probability adjustment remains disabled. See the [Next Gen Stats evidence contract](docs/next-gen-stats-plan.md).
- Target-date queries use only earlier game dates; the most recent 40 qualifying games are selected after filters. Missing or ambiguous player identities are skipped.
- Quotes must match player, event, market, line and Over/Under side. Synthetic PrizePicks payouts are not treated as bookmaker prices.
- `ev_pct` is probability edge, displayed in percentage points. `expected_return` is expected net return per unit stake at the quoted payout, including push refunds. Dollar expected profit is stake times expected return.
- A prop recommendation requires the requested side's 95% interval to clear the push-adjusted break-even probability. Fractional Kelly uses that interval's lower bound and the actual price; the displayed point expected return remains the model estimate. Missing, invalid, or overlapping uncertainty is audited without a recommendation. Exposure reservations are durable, atomic, and capped across rescans; recommendations are not executed bets.
- Every successfully evaluated selection is audited, including rejected estimates. Scanner model versions from `empirical-v2` onward carry verified provider-event and normalized quote-row commitments plus an explicit generation time; advancing the current version does not remove those historical requirements. The ledger recomputes the row commitment from the retained normalized quote before accepting it into metrics. Incomplete or mismatched evidence cannot enter metrics. Missing samples, expired quotes, started events, and risk gates cannot recommend stakes.
- ROI, hit rate, Brier score, log loss, calibration bins and CLV use explicit denominators and real settlements. No result is inferred from missing data. Pending, push and void outcomes are distinct. Malformed retained payloads are excluded without suppressing the remaining cohort, and malformed outcomes stay unverified and pending. Recommendation-only replay requires literal acceptance plus a positive recorded stake no larger than the 5% reservation ceiling.
- Hit rate and each populated calibration bin include a nominal 95% Wilson interval, and reports include fixed 10-bin calibration error. Reports also provide deterministic 95% game-cluster robust t intervals for ROI, hit rate, Brier score, log loss and CLV when at least two distinct game IDs are available. These allow arbitrary dependence among selections within a game; they do not adjust for the same player appearing across games. The point estimates remain available alongside the intervals.
- Hosted performance snapshots are filtered to the exact model version used by the scanner. The dashboard displays all eligible forecasts at unit stakes separately from accepted recommendations at their recorded stake fractions; unavailable recommendation results remain unavailable. The audit CLI can still inspect another explicit version or the combined history.
- The public metrics API validates cohort identity, count relationships, numeric bounds, calibration structure, model identifiers and complete cluster fields, then returns a fixed allowlist. Internal snapshot fields and stored explanatory text never cross that boundary. Older snapshots may omit newer derived intervals; the API reports those fields as unavailable until a worker publishes a current report.
- Daily grading examines only the bounded dates supplied by the schedule/catch-up planner. It requires an exact final ESPN schedule team/date match, exactly one player-ID/stat match, and the stat row's team to be one of that game's participants; the observed ESPN-to-nflverse aliases `LAR`/`LA` and `WSH`/`WAS` are explicit. Daily modes always use the previous seven Eastern dates and add at most seven unresolved older dates per run from a bounded 30-day ledger window, oldest first; monitor modes retain the current three-day schedule window. The dashboard receives only yesterday/today/tomorrow even when grading uses older evidence. New NBA.com and nflverse rows carry a canonical batch commitment and a reproducible typed settlement-row hash; ESPN fallback rows retain the raw-response hash and add the same row hash. The current NFL hash commits passing, rushing and receiving yards plus receptions. Legacy NFL hashes remain valid for the three yard markets, but cannot settle receptions because they did not commit that value. Grading recomputes the row hash and retains the canonical schedule/stat evidence with provider, both hashes, observation time, stat-row identity, actual value, and final schedule identity. Performance reporting re-hashes that retained proof and recomputes the outcome from the exact stat, line, and side. Missing, manual, legacy, tampered, pregame, future, DNP, ambiguous, and nonfinal evidence stays pending. Canonical batch commitments bind normalized ingested records but cannot authenticate provider origin or replay unavailable raw provider bytes. This is observed-stat backtest grading; it does not confirm a sportsbook account settlement or cross-venue rule equivalence.
- Brier reports include fixed 0%, 50%, and 100% probability benchmarks plus the positive-outcome count on exactly the model-scored cohort. These expose class imbalance without fitting a reference to held-out labels. In unpriced Over-threshold checks, 0% means always Under and 100% means always Over. No scored forecasts means unavailable benchmarks, not zero error.
- Generic NFL play-success probability cannot be substituted for game-win probability. Experimental pace/rest/kinematic adjustments default off.

To export prediction IDs or record manual audit outcomes:

```sh
uv run python -m sportsbet.ledger --list
uv run python -m sportsbet.ledger --settlements outcomes.json
uv run python -m sportsbet.ledger --recommendations-only
uv run python -m sportsbet.ledger --model-version empirical-jeffreys-v4
```

`outcomes.json` maps prediction IDs to `true`, `false`, `"push"`, `"void"`, or `null`. Manual CLI settlements retain the input file hash for audit but stay unverified and cannot enter hosted performance metrics. Hosted metrics snapshots refresh on the next successful daily or scan worker run.
Reports retain the earliest eligible prediction per selection within the chosen
cohort. Audit timestamps require explicit timezones; conflicting retries cannot
replace recorded predictions. ROI is hypothetical recorded-stake replay, not
realized account profit. Model-version filtering keeps comparisons reproducible.
Closing-line lookup loads only the report cohort's exact quote identities in
bounded batches; timestamp and immutable selection validation still fail closed.

## Verification and deployment

Kalshi, sportsbook hedge, and PrizePicks entry analysis now share a separate
`market_analysis` LangGraph route with explicit payoff states, fee/capacity gates,
and bounded integer-lot optimization. See [market analysis architecture and research](docs/market-analysis.md)
for the read-only Kalshi collector, typed input contract, replay commands, and
remaining integration limits. These scenario results are not executed bets.

All commits and workflows belong to https://github.com/rahulp7801/agentic-sports-forecaster. Work on feature branches, open a PR, then merge to `master` after required checks pass. Direct pushes and protection bypasses are prohibited. Production jobs only run from `master`.

Historical quote replay requires explicit input; it never generates example wins or prices:

```sh
uv run python -m sportsbet.quant.backtest --snapshots-file quotes.json --outcomes-file outcomes.json
# Or read recorded database quotes:
uv run python -m sportsbet.quant.backtest --database --outcomes-file outcomes.json
```

Quote rows require unique `id`, `game_id`, `sportsbook`, `market_type`, `outcome_name`, `price` (American), and timezone-aware `snapped_at`/`game_start_time`. Props additionally require `player_name` and `line`. Outcomes map the earliest snapshot ID for each exact selection to `true`, `false`, `"push"`, `"void"`, or `null`. Optional `model_probability` requires a `model_version` and timezone-aware `model_generated_at` no later than the entry quote; include `push_probability` for push markets. Missing probabilities cannot produce calibration. Optional `stake` defaults to one unit.

New player-prop rows must also contain a valid `Over`/`Under` side and a quote
time strictly before game start. The database enforces this for new writes with
an unvalidated check constraint, so historical incomplete rows remain preserved
but cannot be mistaken for replayable quotes.

The scheduled scanner appends each complete provider quote batch before it runs
the LangGraph model. If that archive write fails, the event cannot publish model
output. This builds a point-in-time dataset from future scans; it does not repair
or infer fields for old rows, and collection must remain disabled until its
credential and quota are ready.

After modeling, the scanner validates and writes the event's prediction audit
rows in one atomic database transaction. An immutable-evidence conflict rolls
back the event batch, and no partially persisted event can be published.

Reports include input hashes, sample coverage, and an explicit evaluation scope. Empty usable datasets exit unsuccessfully with null performance metrics. Replay evaluates the supplied selections; it does not rerun the current model historically or establish profitability. Unit-test fixtures verify arithmetic only.

CI runs the Python suite, dependency audits, frontend metric/access tests, TypeScript/build checks, and an isolated PostgreSQL service for migrations, concurrency, stat upserts, and actual NFL/NBA graph SQL. On protected `master`, the production-schema job waits for every test/security gate, exposes the owner-only `DATABASE_MIGRATION_URL` secret to the migration step, verifies the exact head through the restricted worker `DATABASE_URL`, and only then permits the Vercel deployment. Scheduled collection uses that same read-only exact-head check; workers cannot change schema. The post-deploy gate requires public market, schedule, and game-log endpoints whenever public or full collection is enabled; paid signal, metric, scan, and prop-screen endpoints become mandatory with full collection. Vercel's root directory is `frontend`; automatic Git deployments are disabled so they cannot bypass CI. The CLI uses direct deployment because `vercel pull` currently rejects project-scoped tokens during team lookup.

```sh
uv run pytest -q
cd frontend
npm test
npx tsc --noEmit
npm run build
```

PostgreSQL tests require `SPORTSBET_TEST_DATABASE_URL` pointing to a **disposable** database. Tests never fall back to the runtime database. Pytest stores generated temporary files and cache under ignored `.local/` by default. `both` means NFL+NBA; `all` includes CFB and is used by the enabled scheduled daily/scan workflow. All three sports share the same 20/450 limits and pregame reserve.

## Readiness still requiring evidence

Read-only market monitoring and reproducible observation replay:

```sh
uv run python -m sportsbet.market_watch --sport nfl --game-limit 20 --publish
uv run python -m sportsbet.market_watch --replay .local/market-watch/CAPTURE.json
uv run python -m sportsbet.ingestion.prizepicks --sport nba
```

Replay checks the evidence digest and recomputes comparisons without network
requests or publishing. A comparison mismatch exits with code 2; preserve the
original archive and investigate the computation version before using that
report as validation evidence.

The dashboard's Arbitrage view reads published market observations. The monitor
captures one US sportsbook h2h request per sport (one budgeted Odds API credit),
up to 20 Kalshi games within seven days by default (configurable up to 40), and
one PrizePicks projection page. Kalshi discovery follows at most three pages of
500 milestones, then inspects at most three active markets per selected game.
Coverage reports discovered, inspected, quoted and failed games; discovery or
sampling limits remain explicit. A failed event or market preserves other valid
observations. It also reports bounded open player-prop inventory for four core NFL
and three core NBA series, linked only through structured milestone event IDs.
The private worker handoff retains those exact prop quotes and public Kalshi fee
terms for sportsbook comparison. The public prop-screen API exposes only fresh,
exact, non-executable gross gaps and validated one-contract fee-cost scenarios;
it never reports fee-adjusted or realized profit. Aggregate counts remain coverage
evidence. Quote freshness uses each comparison's oldest leg, not collection
completion time. Team matching uses captured
Kalshi structured targets, an ESPN team directory, and exact home/away/start
agreement. Matching names does not establish settlement equivalence. Gross gaps
exclude fees and tie/void scenarios; all comparisons remain unverified and no
orders are supported. PrizePicks HTTP 403 remains an access limitation, never a
reason to substitute synthetic odds. Successful PrizePicks archives commit the
canonical raw JSON and each normalized projection with reproducible SHA-256
hashes and one provider observation time; tier labels remain unpriced metadata.

Daily prop scans publish per-league coverage at `/api/scans`: attempted/completed
games, missing estimates, budget exclusions, failures, and completion time. A
provider/model failure is isolated so other games and the other league continue.
The public status derives unresolved player-history selections and unavailable
model estimates from the validated selection/request/estimate funnel; impossible
or falsely complete count relationships fail closed.
Saved attempt times rotate limited credits across games and leagues; a successful
empty slate differs from a failed or interrupted scan. The dashboard marks old
scan reports stale and refreshes the signal ticker every 30 seconds. This is
budgeted coverage, not a promise that every available market is scanned.

GitHub's **Live paid market data → daily** operation runs a deterministic LangGraph workflow:
history refresh and market collection run independently, then eligible prop scans
run after both finish. A failed history refresh blocks that league's prop scan.
The `monitor` operation refreshes market observations and requires a
successful history refresh within 36 hours before running props. Market collection
continues when history is unavailable; interrupted refreshes still block props.
Each full run requests one budgeted sportsbook h2h snapshot per league before
props use the remaining daily/rolling allowance. Kalshi and PrizePicks collection
continue when that allowance is exhausted, and budget omissions remain degraded.
Daily and monitor evidence is secret-scanned and remains on the ephemeral runner
filesystem. These workflows do not upload raw evidence as Actions artifacts or
releases and do not create a durable raw backup.
A completed refresh records a successful ingestion attempt; it does not
prove that the upstream provider has supplied every recently completed game.

For an explicitly planned collection run, the local equivalent is `uv run python -m sportsbet.daily --sport all --mode daily`; it shares the same quota and must not duplicate scheduled collection.
Per-stage results are persisted for diagnosis; degraded coverage makes the worker
exit unsuccessfully. Manual `scan` remains a maintenance operation that bypasses
the refresh-age gate. Production daily and three pregame scan attempts are enabled. For a new deployment, verify hosted database access and a manual production run before enabling its schedule.

The independent `public_daily` and `public_monitor` operations use the same graph
without sportsbook requests or prop recommendations. Both publish ESPN schedules
and bounded public Kalshi observations; `public_daily` also refreshes NBA/NFL
history. Unrequested venues and partial sampling remain explicit. An `observed`
public run means the requested collection succeeded, not full market coverage or
season readiness. Provider failures still exit unsuccessfully.

After both manual public operations pass, set the repository variable
`PUBLIC_DATA_PIPELINE_ENABLED=true`. The independent **Public market data**
workflow attempts `public_daily` at 12:07 and 13:37 UTC; its other slots
attempt `public_monitor`. The 16 scheduled captures are 90 minutes apart across
UTC. It has its own concurrency queue, receives only the restricted database
credentials, and does not reference the Odds API or Kalshi trading secrets.
GitHub can delay or drop scheduled runs; the dashboard marks the snapshot stale
when the 90-minute freshness limit is crossed. The reduced private-hosted
cadence leaves room under a $0 account budget at observed typical job durations,
but does not guarantee available monthly minutes or continuous freshness. The separate **Live paid market data**
schedule depends only on `DATA_PIPELINE_ENABLED=true` and retains the paid
provider path. The public flag cannot enable sportsbook, PrizePicks, prop scans,
or paid polling. For non-CFB public jobs, readiness verifies exact published
snapshot receipts through restricted database reads, then accepts either the
owner-only response contract or verified containment of live routes (403 and
`no-store`). Neither contract proves an authenticated owner session. CFB uses
its separate exact published-slate receipt check; its raw collection evidence
remains on the runner.
Clear the public flag to stop the public schedule.
Collection credentials are step-scoped: checkout, tool setup and secret scanning
do not receive database or provider secrets. Snapshot-receipt verification
receives restricted database credentials; it does not repeat quote collection.

Public API success responses keep `Cache-Control: no-store` for browsers while
using a Vercel-only CDN lifetime: 30 seconds for actionable prices, 60 seconds for
pipeline/schedule status, five minutes for recorded research, and 15 minutes for
metrics and game logs. A separate 60-second Next server-data cache coalesces
database misses across requests. Error and rejected-input responses are never
cached. UI polling refreshes the live shortlist without reloading the larger
research archive; the Players archive refreshes every ten minutes or on demand.
These controls reduce future Supabase database egress but do not reset usage that
has already accrued in the current billing cycle.
Clean evidence passes the credential/secret scan and remains on the runner;
passing the scan does not authorize publication of future raw research evidence.
GitHub's periodic schedule remains unsuitable for continuous or low-latency arbitrage monitoring;
the dashboard continues to identify stale quotes between captures.

The public market API validates sport, source status, coverage partitions,
timestamps, identity and complementary cost arithmetic, then returns only the
fields rendered by the dashboard. Evidence digests, fee accumulators, modeled
fill ladders, internal calculation legs, and profit/execution fields remain in
worker evidence and do not cross the public boundary.

Paid requests share both a daily ceiling and `ODDS_ROLLING_CREDIT_LIMIT` (default 450
credits across 31 UTC dates), enforced atomically in the persistent ledger. This
counts this application's reservations, including failed requests, not usage by
other clients of the same API key or the provider's billing cycle. The deployed
policy is 20 daily and 450 rolling credits from existing free API-key quota.
Coverage is limited by that allowance. Do not buy credits, enable billing or
change these limits to make a scan run. Never clear usage records to reset a budget.

GitHub's **Live paid market data → watch** operation publishes approved dashboard
snapshots. Raw evidence remains on the ephemeral runner filesystem, with no
artifact or release upload and no durable raw backup. Offline replay requires a
separately retained, authorized local archive; it checks the capture hash without
network access and does not infer fills or returns. Scheduled watch polling is
not enabled. The existing 30-minute schedule is unsuitable for short-lived arbitrage.

Hosted credentials must use restricted roles from `python -m sportsbet.db.access`:
the dashboard receives only the reader's `DATABASE_URL`; the worker receives
its own `DATABASE_URL` and `DATABASE_URL_ASYNC` as repository secrets. Keep owner
credentials local. The worker can append provider quote snapshots and use their
ID sequences, but cannot update or delete that immutable evidence. For IPv4-only
Vercel/GitHub runners, use the provider's exact
Supabase **Session pooler** host and role/project username, with verified TLS;
the local direct IPv6 endpoint cannot serve these runners. Never commit generated
credentials or private keys.

The hosted game-log browser reads `dashboard_gamelogs`, a restricted view of public
NBA/NFL statistics (migration 0012). It cannot read the underlying stat tables or
prediction audit. Local Next.js development also requires a database URL with
permission to read this view. Displayed over frequency excludes missing stats and
ties and applies only to the shown rows; it is not a model performance metric.

Hosted schedules come from worker-published ESPN snapshots, refreshed by daily
and monitor operations. Missing, failed, wrong-date or older-than-90-minute
snapshots return unavailable status. The browser does not rely on Vercel reaching
the upstream schedule service. Hosted NBA and NFL refreshes have completed, but
each current run still fails closed if its league refresh is unavailable.

Free historical outcomes can be collected and used to verify the actual graph:

```sh
uv run python -m sportsbet.ingestion.espn_history --sport nba --start 2026-01-28 --end 2026-01-28 --output .local/history/nba
uv run python -m sportsbet.quant.walkforward --dataset .local/history/nba/dataset.json --prop points --threshold 20.5 --output .local/history/nba-report.json
```

The collector caches ESPN final box scores with source URLs, retrieval times and hashes; requests cover at most 31 days at a time. `walkforward` requires the corresponding PostgreSQL history and runs the same LangGraph quant nodes used by scans. Its threshold is an explicit research benchmark, not an invented sportsbook line. It reports excluded identities, calibration, dataset/code hashes, and null ROI/CLV.

The site and protected CI/CD deployment are live. Supabase is migrated with
separate restricted worker and read-only dashboard roles, NBA history is
preserved, and 2023-2025 NFL stats are backfilled. Public-only hosted monitoring
has replayed exactly against production. Full sportsbook collection still needs
verified Odds-key rotation, a suitable quota, and measured slate coverage; the
GitHub scheduler has not demonstrated reliable 30-minute cadence.

Venue-specific settlement equivalence, robust historical injury/roster context, NFL game-log presentation, full-slate refresh coverage, and out-of-sample calibration/profitability remain unfinished. Maintain current findings and constraints in `CLAUDE.md`.
