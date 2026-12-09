# ADR 0277: Offline trim of finished routes' full-state idempotency responses

## Status

Accepted. No schema change and no migration. Adds `tessera db trim-idempotency`, an offline
operator command. Builds on [ADR 0273](0273-route-idempotency-digest-rows.md), whose stub form it
writes. Route-state events are not touched, and the command does not compact.

## Context

ADR 0273 stops new idempotency rows on the internal route paths from holding whole route
states. The rows written before it still do: three or four full copies per provider poll,
never pruned. The growth review estimated they are about half of a control database that is now
around 29 GB. Free pages are reclaimed only by a separate compaction (`tessera db compact`),
which needs these rows to shrink first.

## Decision

1. **Which rows.** Only `POST` rows whose path is exactly one of ADR 0273's internal route
   paths, with a `route_<32 hex>` id:
   - `/internal/remote/<route>/{create,start,stop,delete,observe}` (`begin`);
   - `/internal/remote/<route>/group-cleanup`;
   - `/internal/salad/<route>/claim` (the claim and its recheck);
   - `/internal/salad/<route>/claim-refused`;
   - `/internal/remote/<route>/receipts`.

   Every other path, including campaign paths, is never read for rewriting. A row whose
   response is not a JSON object, or is already a stub, is skipped.
2. **Which routes.** Only a route that control's own records show finished. This is the
   settled-group cleanup's "no grant, lease or route that could still act" test, plus one
   extra condition:
   - `route_end_confirmed` on its latest state;
   - the operation's grant is `reconciled`;
   - every lease of that grant is past both `expires_at` and `hard_expires_at`;
   - the newest effect has its receipt (the extra condition).

   Any read error, or anything missing, keeps the route. Existing code never fully closes a
   route against further observe polls (they keep stop-only authority up to the effect budget),
   so the trim's safety does not rest on "no more writes". It rests on replay staying correct,
   below.
3. **What each row becomes.** Exactly what ADR 0273's code writes now:
   - one-use key paths get `idempotency_stub(response)`; such a key is minted inside the store
     and never sent twice, and a replay of the stub is refused;
   - a receipt gets `idempotency_stub(response, route_id, revision)`, but only if the response
     names this route, has an integer revision, and the route-state event at that revision in
     the row's organization has the same canonical digest. A retried receipt is then answered
     from that event, exactly as before the trim. Otherwise the row is skipped
     (`skipped_receipt_unmatched`).
4. **Dry run by default.** It opens the database read-only, probes the maintenance lock and
   prints rows and response bytes that would be freed, skips by closed reason, and page counts.
   It writes nothing, not even a receipt.
5. **`--apply`.**
   - **Services stopped:** it needs the maintenance lock and the same exclusive probe as
     `tessera db compact`, then holds `BEGIN IMMEDIATE` from the backup check onward.
   - **Backup named with `--backup`:** the bundle must pass restore's own in-place verification
     (`recovery.verify_restorable`), be no older than `--max-backup-age-hours` (default 24),
     and have the live event watermark. Each row about to change must be byte-identical in the
     backup's snapshot, or it is skipped (`skipped_not_in_backup`).
   - **No backup made or removed:** this avoids a second full copy on a nearly full disk, so
     the operator takes the backup first, by hand (`tessera backup` with services stopped).
     Deploy never runs the trim and takes no backup for it.
6. **Bounded writes.** Rows change in transactions of about `--batch-bytes` (default 256 MiB)
   of old response bytes, so the rollback journal (or, in WAL mode, the write-ahead log)
   stays small. Each row is rechecked against
   its planned digest before it changes. Committed batches stand on their own: each row is a
   valid stub, and a re-run skips them.
7. **Receipt.** Every applied run, failed ones included, writes a private JSON receipt under
   `<state-dir>/db-idempotency-trim/`. It records the backup id, digest and watermark; rows
   trimmed, committed and skipped by reason; response bytes before, after and freed; page and
   freelist counts before and after; and `change_set_sha256`, a digest over each changed row's
   key, path, old response digest and new stub digest. It is a file, not a control event, so
   the database's watermark stays where the backup put it.
8. **Out of scope:** compaction (freed pages stay on the freelist until `tessera db compact`),
   route-state events, and campaign-path rows.

## Consequences

- The command must only be used on a database served by code that includes ADR 0273. Older
  code would return a receipt stub as if it were the route state on a retry. The command
  ships in the same build as ADR 0273, so an upgraded deploy satisfies this; the operator must
  not roll back to older code after a trim without restoring the backup.
- A trimmed row's original bytes exist only in the backup used for the run. The receipt names
  that backup.
- Rows of routes that are still open are left for a later run.

## Verification

`tests/test_db_idempotency_trim.py` uses a synthetic state directory: a fake-transport proxy
route whose rows are put back into the old full-state form, plus a campaign-path row and an
unknown internal path. It checks that:

- the dry run counts and changes nothing;
- each missing piece of "finished" keeps the route;
- `--apply` refuses with no backup, a missing bundle, a stale bundle or a bundle behind the
  live watermark;
- a real run rewrites only the finished route's rows, leaves every other row byte-identical,
  writes the receipt, keeps the backup restorable, and a re-run finds nothing;
- a retried receipt after the trim returns exactly the original state, and a one-use key is
  never replayed;
- a receipt whose saved state does not match is skipped;
- a database held open refuses;
- the CLI defaults to the dry run.

`tests/test_route_idempotency_digest.py` still passes.
