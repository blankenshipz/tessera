# Compute vendor watchdog units

Example systemd units for the deadline watchdog described in
[compute vendors](../../docs/compute-vendors.md#launch-ledger-and-watchdog). Nothing installs or
enables them, and `tessera.target` does not start them.

| File | Purpose |
| --- | --- |
| `tessera-compute-vendor-watchdog.service` | The watchdog, one process per ledger |
| `tessera-compute-vendor-watchdog-health.service`, `.timer` | Reports a stale or stopped health file |

Before enabling the service:

1. Write `/etc/tessera/compute-vendors.json` (mode `0600`, owned by the service user) and add one
   `LoadCredential=` line for each key it names. Keep a vendor `enabled` until no open launch names
   it: the watchdog cannot remove a workload at a vendor it may not open.
2. Point the launcher at the same ledger, and run it as the same user. The file is owner-only.
3. Run the same command once by hand with `--once`. It prints its counts and exits 1 if anything
   needs attention. **It removes workloads that are already overdue.**

The health probe looks at freshness only. Also watch `alert` in the health file: it is there while a
workload could not be removed.
