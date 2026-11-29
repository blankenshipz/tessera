# 0229 — Provider HTTPS connects race the address families inside the request deadline

## Status

Accepted. Narrows the bounded provider transport of `salad_http` (its total per-request deadline
is unchanged). No schema change and no migration. Control, the Salad executor and the Salad
safety service may be upgraded in any order: the new `address_family` diagnostics are optional
keys that older readers never see.

## Context

A provider API name can resolve with an IPv6 address first while IPv6 is black-holed on the
operator's host: a connect to it neither succeeds nor is refused, it hangs. The bounded transport
(`BoundedHTTPSConnection`) took only the first address the resolver returned, so on such a host
every provider request spent its whole deadline (2 s for a read, 12 s for a create) on one hung
IPv6 attempt, with no IPv4 fallback at all. The symptoms were every class downstream of a failed
provider exchange: creates reported "not sent", provider reads timed out
(`provider_unavailable`/`timeout`), slow guardian reads, groups that never read settled or ready,
heartbeat silence. A host resolver setting (preferring IPv4) hides it, but the platform must not
depend on host configuration it does not own.

## Decision

1. **One connect routine** (`tessera_control.address_family`). DNS still runs in the bounded
   resolver thread. All addresses are kept (de-duplicated), ordered by the operator's
   preference, and raced RFC 8305 style in the calling thread with non-blocking sockets: one
   attempt starts, the next starts 250 ms later or at once when an attempt fails, the first
   completed connect wins, and every other socket opened for the race is closed before the
   routine returns or raises. Everything, DNS included, ends by the request's existing absolute
   deadline; no new thread is started.
2. **Operator knob** `TESSERA_PROVIDER_ADDRESS_FAMILY` in the service environment:
   `auto` (default: resolver order, families interleaved and raced), `prefer_ipv4` (IPv4 first,
   IPv6 still raced as the fallback), `ipv4_only`, `ipv6_only`. Any other value is refused at
   the safety service's startup (and by `--check-config`) and, as a backstop, makes each
   connect fail before anything is sent.
3. **Paths covered.** `BoundedHTTPSConnection` (every control, executor and safety-service
   provider request and the management-credential check), the safety service's workload-key
   (JWKS) fetch, and the operator configuration tool's provider read.
4. **Not-sent stays exact.** The connect raises only after every attempted address failed
   (`TimeoutError` when the deadline ended the race, else the last `OSError`); the transport
   marks a create sent only after a connect succeeded, exactly as before. So "the create request
   was not sent" (status 0) still means no connection was ever made.
5. **Which family connected is recorded.** `ProxyResult.address_family` (`ipv4`/`ipv6`, or none
   when the last request never connected), copied to the route receipt as
   `proxy_address_family` and to the safety service's read-failure companion event as
   `address_family`. It is a connection fact, never evidence about a provider resource; a
   receipt naming it counts as a provider exchange for the pre-create "unsent" test (fail closed).

## Consequences

- A black-holed family costs at most one 250 ms stagger per request instead of the deadline.
- When both families hang the request still ends at its deadline, classified as before.
- The GPU runtime inside the container and other non-provider HTTP clients are unchanged.
- Verified with fake resolvers, sockets and clocks and with loopback sockets; not yet run
  against the live provider.
