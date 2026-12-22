# Upgrading to v0.153.0

Notes for operators who upgrade from v0.152.x. The changes described here need no database
migration. `tessera deploy-check`, run with the new release, is the authority: it reports any
migration that is pending. Use [deploy upgrade](../deploy-upgrade.md) for the upgrade itself, and
the CHANGELOG for the full list of changes.

## Check before you upgrade

| If you | Then |
|---|---|
| set any Salad width above 4 | the control database must be in WAL mode, or `tessera serve` and the executor refuse to start (`salad_width_needs_wal`). Switch it first, or lower the width: [Salad width](salad-width.md) |
| run hosted agents | regenerate the manifest as root with the new release: `tessera mcp manifest --agent-view --out /etc/tessera/agents/platform-agent-manifest.json`. An old copy stops the host with `catalog_digest_mismatch` |
| run hosted agents with a live model | a per-call ceiling too low to pay for a full answer now stops the host (`call_ceiling_below_full_answer`). See [hosted agents](../hosted-agents.md#when-the-service-refuses-to-start) |
| changed the poll interval of `tessera-agents.service` in a drop-in | remove it. The unit now sets 15 seconds |
| have clients that call `tessera-mcp` | unknown argument names are now refused instead of ignored. See the [MCP client contract](../mcp-client-contract.md) |
| gave a credential `campaign:decide_delegated` | it can now list all campaigns of its project that wait for a first approval, without their names or specs. See [delegated approver](../delegated-approver.md#a-wider-scope-to-know-about) |
| rely on quarantined backups | under disk pressure they can now be deleted, even if you did not set `backup_quarantine_delete_after_days`. Copy any you want to keep to another disk |

## Restart order

1. Control first. The agent host and the approver use its new routes.
2. The Salad guardian and executor together.
3. `tessera-agents.service`, then `tessera-approver.service` if you use it.
4. MCP servers. They read their scopes only at start.

This order is for restarting services one after another while the others keep running. After a full
stop, as when you change the [Salad width](salad-width.md), use that guide's order: guardian,
control, executor.

## What changes by itself

- **Backups are complete or absent.** `tessera backup` and the backup of a deploy write to a hidden
  `.partial` directory and rename it when done. A failed backup leaves nothing under its final
  name. Under disk pressure, retention first removes old unfinished backup directories.
- **The pre-migration snapshot can go.** Under disk pressure, retention may delete a deploy's
  pre-migration snapshot when nothing else is left to delete, no work is live and two verified
  full backups remain, at least one of them in the current schema. Copy the snapshot to another
  disk if you want to be able to roll back to it later.
- **Rollback has a floor.** `tessera deploy-rollback` refuses a snapshot that is too old for a
  feature you already use (`rollback_below_plan_feature_floor`).
- **Lineage loops no longer block a campaign.** When an output passes an input through and a
  lineage link would form a loop, the link is left out, the stage succeeds and the receipt lists it
  under `lineage_warnings`.
- **A sealed-test stage can retry a failed start.** If it fails before any sealed input was released
  or granted, it is tried again within its limits. After that point it still counts as spent.
- **Failed data ingests no longer use up a daily run.**

## New, and off until you use it

- [Delegated approver](../delegated-approver.md): approvals under a signed delegation, without a
  person waiting.
- Campaign waves and results digests: one template, several arms and seeds; each campaign still
  needs its own approval.
- [Connector operations](../research-data.md#when-something-goes-wrong): `validate`, `replay`,
  `clear-stale` and `resync`.
- Trading data before a plan: the module can be enabled with `{"mode": "data_only"}` to load and
  inspect data. Campaigns and scores stay refused until a plan is locked.
- [Scheduled placement of stage outputs](enablement-runbook.md#10-scheduled-stage-output-placement).

### New optional settings

Set the same values for every process that uses the state: the control service, the owner's shell
and MCP servers.

| Variable | Default | Allowed |
|---|---|---|
| `TESSERA_MAX_INLINE_SNAPSHOT_BYTES` | 16777216 (16 MiB) | up to 256 MiB |
| `TESSERA_MAX_CUT_EXPORT_BYTES` | 16777216 (16 MiB) | up to the inline limit |
| `TESSERA_MAX_STAGE_DATA_INPUTS` | 8 | up to 64 |

Do not lower a value again while a stored snapshot or campaign needs it: they are checked against
the limit each time they are read. Larger cuts need more memory in the control service.

## Rolling back

Read [deploy upgrade](../deploy-upgrade.md) first. Before you start an older release:

- remove `frame_read_concurrency` from the guardian's config, and `schedule_minutes` from agent
  profiles. Older releases refuse unknown keys;
- let open hosted-agent runs end, or stop them (`tessera agent stop`). An older host does not know
  the `waiting_campaign` state or system prompt versions;
- stop `tessera-approver.service`. Campaigns then wait for the owner again.
