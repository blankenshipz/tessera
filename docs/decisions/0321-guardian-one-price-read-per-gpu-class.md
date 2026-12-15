# ADR 0321: One guardian price read per GPU class

## Status

Accepted (guardian part). No schema, migration, setting, reply shape or digest change; the 5 s
price freshness rule and every fence are unchanged. Takes effect when the guardian (the Salad safety service) is restarted; control, the executor and the runtime image are unchanged and need no restart for it.

## Upgrade, mixed versions and rollback

- **Restart.** Guardian only. The shared price is memory only; after a restart every caller reads
  for itself until the first loop pass refreshes it.
- **Mixed versions.** Nothing outside the guardian sees the change.
- **Rollback.** Restart the previous guardian; there is no setting and no stored state.

## Context

Every caller of the guardian's published-rate read made its own Salad request: the loop every
5 s per frame, every driver heartbeat, and `ready`, `bind`, `begin-once` and `reserve`. With
several running frames of one GPU class these reads repeat the same published figure.

## Decision

- The service keeps a memory-only shared price per key (organization, normalized GPU class,
  priority, and the resources the read checks against the class bounds). An entry is
  `(price, observed_at)` and is written only by a successful rate read.
- Every rate read returns the entry while `0 <= now - observed_at <= PRICE_SHARE_SECONDS` (3 s),
  after the same local credential check a read makes; otherwise it reads as before.
  `PRICE_SHARE_SECONDS + 2 <= 5` is asserted, so a shared price is never judged stale by the
  unchanged 5 s freshness check in `_budget`.
- Each loop pass, before the frames, reads once per key in use (frames not closed, settled or
  already stopping) whose entry is older than `PRICE_REFRESH_SECONDS` (2.5 s), using the pass's
  rate retry window.
- A failed refresh stores nothing. Its failure (transient or deterministic) is replayed once,
  within 3 s, to the next price read of the frame whose read it was, so that frame is
  tolerated or fenced exactly as its own read would have made it, and its read is never
  retried twice in one pass. Every other frame of the class reads for itself. (The design
  said every frame reads for itself; that let a one-off failure on the refreshing frame go
  unseen and doubled its retries, so the refreshing frame keeps its own outcome instead.)
- CPU-only routes have no key and never use the shared price.

## Unchanged

The 5 s freshness rule in `_budget` and `_rate_once`, `_stale_rate_tolerated` (60 s), the
fence writes (`budget_fenced` is never cleared), the per-frame stored rate and accrual,
`reserve_rate_refusal`, the per-frame 5 s rate cadence and the per-pass retry window. No
setting is added; the unseen-run gap and every reply shape are unchanged.

## Consequences

About 24 price reads a minute per GPU class in use instead of per machine, plus none from
heartbeats and admission calls in healthy conditions. A credential refusal or a new price is
seen at most 3 s later by a caller that hits the shared entry than by one that reads; the
local credential check still runs on every hit, and a new price still fences every frame of
the class when its refresh lands.
