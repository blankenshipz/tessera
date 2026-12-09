# ADR 0262: Stage output is kept as a redacted diagnostic; every held refusal names its reason

## Status

Accepted. No schema change. No pinned-image change. Amends
[ADR 0237](0237-verified-bookkeeping-held.md) and
[ADR 0253](0253-derive-measurement-hold-and-remeasure.md) (what a held refusal records) and
the guardian's one container-log read after a non-zero exit
([ADR 0196](0196-salad-start-failure-and-events.md) amendment). No receipt
field, evidence rule, output count, budget, authority or fail-closed bound changes.

## Context

A small canary exited with code 1 after about 2.5 minutes, and nothing in custody explained it:

- the guardian's `stderr_tail` on the receipt was `{"outcome": "unavailable", "reason":
  "read_failed"}`. That token covered every failure of the one container-log read except a
  rate limit, so it could not tell a provider outage, a credential gap, a malformed answer or a
  programming error apart. The read also runs right after the guardian stops the group, and
  the provider's log ingestion can lag that stop, so an empty answer was final;
- the live check logged only `stderr_unclassified`;
- the pinned image discards the stage's own stdout and stderr;
- local container stages the CPU worker launches never read the container's log at all.

Separately, a `derive_measurement` step was held as `held:5:Conflict`. The store's refusal
sentence ("Output has no eligible active retained placement.") was recorded nowhere, so the
owner could not tell a stale revision from a missing placement.

## Decision

### Stage output diagnostic (never evidence)

`stage_output_diagnostic` defines one closed record per stream (`stdout`, `stderr`, or
`combined` for a provider log that does not separate them):

- at most 64 KiB of the newest text, cut on a line boundary after redaction, lines at most
  2000 characters, printable ASCII only;
- secret-, token-, credential-, e-mail-, UUID-, IP-, long-identifier- and home-path-shaped
  spans redacted with the same rules as the receipt's container-log tail
  (`salad_container_log.redact_text`);
- `evidence: false`, `counted_as_output: false`, `untrusted: true`, a SHA-256 of the kept text
  and the number of bytes seen;
- when nothing was captured, `outcome: unavailable` and a closed `reason`
  (`not_captured`, `no_trusted_log_source`, `log_quota_exhausted`, `provider_unavailable`,
  `credential_unavailable`, `malformed_response`, `container_gone`, `read_failed`,
  `data_class_sealed`).

The record is written as an owner-only JSON file in the service's private state directory and
summarized in its log as one closed line (outcome, stream, sizes, reason, digest prefix; never
the text). It is never on a receipt, never a measurement source, never an output and never
counted in an output manifest. Nothing may branch on its text.

### Guardian container-log read

- The one read (still durable-claimed once per operation) now also returns the longer
  diagnostic of the same page and writes it to `<state>/diagnostics/<operation>.container_output.json`.
- A failure names its closed reason from the transport's closed diagnostics
  (`ProviderUnknown` reason/detail, a timeout, a credential refusal); the log line also carries
  the closed `reason`/`detail`/`field`/`request_kind` tokens and the exception type.
- A read that failed on a transient provider fault, or answered empty (ingestion lag after the
  stop), is retried once after 60 s on the same read thread. A quota, credential or gone-group
  answer is final. The retry is skipped once a rate limit has been seen that UTC day.
- The receipt's `stderr_tail` keeps its existing closed shape and tokens (`read_failed` stays
  the outward token for a non-quota failure), so receipts and their validators are unchanged.
- A sealed run is never read, and a run sealed after its read began writes only the
  `data_class_sealed` reason, never text.

### Local container stages

`DockerCpuAdapter.stage_output` reads `docker logs --tail 2000` with stdout and stderr kept
apart, keeping at most the newest 128 KiB of each and stopping after 30 s. The CPU supervisor
calls it once per operation when it first records an `exited` terminal phase, before any
removal, and writes `<journal>/diagnostics/stage-output-<operation>.json`. A capture failure
never changes the stage outcome. This path has no sealed data class.

### Held refusal reasons

Every refusal that ADR 0237/0253 hold now records, on the `campaign.bookkeeping_held` and
`campaign.bookkeeping_needs_operator` events and in the runner's log line:

- `refusal_code`: a closed token. Known store sentences map to their own codes
  (`stale_revision`, `no_eligible_retained_placement`, `custody_integrity_failed`,
  `output_not_linked`, `value_missing`, `store_busy`); any other refusal falls back to its class
  (`conflict`, `forbidden`, `store_error`);
- `refusal_message`: the store's sentence, at most 200 printable characters, redacted. Text
  that looks like SQL, a traceback, a source path or a database error is never kept; the code's
  fixed sentence stands in for it.

The intent's `held:<tries>:<class>` marker is unchanged (no schema change). Status readers can
name each held step's reason from the events with `campaign_held_reason.latest_held_reasons`.
The runner's existing `derive_measurement failed` log line uses the same bounded, redacted
message.

## Consequences

- The next opaque non-zero exit on Salad leaves a closed reason for a failed log read and,
  when the provider has the lines, a redacted 64 KiB diagnostic in the guardian's private state.
  A pinned image that discards the stage's stdout and stderr still leaves nothing to read: the
  diagnostic then reads `empty` (or names why the read failed), and the fix is a post-round
  image re-pin (follow-up, not done here).
- The guardian reads at most one page of `LOGS_PAGE_SIZE` (50) log entries, so its
  diagnostic holds fewer than 64 KiB when lines are short. Paging the provider's log API is a
  follow-up.
- The official stage status does not yet show the held reason next to its held view; that view
  is owned by a concurrent change and can call `latest_held_reasons` (follow-up).
