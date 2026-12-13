# ADR 0301: Fetch a campaign's released outputs with three hash checks

## Status

Accepted. Client only: no API, schema, migration, configuration or digest change. Uses the
existing owner reads of the output index of [ADR 0040](0040-multi-stage-multi-vendor-campaigns.md) and the
custody release and retrieval routes.

## Context

Scoring a finished campaign needs its stage output files on the scorer's disk. The bytes are
served one by one by `GET /artifact-manifests/{m}/artifacts/{a}/content` after a custody
release, but nothing tied the output index (`GET /campaigns/{id}/outputs`, which names no
artifact id) to that route. Operators fetched files by hand or through `/preview`, which is
truncated and was never meant as a copy path, and a batch with many outputs had no checked,
repeatable way to land them.

## Decision

1. `tessera campaign fetch-outputs --campaign-id ID --out DIR [--stage KEY]`, with the usual
   `--owner-header` and `--control-url` (loopback only). It is a read: no identity header, no
   idempotency key, only `GET`s, and never `/preview`.
2. It reads `GET /campaigns/{id}/outputs`, keeps the rows of `--stage` when given, and for each
   row's manifest reads `GET /artifact-manifests/{m}/released` once. The row is matched to the
   manifest entry with the same sha256 and size, which gives the artifact id for
   `GET .../artifacts/{a}/content`.
3. Each file must agree three ways with the bytes received: the output row's sha256 (the
   digest the receipt records), the released manifest entry's sha256 and the
   `X-Tessera-Artifact-Sha256` header; the size must equal the row's and the entry's.
4. It refuses, with exit 1 and no file written, on: any mismatch; a row that is not
   `custody_released` or has no manifest; a manifest with no matching entry; a listing that is
   `truncated` or holds 1000 rows (the server's row cap, so it may be incomplete); a stage key or
   output name that is not a plain relative path (`[A-Za-z0-9._+=@,-]` components, no `.` or
   `..`); two outputs at one local path with different digests; an existing different file.
5. Files land at `DIR/<stage_key>/<name>`. Every file is first written (mode 0600) to a
   temporary name beside its target and hashed from disk. Only after every file has verified are
   the temporaries linked into place (`link`, which never replaces a file that appeared in the
   meantime) and `DIR/fetch-manifest.json` written through a temporary and a rename. It lists
   `path`, `size` and `sha256` for every file. Any failure, including a link that meets a file
   which appeared meanwhile or a failed manifest write, removes the temporaries, every target
   this run linked into place and the directories the run created, so no partial set is left.
   A file that was already present, or that appeared during the run, is never removed.
6. An existing file with the same bytes is kept and counted as `already_present`; a re-run into
   the same directory succeeds without writing. A different file, or a different
   `fetch-manifest.json` (for example from another `--stage`), is never overwritten: use a fresh
   `--out`.

## Safety

The command only reads; the server's tenant, owner and custody checks are unchanged and decide
what it may read. Nothing it prints contains bytes or the owner credential. A server answer that
cannot be checked fails closed.

## Not included

- Outputs past the 1000-row cap: the command refuses rather than fetching a partial set. A paged
  outputs read would lift this.
- Streaming: each file is held in memory once (the client reads at most 1 GiB per file).
- Resuming a partly failed run: none is left behind, so a re-run starts over.
