# 0235 — A provider call that was not sent names why; nested admission budgets fit their bounds

## Status

Accepted. Extends ADR 0205 (unsent claims), ADR 0229 (bounded connect) and ADR 0231 (pre-claim
refusal). Adds optional result and receipt fields; no schema change and no migration. The token
vocabulary and the budget table below are a contract.

## Context

A Salad create that never left the process is reported as `request_not_sent` with status 0, so
the guardian can release its reservation after its own absence reads. Until now every such
failure looked the same:

- the bounded resolver turned a resolver error into the resolve *deadline*;
- `_request` reduced every exception to `provider_unavailable` (`timeout`, `reset` or nothing);
- `send` replaced even those tokens with the bare not-sent summary;
- the trusted server's blanket `except` after the claim returned `unknown` and logged nothing.

Three producers (the transport, the server's checks after `ready`, the guardian's settle) wrote
one identical "The create request was not sent". Failures after the claim but outside the two
rechecks (the first credential check, the credential checks after each recheck, `ready` raising)
recorded no `claim_refused`, so the attempt read `create_claimed` and waited for the route
deadline plus the lost-create margin.

Three budgets were nested the wrong way round: four or five sequential 2 s preflight reads (each
on a fresh TLS connection) inside a 3 s intent-age bound; a 12 s guardian `ready` wait inside the
5 s use-time preflight bound; and a 2 s reply-tick rule assumed to be broken by long guardian
passes.

## Decision

### Pre-send classes (`salad_presend`)

A request that fails before any request bytes are written carries a closed token (`presend`) and
the exception's **type name** (`error_type`), never its text. Both go on `ProxyResult`, on the
route receipt (`proxy_presend`, `proxy_error_type`, unknown readbacks only, and counted as
exchange fields), and on one WARNING log line.

| Token | Producer | Meaning |
|---|---|---|
| `dns_failure` | transport | the resolver answered with an error (`ResolveError` carries its type) |
| `dns_timeout` | transport | the resolver did not answer within the request deadline |
| `connect_timeout`, `connect_timeout_ipv4`, `connect_timeout_ipv6` | transport | every connect attempt still pending at the deadline (family suffix when one family was tried) |
| `connect_refused` / `net_unreachable` / `connect_error` | transport | refused; network or host unreachable; any other socket error while connecting |
| `tls_timeout` / `tls_verify_failed` / `tls_error` | transport | handshake cut by the deadline; certificate or hostname check failed; other handshake failure |
| `local_fault` | transport | our own code raised before the connect (spec serialisation, secret in payload, invalid family preference) |
| `host_resource` | transport | the host could not start the bounded resolver or watchdog thread, or ran out of memory |
| `credential_recheck` | server | a use-time credential check (or secret resolution) failed after the claim |
| `recheck_refused` | server | a use-time claim recheck refused the committed claim |
| `guardian_not_ready` | server | the guardian's `ready` raised or timed out |
| `preflight_stale_after_ready` | server | the preflight was still too old after its re-read |

A create not sent keeps reason `request_not_sent` and status 0 (the guardian's release depends on
them); its `detail` and its status-0 summary's `detail` carry the token. A read keeps its legacy
`detail` (`timeout`, `reset`) because readers branch on it, and adds `presend`. The guardian
refuses a status-0 report whose detail is not a token from this table (or None, from an older
server) and stores it with the report, so the producers stay distinct.

`tls_verify_failed` and `local_fault` are **platform faults**: no retry can fix them. The live
check names such a create `create_not_sent_platform_fault` (with `platform_fault`), and it is
never a class-fallback trigger. How the campaign budgets them belongs to the split of retry budgets
by blame: they must not spend `retry.infra_retries`.

### One flag before the provider call

`TrustedSaladServer.request` sets `provider_call_started` immediately before `transport.send`.
Any exception while it is False went through no provider call. For create and start it records
`salad_proxy.claim_refused` (now with `detail`) and returns `unknown` / `admission_denied` with
the token, which is control's one reading of a server-refused, unsent effect
(`salad_precreate.effect_unsent`). For a create it also reports unsent to the guardian with the
server's own detail. A report before any `ready` is refused by the guardian after fencing, which
puts the frame on the never-ready fast release. A failure after the flag is set keeps today's
result.

### Budget table (`salad_server.budget_table`, checked at import)

| Inner | Outer |
|---|---|
| `IPC_TIMEOUT_SECONDS` (12) | `DISPATCH_IPC_SECONDS` (12) |
| `PREFLIGHT_READ_TOTAL_SECONDS` (2) + `PREFLIGHT_INTENT_WRITE_SECONDS` (0.5) | `PREFLIGHT_INTENT_MAX_AGE_SECONDS` (3) |
| `PREFLIGHT_INTENT_MAX_AGE_SECONDS` (3) | `PREFLIGHT_MAX_AGE_SECONDS` (5) |
| `PREFLIGHT_READ_TOTAL_SECONDS` + `USE_TIME_RECHECK_MARGIN_SECONDS` (1) | `PREFLIGHT_MAX_AGE_SECONDS` |
| the same | `DISPATCH_RECHECK_SECONDS` (6), counted by the lost-create margin |
| `ADMIN_LOOP_FRESH_SECONDS` (2) | `READY_TICK_SKEW_SECONDS` (2) |

Deliberately not nested (`BUDGET_DEFERRALS`), with what happens instead of waiting:

- **`ready` inside the preflight age.** After `ready` returns, a preflight with less than the
  recheck margin left is re-read once (reads only). If it is still stale, or the re-read fails, the
  create or start is refused before any provider call as `preflight_stale_after_ready`.
- **A guardian pass inside the IPC wait.** The guardian serves one IPC per pass, so a pass longer
  than `IPC_TIMEOUT_SECONDS` times out `ready`. That is recorded as `guardian_not_ready` (refused
  and unsent), never as a standing claim.

The preflight's reads now share **one connection** (one DNS lookup, one connect race, one TLS
handshake) under one `PREFLIGHT_READ_TOTAL_SECONDS` deadline. Each read keeps its own deadline. A
completed preflight is therefore never stale at its intent.

**The 2 s tick rule.** The guardian stamps its loop tick at the end of each pass. It refuses a
request accepted more than `ADMIN_LOOP_FRESH_SECONDS` after that tick, and it accepts only after
the client has connected and sent. So every reply the guardian's own rule admits also passes the
client's rule. A long pass delays the reply; it never ages the tick.

### Live check (H-26)

The live check stamps `create_dispatched` when the create returns and `create` only when the
receipt shows a provider call. A create the server refused before its call
(`admission_denied` with a server token) raises at once (`create_refused_before_call`). It is
never polled as a group that was never asked for.

## Consequences

- The next "not sent" names its class. A slow guardian or a stale preflight no longer reads like
  a transport failure, and never leaves a standing claim.
- Changing any constant in the budget table to an inverted value fails at import.
- Every result and receipt field is optional, so an older control or guardian ignores it. Upgrade
  the safety service with control so the guardian accepts the status-0 detail. An older guardian
  already accepts any short printable detail.
