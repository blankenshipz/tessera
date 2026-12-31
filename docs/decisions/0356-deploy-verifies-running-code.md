# 0356: Deploys verify the running code

## Status

Accepted (Unreleased). No schema change and no migration. Extends
[ADR 0161](0161-deploy-upgrade-service-venvs.md) and [ADR 0099](0099-deploy-upgrade.md). Implemented
in `deploy_service_state`, `deploy_upgrade_services`, `deploy_venv_identity`, `deploy_services` and
`deploy_upgrade` under `tessera_control`.

## Context

A service venv was optional in a deploy plan. A plan without one restarted its services, and the
release was then installed by hand: the services kept the old code in memory while every check
passed. Services the plan did not list were not restarted at all. Optional workspace packages in the
same virtualenv stayed at older releases, because the content check left them out on purpose. And
the agent host could not start after the tool catalog changed until its manifest was regenerated.

## Decision

1. **The preflight requires the install.** For each systemd service the virtualenv is read from the
   unit. If the plan does not install it and it does not hold the release (core and optional
   packages, by content), the run refuses before a stop. A plan-level `service_venv` declares it once.
   A content check, not only a time check, is needed here: a service restarted before the install is
   newer than the old files it runs.
2. **Unlisted units are found, not restarted.** A running `tessera*` unit outside the plan whose code
   is replaced or already stale refuses the run, the Salad guardian and executor included. Because a
   restart of those can end a paid run, the plan may defer one by naming it in
   `units_not_restarted` and setting `allow_stale_units`; the receipt then keeps a warning ([ADR 0242](0242-restart-survival.md),
   [ADR 0297](0297-deploys-without-an-idle-platform.md)).
3. **A step after the restart compares times.** The start of the main process (`/proc`) must not be
   earlier than the newest installed `tessera_*` file, package metadata included and bytecode
   excluded. A stale process fails the deploy; the step can be resumed and restarts nothing.
4. **Installed optional packages follow the release.** They are reinstalled with `--no-deps` and
   compared. The set never grows unless the plan names a package.
5. **The agent manifest is regenerated** between the install and the restart, by the installed
   release in isolated mode, when the plan has the agent host.
6. **An editable install is verified by its checkout.** The checkout is found through the
   virtualenv's `.pth` files; its packages must match the release and be older than the process.
7. **What would fail the install is refused before the stop.** Files in a virtualenv that pip did not
   record and the release does not have, symlinks, an unusable pip, missing write access and an
   unreadable source all used to surface only with the services down.
8. **Unverified is not `ok`.** A finished run in which a service is not proven to run the release has
   the result `ok_with_warnings`. It counts as success everywhere, because every step passed.
9. **The agent host answers for itself.** Its plan check usually asks the control plane, which is up
   whether or not the host's start was refused. The host names its process once nothing can refuse
   the start, and the health step requires that name on the unit's main process, for every plan. A
   file was not used: the host's state directory is private, and another place needs a unit change.
   A resume that restarts the host has no lease guard, so it needs proof that the host is stopped:
   an unreadable, stopping or starting unit refuses, as does an unreadable unit that may be a host.

## Alternatives

- *Install into undeclared virtualenvs automatically.* Refused: a plan should name what it changes.
- *Ask the service for its revision.* Not every service has an endpoint, and the distribution version
  does not change between releases.
- *Only warn.* A warning in a receipt that says `ok` is what let the stale deploy through.

## Consequences

Existing plans for systemd hosts may be refused once until they name `service_venv` or the missing
units; `allow_undeclared_venvs`, and `units_not_restarted` with `allow_stale_units`, keep the old
behaviour with a warning. A plan that names a unit in `units_not_restarted` alone is refused when it
replaces that unit's code. Plans
without systemd units are unchanged and unchecked. Files touched in the virtualenv after a restart
make a service look stale, which errs towards another restart.
