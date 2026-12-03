# 0239 — A stage succeeds only if it produced the metrics its spec declares

## Status

Accepted. Extends the stage spec (optional fields, absent keeps every earlier digest) and the
conclusion of a stage attempt. No schema change and no migration.

## Context

A stage attempt that exited with a declared code, whose receipts and custody manifest matched,
was `succeeded`. Nothing required that any declared metric was derived, finite or in range, and
a `metrics.json` file only showed that the process wrote a file, not that the run finished (a
run killed after a partial epoch can leave one). A stop rule or gate over a metric that failed to
derive read it as `not_recorded` and the stage still succeeded. Whether a run really completed
(for example "all epochs, all evaluation splits") was checked by the operator outside the platform.

## Decision

1. `MetricSpec` gains `required` (absent, true or false), `minimum` and `maximum`. Absent
   `required` means required exactly when the spec itself reads the metric: a `gate_evidence`
   declaration, a `stop_when` rule, a `completion` clause, or any metric of an evaluation stage
   (whose scored values are its metrics). An explicit `required: false` on a metric that a gate,
   stop rule, resource limit or completion clause reads is refused at validation. A metric that only an
   approve-time unlock measurement reads cannot be known to the spec, so declare it
   `required: true`.
2. A stage may declare `completion`: up to eight clauses `{metric, op, value}` or
   `{metric, op, other}` over its own metrics (for example `epochs_completed ge epochs_expected`,
   or `eval_splits_scored eq 36`). Every clause must hold.
3. When the stage's attempt would otherwise conclude as succeeded, the runner checks the
   recorded measurements: each required metric must be recorded and a finite number (the derive
   step already refuses NaN, infinity, duplicate keys and a missing pointer; a missing value is
   `not recorded`), within `minimum`/`maximum` when declared, and every completion clause must
   hold over finite recorded values. Otherwise the attempt is `failed_permanent` with the new
   failure class `metrics_incomplete` and a detail naming the first reasons. It is a stage
   failure, never infrastructure: it uses no infra retry, no class fallback and no reroute, and
   `retry.max_attempts` does not retry it either (a permanent failure fails closed on its first
   attempt; a test pins this with `max_attempts: 2`). The platform never repairs or accepts a
   value. A value that cannot be a finite float (an integer beyond float range) is not a finite
   number and fails the same way.
4. The check runs at conclusion because measurements are derived from retained outputs after the
   provider's verdict and the admitted attempt's `resolve_attempt` step. The research-ledger
   resolution therefore still records the process's own report; the campaign stage and its
   receipt carry the verdict, and lineage is not recorded for a failed attempt.
5. Backfill (read only): `tessera campaign verify-metrics [--campaign ID]... [--overlay PATH]`
   re-runs the same predicate over the stored measurements of already succeeded attempts and
   lists those that would now fail. The optional overlay supplies, in memory only, the
   `required`/range/`completion` declarations a re-submitted spec would carry. It writes
   nothing (no rows, no events) and exits 1 when any attempt would fail.

## Relationship to ADR 0067

A metric read only by `retry.resource_limit_metrics` is not defaulted to required: its absence
still means "no limit hit", and a spent infra bound never turns a success into a failure, so
ADR 0067 is unchanged. If a stop rule, completion clause or gate also reads that metric (or it
says `required: true`), it is required like any other and its absence fails the stage.

## Follow-ups

- The research-ledger resolution (`resolve_attempt`) still shows "succeeded" for a stage that
  ends `metrics_incomplete`; the campaign stage and receipt carry the verdict. A note only.

## Consequences

- Specs that declare none of the new fields and have no gate, stop rule, completion clause or
  evaluation stage on a metric behave as before. A stage whose spec already reads a metric now
  fails when that metric is not recorded; that is the intended tightening.
- The completion predicate sees only platform-derived numbers; it is a custody and completeness
  check, not a scientific validation of a run.
- Failed attempts keep their outputs and receipts; only the stage verdict changes.
