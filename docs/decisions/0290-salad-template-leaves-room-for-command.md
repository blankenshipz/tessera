# ADR 0290: A Salad argv template leaves room for the command

## Status

Accepted. Reduce-only. No schema change, no migration, and no spec, plan or contract digest
changes. Amends [ADR 0076](0076-salad-cpu-stage-adapter-and-cpu-runtime.md) (the stage
adapter's template bound).
The package allowlist is not relaxed. The unwind of a leased attempt whose package is refused
is **deferred**; see "Follow-up" below.

## Context

On 2026-12-12 smoke A3 submitted a GPU-adapted Salad stage whose `argv_template` had exactly 32
tokens: 10 fixed tokens and 22 `b64:` manifest chunks. It was submitted, approved, admitted and
leased. Then every package call failed with
`Conflict("Kubernetes workload exceeds the fixed adapter allowlist.")`. The executor retried
until its `package` step breaker opened.

The cause is an off-by-one between two bounds that were written separately:

- The adapter capped the template: `campaign_salad_adapter.MAX_TEMPLATE_TOKENS = 32`. The
  contract schema allows the same: `WorkloadContractV1.argv_template` has `max_length=32`.
- The task argv of an adapted stage is `[SALAD_COMMAND, *argv_template]`
  (`SaladRouteProvider.execution_spec`). The `kubernetes-opencode` package refuses
  `len(argv) > 32` (`runtime_packages._package`).

The submit check in `validate_stage` already limited the task argv to 32 items, but only for a
stage that is not adapted. A non-adapted stage's argv must equal `[command, *template]`, so
its template was already limited to 31 tokens. The adapted path had no such check. A template
of exactly 32 tokens passed every gate before the package, and the package then refused it on
every attempt. The refusal is deterministic: it fails the same way every time.

A second problem made this worse: the refusal does not unwind. `release_refused_unleased`
needs the grant to have no lease row at all (ADR 0212 addendum,
`releasable_unleased_grant`). Here the lease was taken before the package step failed. The
Salad row stays `awaiting_lease`, so the "refused, packaged" unwind cannot be reached either.
The attempt waits until grant expiry, then becomes `observed_unknown`.

## Decision

1. **One constant.** `models.MAX_KUBERNETES_ARGV_ITEMS = 32` is the package's bound on the
   whole task argv, with the command counted. `runtime_packages` uses it for the
   `kubernetes-opencode` check. The adapter derives its bound from it:
   `MAX_TEMPLATE_TOKENS = MAX_KUBERNETES_ARGV_ITEMS - 1`. The two values cannot drift apart.
   The value is unchanged, so the package allowlist is exactly as before.
2. **The adapter refuses a 32-token template when it expands the spec, and says why.** The
   message names the count, the bound and the reason: "N template tokens, at most 31 (the
   package allows 32 argv items including the command; …)". The adapter expands the spec at
   submit and at `validate`, so a person sees this before anything is held.
3. **The provider's submit check applies to adapted stages too.**
   `SaladRouteProvider.validate_stage` computes the task argv that `execution_spec` will build
   (`1 + len(argv_template)` when adapted, `len(stage.argv)` otherwise) and refuses more than
   `MAX_KUBERNETES_ARGV_ITEMS` items. The message names both counts and says the template may
   have at most 31 tokens. This check does not depend on the adapter, so it also catches a spec
   that was expanded by older code, or a re-run or retry spec that carries an expanded config.
   Placement runs the same validation (`_validate_provider`), so such a stage is skipped as
   `provider_invalid` with this reason and is never routed again.
4. **The contract schema keeps `max_length=32`.** Lowering it was considered and rejected:
   - Stored specs are parsed structurally with `WorkloadContractV1`, by the runner's load
     (`verify_stored_spec`), by the executor (`execution["workload"]`) and by `deploy-check`'s
     `state.stored_specs` (ADR 0214). If the schema were lowered, every stored spec with a
     32-token template, including the live smoke A3 campaign, would become
     `stored_spec_unreadable`. That campaign could then not be read or cancelled cleanly.
   - The schema's `max_length` is not part of any digest. Spec, contract and plan digests are
     taken over the serialized values, not over the schema, and no JSON schema of
     `WorkloadContractV1` is exported or digested. So neither choice changes a digest.
     Readability of stored specs is the only thing at stake, and keeping 32 keeps it.
   - The contract also describes the Salad container's argv, which has no 32-item bound of
     its own. The 31-token bound comes from the package, so it is enforced where a campaign
     stage meets the package (points 2 and 3), not in the contract's grammar.
5. **Fixtures.** No JSON under the repository (`tests/`, `examples/`, `workloads/`) has a
   template of 30 or more tokens. No stored fixture digest changes. The existing adapter,
   provider, contract and package tests pass unchanged.

## Consequences

- A spec that the package would refuse is now refused at submit, with a reason a person can
  act on: "shrink the manifest, or call the script by path from the code snapshot".
  `preflight-spec` and `validate` show the same refusal.
- The smoke A3 campaign is already stored and leased. This change does not alter it: its spec
  still parses, and its current attempt still waits for grant expiry as before. Cancel it
  (`tessera campaign cancel`). If its stage were placed again, the placement would skip it as
  `provider_invalid` instead of taking another 6-hour grant.
- The agent-sandbox profile's own 32-item check is unchanged. It has no command prefix to
  account for.

## Follow-up (deferred): unwind a leased attempt whose package is refused

This part was not implemented. It is not small, and doing it safely means changing the lease
fence (ADR 0212: "any lease row, even an expired one, is never released"). After this ADR, no
known adapted spec reaches the package step with a deterministic refusal. But some branches of
`_package` still depend on operator state that can change after approval, for example
`max_output_bytes > operator_limits().max_artifact_bytes`. So the gap remains real. Proposed
design:

1. **A closed refusal code.** Each deterministic `Conflict` in `_package` gets a stable code:
   `package_allowlist_exceeded`, `package_capabilities_exceeded`,
   `package_profile_mismatch`, `package_sandbox_bounds`. The code goes in the 409 body.
   Refusals that do not repeat for the same spec, such as an expired lease or a lost epoch,
   get no code.
2. **The executor reports a coded refusal once and does not retry it.** When a package call
   fails with a code, the executor calls
   `_report_refusal(attempt, "package_refused:<code>", "package")`, drops its in-memory lease
   and returns. It does not raise into the step breaker. A refusal without a code keeps
   today's retry-and-breaker path.
3. **Control gets a fenced release for "leased, never packaged".**
   `release_refused_leased_unpackaged` would act only when all of these hold, re-read inside
   one write transaction:
   - the attempt has a `package_refused:*` refusal;
   - the Salad row is `awaiting_lease` with no `lease_id` and no `operation_id`;
   - the grant has no `external_operations` row and no recorded package;
   - every lease row on the grant is ended in that same transaction, by bumping its epoch or
     marking it released, so a late `package` or `record_package` with the old epoch fails.

   With no package there is no Salad create, so a 0-cent reconcile of the grant follows the
   ADR 0048 accounting. The attempt ends with a new terminal class, `failed_permanent` /
   `package_refused`, with the code as its detail. It is not re-queued, because a retry would
   be refused the same way.
4. **`reconcile-unclaimed-attempts`** would accept the same evidence for an attempt that was
   already `observed_unknown` before the fix shipped.

Each step changes a cross-component invariant: the executor–control protocol, the lease
fence, and failure classification. Each needs its own review and tests against the
lease-epoch races. That is why it is a separate lane and not part of this reduce-only fix.
