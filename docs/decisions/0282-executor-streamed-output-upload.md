# ADR 0282: The Salad executor uploads outputs in bounded memory; its unit has a memory cap

## Status

Accepted. No schema change, no migration, no new endpoint or store command. The Salad executor
(ADR 0038 amendment) keeps the single upload request it always sent for each output of at most
16 MiB (the only size a Salad stage produces today: its outputs are capped at 16 MiB in total). It
now builds that request from bounded reads, and it uses the chunked large-artifact upload of
[ADR 0050](0050-large-artifact-custody.md) above 16 MiB. Lease, epoch, operation, declared-path,
budget, checksum, quarantine, placement ([ADR 0008](0008-project-artifact-storage.md)), manifest,
custody and partial-manifest admission rules are unchanged. The example executor unit gains
`MemoryMax=` and `MemorySwapMax=` and deliberately no `MemoryHigh=`. Restart survival
([ADR 0242](0242-restart-survival.md)) is unchanged.

## Context

Round 3 needs five Salad executor/guardian pairs on one host with about 2 GB of free memory. The
one live executor (up to 4 concurrent routes) was measured read-only at about 25 MB resident but
2.2 GB swapped, a high-water mark of 2.2 GB and a systemd memory peak of 4.4 GB. Its outputs
include an 11 MB checkpoint.

The executor runs control's stores in its own process (`StoreControl`), so everything the stores
hold is held by the executor. For each output it read the whole file to check it, then read it
again, base64-encoded it into one payload, hashed the canonical JSON of that payload, and the
store validated, decoded and inserted it. Measured with `tracemalloc` on the real stores, one
11 MB output peaked at 52.5 MiB of Python allocations. Large, short-lived buffers of that size
also fragment the allocator's heap, which is a likely reason freed memory was never returned and
ended in swap. Output import from the guardian already streams 1 MiB chunks and was not the cause.
Uploads run on the executor's pass thread, one attempt at a time, so concurrent routes do not
multiply this peak; the child processes of those routes do add their own memory to the unit.

## Decision

1. **Outputs of at most 16 MiB (`LEGACY_INLINE_BYTES`) go as the single request the executor
   always sent**: same idempotency key (`_key("upload-" + name, operation)`), payload and digest.
   So it is one database write per file, as before, and a retry, a restart or an executor
   upgrade replays control's recorded answer instead of storing the file twice. The request is
   built without the old extra copies:
   - the file's bytes are read in 768 KiB pieces straight into the base64 buffer, never held
     whole beside it;
   - the canonical request digest is streamed over the fields' JSON with the base64 in place,
     with no second whole-request JSON string.

   Its memory is therefore bounded by the 16 MiB bound, not by the number or total size of the
   outputs.
2. **Outputs above 16 MiB go through the chunked large-artifact upload** (begin, status, one 4 MiB
   chunk at a time, complete, waiting on control's verification within the worker client's 540 s
   bound). Each chunk is its own row. These files are exempt from project placement, and an
   all-large set sends no placement, as for a worker (`tessera_worker.artifacts`). No Salad stage
   reaches this path while outputs are capped at 16 MiB.
3. **The resumable inline upload (256 KiB parts) is not used.** An earlier version of this
   decision used it for 1-16 MiB files to save memory. Control appends each part by rewriting the
   whole staged blob (`staged_content || ?`), and it records a progress event and an idempotency
   row per part. For an 11 MB file that was 262 MiB of storage writes instead of 21 MiB. The
   operator chose the old database cost over the lower memory peak.
4. **The file is checked before anything is sent.** Its sha256 and size, computed from bounded
   reads of one open plain file (no symlink), must equal the import manifest entry, or nothing is
   sent. After the upload the file is hashed again: a file changed after it was read fails the
   upload (control has already verified the bytes it was sent), and nothing is placed or put in a
   manifest.
5. **Control's stores hold one stored output at a time.** Placement's intent and admission loops
   and the manifest check kept the previous file's bytes alive while reading the next one, so a
   set of files peaked at twice the largest. They now drop it first. The checks are unchanged.
6. **The example executor unit bounds its cgroup with `MemoryMax=1G` and `MemorySwapMax=256M`, and
   sets no `MemoryHigh=`.**
   - The swap bound is what makes the cap real. Without it, memory over `MemoryMax` spills into
     unbounded swap, which is how the live executor reached 2.2 GB of swap. 256 MiB still lets
     the kernel move idle pages out before it kills.
   - `MemoryHigh` is left out because above it the kernel throttles every process in the cgroup,
     and the live-check children in this cgroup send the guardian's heartbeats (at most 10 s
     apart). A throttled child could miss the guardian's silence bound, and the guardian would
     then stop a paid group that was running fine: fail closed, but money lost.
   - At the bound, the kernel OOM-kills the largest process in the unit. If that is the
     executor, it restarts and resumes. If it is a route's child, that run is lost
     (`live_check_no_receipt`).
   - Raising the executor's `oom_score_adj` so the executor would be killed first was considered
     and rejected: if a child were the process growing, the executor would be killed again after
     every restart while the child kept growing.
   - The defaults are judgments. Operators check `MemoryPeak` and `MemorySwapPeak` after a deploy
     and raise the bound only in a drop-in (`deploy/systemd/README.md`, "Executor memory").
     `KillMode=process`, `OOMPolicy=continue` and `Restart=on-failure` are unchanged.

## Measurements (real stores, `tests/test_salad_output_upload_memory.py`)

Peak is the `tracemalloc` peak of Python allocations during one upload, placement and manifest.
Writes are the process's storage writes (`/proc/self/io`) during the same call.

| Upload | Peak before | Peak after | Writes before | Writes after |
| --- | --- | --- | --- | --- |
| one 11 MB output | 52.5 MiB | 38.5 MiB | 21 MiB | 21 MiB |
| four 3 MiB outputs | 15.0 MiB | 11.0 MiB | 25 MiB | 25 MiB |
| one 16 MiB output | 80.0 MiB | 58.7 MiB | 32 MiB | 32 MiB |
| one chunked output, 5 MiB or 14 MiB (inline bound lowered in the test) | not possible | 14.7 MiB for either | | |

The remaining peak for a file of at most 16 MiB is the request's base64 and control's own
decoding of it (about 3.7 times the file, so at most about 64 MiB). The earlier, rejected
version of point 3 measured 12.5 MiB for the 11 MB file, with 262 MiB of writes. `tracemalloc`
does not see SQLite's own allocations.

## Consequences

- Upload memory is bounded by constants (about 64 MiB at the 16 MiB bound, about four 4 MiB
  chunks above it), not by output size or count. That is far below both the live executor's
  4.4 GB high-water mark and the 1 GiB cap.
- Control database writes and rows per output are what they were before this decision.
- A kill at the cap is explained in the README section: what happens to the executor, a route
  child and an in-flight upload. The guardian keeps custody and stops provider groups on its
  own either way.
