# 0358: Owner-approved shared compute for licensed data, and longer upload URLs

## Status

Accepted (Unreleased). No schema change (stays 107), no migration, no new route, tool or refusal code.
Amends [ADR 0245](0245-platform-storage.md) and decision 6 of
[ADR 0354](0354-governed-gpu-runtime-and-custody-tiers.md), which refused licensed data on shared
compute under every setting, and decision 4 of
[ADR 0357](0357-licensed-data-in-private-r2-and-worker-staging.md), which ended every staging URL
after an hour. Implemented in `tessera_control.licensed_inputs`, `tessera_control.licensed_admission`
and the optional package `tessera-storage-cloudflare-r2`.

## Context

The owner decided on 2027-01-01 that rented shared compute may process licensed market data when the
owner opts in, like other rented compute. Vendor keys and control credentials must still stay off
workers, and the data off public repositories and public buckets. ADR 0357 applied this to staging
plans only; campaigns, data tickets and workload routes still refused such inputs on
`third_party_shared` providers.

A staging plan's upload URLs ended with its downloads, after an hour at most. Results of a longer job
stay on the worker for renewed URLs. A container that is gone when its job ends cannot receive any, so
its results were lost.

## Decision

1. **The licence policy is the opt-in.** `compute_tiers` of a licence policy may list
   `third_party_shared`. A provider of that tier is admitted when **every** licensed label of the
   inputs has an owner-approved policy that lists it, as for `operator_dedicated`. This holds at submit,
   approve, placement, reserve and lease, for retries, for data tickets on issue and on each pull, and
   for workload routes.
2. **The default is still refusal.** A label with no policy, or whose policy is only proposed, is
   revoked, leaves `compute_tiers` out or does not list the tier, refuses the input with
   `licensed_input_refused`. So does an unregistered provider, which has no tier. `unknown-lineage`
   names no licence, so no policy can cover it. If the organization cannot be determined, the input is
   refused.
3. **Tiers are independent.** `operator_host` must be listed, and each rented tier admits only itself.
   Stored policies keep their digests and their meaning: `compute_tiers` is part of the policy's JSON,
   which no database constraint enumerates.
4. **Other checks still apply.** The policy does not replace the
   [provider trust](../provider-trust.md) setting. The provider must also be trusted with the data class,
   and its entry must allow every licensed label (`allowed_license_labels`), labels a connector declared
   in a cut included. This is checked wherever the policy is, for both rented tiers. As before, a
   dedicated machine listed without that key is not limited by label; a third-party provider is. A
   refusal here is the ordinary licence-label refusal of ADR 0113, without `licensed_input_refused`.
5. **Storage is not loosened.** Where licensed data may be *placed* is decided as before: never on a
   public or shared target, nor on a compute provider.
6. **Upload URLs may live up to 24 hours.** `output_expires`, when a plan is issued or its outputs are
   renewed, gives upload URLs a longer life than the downloads, which still end after an hour at most.
   It cannot be shorter than `expires`. Unset, nothing changes. Publishing goes by the end of the
   uploads, loading by the end of the downloads.
7. **The plan format gains one optional key.** `outputs.expires_at` is present only when uploads outlive
   downloads. Every other plan is as before, for older workers too. The worker checks the same bounds
   and the lifetime signed into each URL. With the key, an upload URL may live no longer than from
   `issued_at` to `outputs.expires_at`. Without it, and for downloads, the limit is a flat hour, not the
   plan's own `expires_at`.

## Consequences

- A policy names a tier, not a provider. One that lists `third_party_shared` covers every registered
  third-party provider; the trust setting limits which of them receive the label.
- Shared hardware is not administered by the operator. Revoking a policy stops the next admission or
  pull, but cannot retract bytes already sent.
- A snapshot with a non-public label that permits redistribution also needs a policy for shared
  compute, as it did for a dedicated machine.
- A longer upload URL is a bearer token for longer. It can only create objects under its session's own
  `out/`, never read or replace one, but its holder can send data of any size until it ends, also after
  the results were accepted or discarded.
- A worker with an older copy of `staging.py` refuses a plan with the new key (`plan_invalid`). Update
  the copy first.
- A job that outlasts 24 hours, or whose container ends before it publishes, still loses its results
  there.
- A staging plan still does not pass core's compute admission.

## Alternatives

- *A separate switch for shared compute.* Refused: the licence decides, so the decision belongs to the
  label's policy, which the owner approves and can revoke.
- *Let `operator_dedicated` include shared compute.* Refused: approved policies would then allow more
  than the owner approved.
- *Upload URLs for 7 days, the signature's limit.* Refused: nothing revokes one URL early short of
  replacing the access key. A day covers long jobs.
- *Let the worker ask for new URLs.* Not done: it needs a credential or a callback on the worker. The
  operator can still renew for a worker that is alive.

## Tests

`tests/test_licensed_shared_compute_admission.py`, `tests/test_custody_tiers.py`,
`tests/test_r2_staging.py` and `tests/test_trading_library_staging.py`. No live run on a shared provider
is recorded.
