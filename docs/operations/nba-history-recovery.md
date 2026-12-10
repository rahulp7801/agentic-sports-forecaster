# Recover a pinned NBA historical gap

Use this maintenance path when the official NBA history request is unavailable and the existing seven-day ESPN fallback refuses a gap older than its window. The normal fallback remains unchanged: incomplete older history must not be reported as a successful refresh.

The **NBA history recovery** Actions workflow is manual, owner-only and restricted to the default branch of this repository. It uses a standard public-repository runner and existing database credentials. It receives no sportsbook or trading credentials, performs no quote collection or scans, and creates no recurring schedule or raw artifact upload.

Start with the structured history-gap diagnostic from an actual run. Review the season, exclusive past cutoff, exact schedule-asset hash, missing game-ID membership hash and maximum number of games. The default `apply=false` validates this plan without requesting final summaries or writing stats. If a pin, admission, membership or limit differs, stop and review the new plan; do not enlarge the scope simply to make it pass.

Only `apply=true` requests the identified missing historical finals. Each source must pass the existing crosswalk, schedule, final-boxscore and participant checks. Collection is bounded, and the whole batch must validate before writes. A transaction rechecks the exact missing membership and retains official NBA precedence and participant protection; any race or incomplete result rolls back.

A successful receipt covers only the pinned pre-cutoff gap. It does not publish `refresh:nba` success, prove current-season completeness, admit a pick or recreate original frozen-model evidence. Observation times remain honest; recovered data cannot be backdated into an earlier forecast. Subsequent ordinary history validation must still pass independently. The frozen model, evaluation version, original cohort, qualification thresholds, pregame anchors, quota limits and staged reserve remain unchanged.

For a local operator, the equivalent plan is:

```sh
uv run --locked python -m sportsbet.ingestion.nba_history_recovery \
  --season "$SEASON" --before "$BEFORE" \
  --schedule-sha256 "$SCHEDULE_SHA256" \
  --missing-game-ids-sha256 "$MISSING_IDS_SHA256" \
  --max-games "$MAX_GAMES"
```

Add `--apply` only for the reviewed exact plan. A separately supplied local source package must be explicitly hash-pinned and reparsed; it is not trusted merely because it exists. Raw recovery packages stay local. GitHub-hosted runner storage is ephemeral, and this workflow creates no durable raw backup. No package may be uploaded or published under the existing repository-content approval.
