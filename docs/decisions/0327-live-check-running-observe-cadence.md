# ADR 0327: The live check spaces out provider observes while a route runs

## Status

Accepted. Ships **on** at the default. Amends the running-route rule of
[ADR 0075](0075-executor-worker-credential-cancels-own-route.md) (cadence only) and leaves
[ADR 0257](0257-stopped-route-ends-promptly-fenced-lease-stops-renewing.md),
[ADR 0266](0266-nonzero-exit-ends-live-check.md),
[ADR 0307](0307-salad-live-check-ends-on-a-fenced-stopped-group.md) and
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) rules as they are.

No control schema change, no migration, no guardian change, no image, spec, plan or contract
change. One new optional executor setting, `running_observe_interval_seconds` (5 to 60,
default 30), and one optional live-config key of the same name; a default configuration writes
a byte-identical live config. One new optional receipt counter (`running_observes_reused`,
present only once a state was reused). Takes effect when the executor is restarted; control and
the guardian need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Executor only. The setting is read when a live check starts.
- **Mixed versions.** The guardian and control do not read the setting. A live config that
  carries the key is written only when the setting is not 30, so an older executor is handed
  the key only if an operator changed the setting; restart the executor before changing it.
  A receipt without `running_observes_reused` reads as no reuse.
- **Rollback.** Set `running_observe_interval_seconds` to 5 for the earlier cadence without a
  downgrade, or restart the previous executor with the setting removed. Nothing stored needs
  undoing.

## Context

The provider's management API allows 240 requests a minute per API key. The guardian and the
executor's live check both read it, probably on the same key. One live-check observe is three
provider GETs (the dispatch preflight's group read, then the instance read's group read and
instance list read), and the post-start loop observed on every pass: every 5 s for route
windows up to an hour. That is 36 requests a minute per running route from the executor, 144
at four running routes, on top of the guardian's own reads.

Before the instance starts the loop already observes only every 30 s while heartbeating
normally, on the argument that the guardian, not the driver, decides stops and retention.

## Decision

1. After a fresh observe that affirmatively reads the group `running` (the running latch's
   exact-read test) and names no reallocation and no desired stop, later passes reuse that
   state until `running_observe_interval_seconds` have passed since that observe began.
   Default 30, bounds 5 to 60. 5 is the earlier cadence.
2. Nothing else in a pass changes. The guardian heartbeat, the cancel-requested check and the
   guardian status (evidence) read run on every pass. Each pass still counts as one poll and
   sleeps the same interval, so `max_polls`, the route deadline and every sleep are the same.
3. The next pass observes afresh when the guardian status shows any stop signal (a stop cause,
   the guardian's own record that the group stopped, a confirmed stop, retained output, a
   runtime failure before custody), when the guardian status read failed, when the observe
   failed or was skipped, and when the pass was held. Failure counters and their wall-clock
   bounds are therefore unchanged.
4. A reused state is always `running`, so it never counts toward the consecutive stopped reads
   of ADR 0307 and ADR 0315; those count fresh observes only, as before.
5. The pre-start cadence (30 s) and the stop tail's observes are unchanged.
6. The internal drive seam observes on every pass unless given the setting; the production
   entry point always passes it.

## Why no stop, charge or cap decision moves

- The guardian meters, stops and retains from its own loop and its own provider reads. The only
  executor input to its clocks is the heartbeat, which is unchanged.
- Loop exits decided from the guardian status or the clock are unchanged: retained output,
  allocation timeout, workload failure, start failure, allocation change, non-zero exit, the
  deadline, the poll bound, a requested cancel, a refused heartbeat.
- Loop exits that need a fresh provider state all describe a group that is already stopped.
  With a guardian stop signal they are at most one pass later (5 to 10 s). Without one (the
  provider stopped the group and the guardian has not recorded it yet) the first stopped read
  is at most the setting minus one pass later (25 s at the defaults); after the first
  non-running read the cadence is the earlier one.
- The executor's own stop is sent on the deadline, a terminal failure or one of those exits. A
  `running` read never triggers it, so reading `running` less often cannot delay it.

## Consequences

- Executor requests on the key fall from 36 to at most 6 a minute per running route.
- Control's stored route state (`provider_status`, the `reallocated` fence) is up to 30 s old
  while a route runs, instead of 5 s. The guardian detects a node move itself.
- Fewer observe effects are stored per route, which also eases the route's effect budget.

## Not done here

- The observe's preflight group read duplicates the group read inside the instance read. It is
  also the freshness proof the use-time claim checks for every action, so removing it changes
  the claim contract; it stays. Dropping it would take an observe from three reads to two.
- The executor does not count or rate-limit its own provider reads and does not back off on a
  429 beyond the existing retry rules.
- Whether the guardian and the executor use the same API key is a deployment fact not read here.
