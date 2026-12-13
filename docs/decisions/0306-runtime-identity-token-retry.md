# ADR 0306: The GPU runtime retries its identity token and says why it failed

## Status

Accepted (runtime part). Source change to `workloads/gpu_runtime_v1/runtime.py` and the
control-side container-log parser only. No image is built or pinned here, and no profile or
image pin changes; the change takes effect only when a later, separately reviewed image is
built, pinned and rehearsed. No schema name change, no migration, no spec, plan or contract
digest change. Replaces the "Runtime (next image)" item deferred by
[ADR 0300](0300-salad-exit-before-custody.md).

## Context

Before its first custody call, the runtime fetches its identity token from the instance
metadata service (`169.254.169.254`, `GET /v1/token`). It made one try with a 5 s limit and no
retry, and any failure exited 1 with the status line
`{"schema":"tessera.gpu-runtime-status.v1","status":"failed","reason":"custody"}` and no
`step`. The provider's reference lists 200, 403 and 404 answers for this endpoint, gives no
start-up guarantee and uses a 10 s client timeout in its own example. Between Dec 12 and
Dec 13, about half of the lost launches ended with exactly this line, and the line did not say
which part of the fetch failed.

## Decision

1. `HTTPSCustody.identity()` retries the fetch on any failure. The fetch has no side effect,
   so a retry cannot spend a claim or write anything:
   - each try waits up to `IDENTITY_TRY_SECONDS` (10 s);
   - between tries it pauses `IDENTITY_PAUSES` 1, 2, 4, 8 s, then 8 s for every later pause;
   - the whole fetch stays inside `IDENTITY_BUDGET_SECONDS` (90 s) from its start and inside
     the custody deadline. It never starts a pause that would end at or past that bound.
   The same bounded retry covers the token refresh before upload and input reads, which is
   still bounded by the custody deadline.
2. Every token check is unchanged: a 4096-byte reply cap, a 200 status, the three-part
   token shape and its 1000-character cap, a base64url claims part, an integer `exp` later
   than the wall clock. The expiry is still only a refresh hint; the guardian verifies the
   token.
3. The final failure is still `Failure("custody")`. It also carries one closed `detail` token
   from the last try:
   - `identity_refused`: the connection failed (refused, reset, unreachable or cut off);
   - `identity_timeout`: a try timed out, or no time was left for one;
   - `identity_status`: the service answered with a status other than 200;
   - `identity_shape`: the reply was too large, not JSON, or not a well-formed token;
   - `identity_clock`: the token's `exp` was not later than the container's wall clock.
4. The status line adds the field `detail` next to `reason` only when it is one of these
   tokens. Existing fields keep their meaning; a line without an identity failure is
   byte-for-byte as before. The guardian failure report (`/v1/workload/failed`) is unchanged.
5. `MIN_CLAIM_SECONDS` is kept: after the custody client is built (and so after any identity
   wait), the runtime checks again that at least `MIN_CLAIM_SECONDS` remain before it spends
   the claim, and otherwise fails with `deadline` before the claim, as the earlier check does.
6. Control's container-log parser (`salad_container_log`) keeps a `detail` token only when it
   is one of the five; any other value, or a non-string, is dropped. Old lines parse to the
   same values and re-encode to the same text, so existing tail digests are unchanged. No
   classification reads `detail` yet; it is evidence for diagnosis.

## Safety

- No new authority: the retry fetches the same token from the same local endpoint, with no
  unauthenticated fallback, redirect or environment lookup.
- Bounded: at most 90 s before the claim, within the stage's own run limit. A run whose
  token never arrives ends `custody` with a reason, as before, only later.
- No secret or provider text reaches the status line: `detail` is a closed token.
- Clock and sleep are module hooks (`IDENTITY_CLOCK`, `IDENTITY_SLEEP`) so tests use a fake
  clock and no network.

## Deploy

Nothing deploys from this commit on its own. Control picks up the parser change on its next
restart. The runtime change needs a new image, a pin and a rehearsal, each with its own
approval.
