# Privacy and local data handling

Tessera is currently a source-only developer alpha. It has no Tessera-operated
hosted service and no published production privacy program.

The local control service stores its state in the directory selected at
initialization (commonly `.tessera`). That state can include research records,
labbook history, retained SQLite BLOBs, metadata, and local credentials such as
the owner header. Treat the directory, backups, exported JSON, and terminal
output as sensitive unless you have independently classified them otherwise.

Current limits:

- The developer workflow does not provide organization account recovery,
  centralized deletion, or a hosted support channel.
- Retention is local and opt-in. It covers backups, stored artifacts and test scratch, not the
  research records or completed input snapshots in the database, which have no expiry. Without a policy
  file (`storage-retention.json` in the state directory) nothing is selected for removal. With
  one, the running control service checks it on a timer. That timer only reports unless the
  policy opts in to automatic removal (`auto_apply`, or its narrower backup-pruning settings).
  `tessera retention` also has `plan`, `apply`, `verify` and `scheduled` commands. See
  [platform storage](platform-storage.md).
- Backup is a local SQLite snapshot plus a versioned object bundle containing
  committed local project bytes and custody metadata. Missing or unsafe required
  objects fail closed; SQLite-only legacy artifacts remain in the snapshot. See
  [recovery](recovery.md).
- Restore copies bundled objects into a permanently read-only held history with a
  fresh local owner credential. It does not stop or fence the original service,
  workers, or external jobs; operational failover is unsupported.
- Synthetic OpenCode and fake-provider fixtures do not use real provider
  credentials.
- Real provider integrations exist, and they send data off the machine when an operator
  configures them. None is active by default:
  - The reasoning runtime can call the Anthropic Messages API with an operator-supplied key
    (the default model destination), or OpenAI through OpenCode. Prompts and the research context
    in them then go to that vendor. See [the reasoning runtime](remote-reasoning-runtime.md).
  - A campaign stage can run on a rented provider such as Salad. Only public data is sent
    unless the operator's [provider trust setting](provider-trust.md) allows that provider
    private classes; then private-derived inputs and approved code can leave too.
  - Shipping these integrations is not a claim of a completed live research run.

Before using local state with real or sensitive data, independently determine
whether the storage location, access controls, backup location, retention, and
applicable obligations are suitable. Do not put secrets or sensitive research
data in issues, pull requests, examples, or diagnostics.
