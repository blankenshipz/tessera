# Preserve reviewed local inputs

Local adoption captures regular files into the control plane's private SQLite
state. The retained bytes and manifest are immutable through the application API;
later edits to the source folder cannot change the snapshot. Capturing files does
not execute them, attach running jobs, transfer data to a worker/model, or grant
execution authority.

Start with an initialized, migrated local state and an existing project. Run the
read-only inventory with an explicit absolute source path:

```sh
uv run --locked tessera workspace inventory --root /absolute/path/to/research
```

Review the returned file paths, sizes, hashes and exclusions. If saving this
output, save it outside the source folder so it does not change the next capture.
Copy the returned `digest` into the adoption command:

```sh
uv run --locked tessera workspace adopt \
  --root /absolute/path/to/research \
  --state-dir .tessera \
  --project-id PROJECT_ID \
  --expected-digest REVIEWED_DIGEST \
  --idempotency-key adoption-1
```

The local CLI reads the owner header through a bounded, no-follow file read. The
source root must not contain control-plane state. Adoption reads the files again
and compares the captured inventory to the reviewed digest. If anything in that
inventory changed, adoption fails and the inventory must be reviewed again. An
identical retry with the same key returns the original snapshot. Different
content cannot replace that record.

The transaction stores the captured bytes, complete inventory manifest, adopting
human, recorded timestamp, labbook event and idempotency response together. It
never rereads the source paths while persisting the captured bytes. The local
pilot stores at most 1,000 files and 16 MiB total per snapshot; an individual file
may be at most 16 MiB (an operator can raise the byte limits, see "Larger inputs" below). Existing files are not overwritten. Snapshots are retained
with the control-plane state; there is no snapshot deletion endpoint yet.

Verify a retained snapshot after a restart or after the original folder changes:

```sh
uv run --locked tessera workspace verify \
  --state-dir .tessera --snapshot-id SNAPSHOT_ID
```

Verification rehashes the stored manifest and bytes in one read transaction. It
fails on missing, extra or corrupted files. Output contains integrity metadata,
not file contents. Authorized clients can read metadata through
`GET /projects/{id}/snapshots` and `GET /snapshots/{id}`. Lists accept offset and
limit (1–200). There is no HTTP endpoint accepting server filesystem paths and no
general-purpose file download endpoint. Worker delivery requires a live lease
and an explicit release for that worker; see [input delivery](input-delivery.md).

Known credential filenames, symlinks and nonregular files are excluded; selected
root ancestors are opened without following symlinks. Exclusions are visible in
the manifest. Filename exclusions do not establish that captured data is free of
secrets or otherwise safe to share. Every captured file remains `unclassified` and
`imported_unverified`; checksum verification does not change those labels.
A separate [execution admission](execution-admission.md) workflow records an explicit
human review and a release for one worker. It does not relabel the immutable
original manifest. A release is classified `public` or `private_derived`; there is no other
class. A `private_derived` release is usable only by a worker the operator's
[provider trust setting](provider-trust.md) allows, and never by a plan with egress
([data class](input-delivery.md#data-class-and-tickets)). Verified worker staging, read-only
container mounting, and bounded CPU supervisor execution are implemented in native fixtures,
and the opt-in development worker collects declared outputs into quarantine. Persistent
output-storage enforcement, scientific validation, and unattended research acceptance remain
gated separately.

This is a content capture, not an atomic filesystem snapshot across all files or
reconstruction of historical research. The current manifest has the recorded
adoption timestamp but does not retain original source modification timestamps,
historical approvals, environment inventories or external job mappings. It cannot
establish when the original results were produced or whether they are correct.

## Larger inputs: cut exports, inline snapshots, inputs per stage

A dated-rows cut is admitted only from an **inline** snapshot (a chunked one is refused with
`dated_rows_invalid`), so the inline limit bounds how large a cut a stage can use. Three settings
raise the bounds on that path:

| Variable | Default | Allowed | What it bounds |
|---|---|---|---|
| `TESSERA_MAX_INLINE_SNAPSHOT_BYTES` | 16 MiB (16777216) | 16 MiB to 256 MiB | bytes one snapshot may hold inline: adoption, verification, staging and composition; above it, staging and composition store chunks |
| `TESSERA_MAX_CUT_EXPORT_BYTES` | 16 MiB (16777216) | 16 MiB to 256 MiB, and at most the inline limit | the files of one `GET /data/cuts/{id}/export` |
| `TESSERA_MAX_STAGE_DATA_INPUTS` | 8 | 8 to 64 | data inputs per v2 campaign stage and `gate_evidence.test_inputs`; a composition takes one source more, for the stage's `code_input` |

They are plain whole numbers, read once when a process starts. A malformed or out-of-range value
stops the process with an error naming the variable and the range. Set the same values for every
Tessera process that uses the state: the control service, the owner CLI and the MCP server. The
1,000-file limit of an inline snapshot, the campaign's total of 512 input edges and the v1 spec's
8 inputs per stage do not change. Unset, every bound, message and spec digest is as before; a
refusal under a raised limit names the limit and its variable.

**No value below the default is accepted**, because retained snapshots and stored specs are
checked against the limits again when read. For the same reason, do not lower a raised value while
something still needs it: a larger retained snapshot is then refused with a message naming the
variable (its bytes are untouched, and raising the value again restores it), and a stored campaign
with more inputs no longer parses.

**To use a cut larger than 16 MiB:**

1. Set the first two variables on the control service and in the owner's shell.
2. Export the cut with `tessera data export <request id>` and write each entry of `files` to an
   empty directory under its `relative_path`, unchanged (UTF-8, no newline translation).
3. Run `tessera workspace inventory --root <directory>`, review it, then `tessera workspace adopt`
   and `tessera workspace verify`, on the control host.

Adopt from the export rather than from the cut's own directory: the export checks sealed windows
([ADR 0345](decisions/0345-sealed-window-by-date.md)) and the workspace commands do not. There is
no HTTP route that uploads an inline cut of this size. The HTTP routes that take snapshot bytes
are bounded by `TESSERA_MAX_REQUEST_BYTES` (24 MiB by default, and base64 adds a third), and the
chunked upload makes a chunked snapshot, which a dated-rows cut may not be. The MCP export tool
keeps its own 2 MiB response bound.

**Delivery.** An inline snapshot above 16 MiB is sent to the worker in 4 MiB chunks, in the form
already used for chunked snapshots, because a whole one would exceed the worker's 25 MiB response
bound. A worker needs no new setting. Snapshots up to 16 MiB are delivered exactly as before.

**Cost.** Control reads inline files whole, and parses every row of a dated-rows cut at export and
at admission. In one measurement a 31.5 MiB cut of 100,000 rows took 1.3 s and about 350 MiB of
memory to check; expect both to grow with size, so raise the limit only as far as the data needs.
Prefer several smaller cuts as separate inputs. Inline bytes do not count toward
`TESSERA_MAX_PROJECT_ARTIFACT_BYTES`, but they do count toward the backup size bound.
