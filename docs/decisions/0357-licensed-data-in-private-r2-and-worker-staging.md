# 0357: Licensed data in a private R2 bucket, and worker staging

## Status

Accepted (Unreleased). Implemented in the optional packages `tessera-storage-cloudflare-r2` 0.3.0 and
`tessera-trading-historicaldata`. No core code, schema, route or tool changes. Amends
[ADR 0245](0245-platform-storage.md), whose amendment kept all licensed data of the `cloudflare.r2`
plugin local.

## Context

Licensed market archives of 100 to 200 GB do not fit the control host's disk. The owner decided on
2027-01-01 that private rented storage and rented shared compute are acceptable places for this data.
Vendor keys and control credentials must still never reach a worker, and the data must stay off
public repositories and public buckets.

## Decision

1. **An opt-in with a declaration.** `allow_licensed_data` is off by default and then nothing changes.
   It needs `bucket_access: "private"`. R2's S3 API shows neither an `r2.dev` address nor a custom
   domain, so this is the operator's statement, not a verified fact. What can be checked is checked:
   the bucket must refuse an unsigned listing before licensed data moves. No setting can name a public
   address.
2. **Unclassifiable data stays local.** The opt-in is a decision about known licences. An unknown
   connector, or a cut without recorded sources, names none, and nothing else on record could stand in
   for it, so there is no override.
3. **Copies say why they exist.** Objects stored under the opt-in carry the basis and the licence labels
   as metadata, never in a key. The plugin's audit lists licensed copies without them separately.
4. **Workers get plans, not credentials.** The control side presigns GET URLs for exactly the objects a
   stored manifest lists, for at most one hour. Presigning is in the plugin, behind the same opt-in and
   bucket check; core's `presign_ref` still refuses licensed references. Upload URLs sign
   `If-None-Match: *`, so a leaked one cannot replace an object. Each issue records whom it is for.
5. **The worker checks everything and keeps nothing.** A slice that does not fit the scratch budget or
   the disk is refused before a download; loads claim their share, with an allowance for the job's own
   files, one at a time. Every object is compared with its sha256. Scratch is removed on success, on
   failure and on SIGTERM, and a sweep removes what a killed process left. The one exception: results of
   a job that succeeded stay when they could not be published, because URLs live an hour at most and
   jobs can take longer. This side is one file that uses the standard library only.
6. **Results are not trusted.** The control side reads uploads back, compares them with the worker's
   manifest and stores them write-once with the licence labels of their inputs, or refuses all of them
   and deletes the uploads.

## Consequences

- **Core's compute admission is unchanged** and still refuses licensed inputs on `third_party_shared`
  providers for campaigns, tickets and routes. A staging plan does not pass through it, nor through the
  sealed-window check: whoever issues one decides. Joining the two needs its own decision.
  (Since [ADR 0358](0358-owner-approved-shared-compute-and-longer-upload-urls.md), core admits them
  where an owner-approved licence policy names `third_party_shared`, and upload URLs can live up to 24
  hours. A plan still does not pass through core's admission.)
- A plan is a bearer token for its slice until it expires, and its URLs show the account id, the bucket
  name and the access key id.
- `tessera storage replica-audit` is core code and does not know the opt-in, filesets or staging records;
  it reports them as findings.
- A control-side checker downloads every result once, so results cost the control host transfer and
  temporary disk, one file at a time.
- A killed worker (SIGKILL) leaves scratch until a sweep, or a load on that disk, at least 24 hours
  later.
- A presigned upload cannot limit its size. An oversized one is found when results are accepted, and is
  paid for until then. Sessions that are never accepted must be discarded by the operator.

## Alternatives

- *Scoped R2 tokens for workers.* Refused: a credential on a rented machine, and a prefix is wider than
  a manifest.
- *Check the bucket with the Cloudflare API.* It could show public addresses, but needs another, more
  powerful token. It can be added later in place of the declaration.
- *Allow licensed references in core's `presign_ref`.* Refused: it would weaken a rule other storage
  relies on.
