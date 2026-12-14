# Public schema preflight diagnostics

The [scheduled run at 04:33 UTC](https://github.com/rahulp7801/agentic-sports-forecaster/actions/runs/49213123634)
failed its application-schema check before collection. Its original selection was
`public_daily/both`; collection, CFB settlement and readiness verification were
skipped. There was no application report or new readiness result to infer.
The existing traceback reported session-pool checkout and authentication-completion
timeouts. It does not establish incorrect credentials, a schema mismatch or the
underlying server/pool cause.

Wrap the same application-schema check with the existing bounded diagnostic
helper. Alembic 1.19.2 maps `current --check-heads` to
`command.current(config, check_heads=True)`. The wrapper uses that API with the
same repository configuration and application connection path. A failure emits
only a fixed operation/stage, exception class, optional valid SQLSTATE and a
generic failure line, then exits nonzero. The internal check re-raises the
original exception. A stale or divergent head still fails.
The `current_heads` stage includes Alembic's lazy configuration, environment,
connection and head-reading work; it does not identify an exact failing query.

The workflow keeps the schema step's ID, credentials, ordering and downstream
success requirements. No migration is applied by this check. Connection ports,
timeouts, retry limits, collection schedules, quota/reserve limits, access policy,
model/evaluation versions, qualification thresholds and immutable anchors are
unchanged. No frontend deployment or private-engine parity is established by
this diagnostic change. The database availability problem remains unresolved.

Validation must cover strict-head rejection, failure redaction, original exception
identity and unchanged downstream blocking. Required CI and CodeQL must pass on
the exact reviewed head; actual post-merge schema and applicable release gates
must then complete. No application refresh or quote collection is rerun to
manufacture a successful result, and no future raw evidence is uploaded.
