# Avoid redundant NFL history writes and retain safe failure stages

The [December 13 daily run](https://github.com/rahulp7801/agentic-sports-forecaster/actions/runs/49065815683)
reported `OperationalError` / `57014` at the NFL player-stat refresh, market
publication and NBA fallback. Settlement publication reported `QueryCanceled`
with the same SQLSTATE; CFB history also failed. A snapshot-read attempt reported
`08006` through an `operation_retry` diagnostic. Subsequent snapshot verification
and contained-access verification succeeded. The workflow still failed at its
daily producer and CFB settlement steps.

These observations identify failed operations, not the failing SQL, cancellation
trigger, server load or partial effects of earlier transactions. They do not
establish that the changes below recover the database or complete ingestion.

## Write guards

The NFL player-stat writer opts into the existing null-safe unchanged-row guard.
It already preserved the first observation and source bundle for an identical
normalized replay; the opt-in also avoids that conflict's UPDATE and trigger
work. Corrections, including changes outside the core stat hash and missing old
observation metadata, retain the existing update path. Conflicting tuples can
still be locked by PostgreSQL.

Schedule enrichment keeps the existing correlated assignment and unique-game
rule. A null-safe predicate avoids rewriting a row whose opponent and venue
already match. Missing or ambiguous games still clear stale context to NULL.
The current target row supplies the team and key bindings; no separate snapshot
of the target table is joined back into the UPDATE. The comparison adds scalar
lookups, so this is a reduction in redundant writes, not a measured latency or
query-cancellation fix.

Stats and context remain in one transaction per season. A context failure rolls
back that season's writes. Completed earlier seasons and the earlier games stage
can already be committed; no all-refresh rollback or unchanged production
database claim follows from a failure.

## Redacted diagnostics

NFL failures distinguish source loading, transaction entry, stat writing,
schedule context and commit. Normalization errors still retain the outer NFL
refresh stage. CFB game-log failures gain an inner history-refresh stage before
the existing failed/blocked result is returned. These diagnostics retain only
fixed stage names, sanitized exception type and a valid SQLSTATE. Exception
identity, failure status and engine cleanup remain unchanged. SQL, parameters,
exception text, credentials and raw source data are not emitted.

## Required validation and boundaries

Disposable PostgreSQL checks cover unchanged row tuple identity and provenance,
real corrections, context changes and NULL clearing, season isolation and
rollback after context failure. Local skipped database tests are not database
evidence. Real backend, PostgreSQL, security, worker-image and CodeQL checks are
required before merge; actual hosted schema and applicable production release
gates follow merge.

Normalization, source commitments, source-observation policy, model/evaluation
versions, qualification thresholds and immutable forecast anchors are unchanged.
No ledger, frozen study, timeout, retry, collection schedule, API quota, access
policy or frontend deployment is changed. Only a later natural run can establish
its own ingestion and publication outcome. No private frozen-engine parity,
prospective performance or betting edge is established by these fixtures.
