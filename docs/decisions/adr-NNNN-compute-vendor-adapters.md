# ADR NNNN: Compute vendor adapters

## Status

Proposed. The number is a placeholder and is assigned when the change lands. No schema change
(stays 102) and no migration. It adds a layer below the provider interface of
[ADR 0040](0040-multi-stage-multi-vendor-campaigns.md) and follows the plugin pattern of
[ADR 0199](0199-research-connectors-and-dated-rows.md).

## Context

ADR 0040 made the campaign runner vendor-neutral: a stage names a provider, and a plugin can add
one. What a rented-GPU API must do underneath that (launch without duplicates, report state and
cost, stop and delete, price a launch, refuse past a cap) exists once, inside the Salad modules,
joined to Salad's group model and guardian. A second vendor would have to repeat it, including
the parts where a mistake costs money.

The vendors differ in ways that matter for safety. RunPod's v2 API has an idempotency key, a stop
time the vendor enforces, and exit codes. Vast.ai has none of the three. A common contract has to
make such differences visible rather than hide them.

## Decision

1. **Two levels.** A *compute provider* stays what a campaign names. A *compute vendor* is an
   adapter for one company's API and knows nothing about campaigns. Salad is not moved.
2. **One protocol and one call path.** Adapters implement `ComputeVendorAdapter` and declare
   capabilities from a closed list. Other code calls `compute_vendor_ops`, which owns ordering,
   receipts and read retries. A mutating request is never retried.
3. **Idempotent launch by derived token.** The workload name comes from the vendor, attempt,
   ordinal and spec. A launch looks that name up before it creates. After an ambiguous create the
   caller reconciles, and absence takes two spaced empty reads. A list that is truncated or
   unfiltered proves nothing and is an error.
4. **A spend gate that fails closed.** Rates are decimals, exposure is rounded up to the deadline
   plus a stop margin, and comparisons are in whole cents. An unknown price, a stale quote, a
   missing cap or an unbounded duration is a refusal, in a fixed order. The adapter itself
   requires the gate's decision, and the launched rate is checked against the quote.
5. **A deadline nobody enforces needs an opt-in.** Launches on a vendor without its own stop time
   are refused until the operator sets `allow_caller_watchdog_deadline`. The Vast.ai adapter
   ships complete behind that switch.
6. **Receipts name their evidence.** They are digest-chained, written before a create, and
   `live` only when the real HTTPS transport made the call. An injected client counts as
   `synthetic`, whatever it claims.
7. **Credentials are named, not found.** An owner-only operator file names one source per vendor.
   Only the transport reads the value. Vendor objects echo the environment, so their fields are
   kept by allowlist.
8. **Vendors in order.** RunPod and Vast.ai first. Modal (no HTTP API to hold to the same tests)
   and Lambda Cloud (rents machines, not containers) come next. AWS Batch and GCP Batch come
   last, because their cost data lags by hours.
9. **Deliberately not wired.** No campaign provider, provider kind, API route or MCP tool is
   added. `compute_vendor_bridge` holds pure mappings only: an estimate is never a bill, and a
   vendor state is never success without a reported exit code of zero.

## Consequences

- A new vendor is one module and a harness that passes 28 shared checks.
- The operator CLI can price a launch, and with `--execute` run and remove one, before any
  campaign depends on the adapter.
- Tests use scripted responses, so a wrong reading of a vendor's documentation is found only by a
  live check. Assumptions that could cost money are built to refuse.
- Conservative checks remove a machine that reports a price above the quote by any amount,
  including a vendor's rounding.

## Not decided

- Where a campaign attempt keeps its binding to a vendor workload: existing delegated-step
  records or a new table.
- Who runs the watchdog for a vendor without a deadline once campaigns can use one.
- Spot launches, and what an interruption means for a campaign attempt.
- Settling Vast.ai costs from billed amounts instead of an estimate.
