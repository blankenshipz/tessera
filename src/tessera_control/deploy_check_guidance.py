"""What a person does next for each ``tessera deploy-check`` finding (ADR 0098).

Static text only: one next step and one documentation anchor per check id. A ``Fix`` stays the
change the command can make itself or the exact command that does; this covers every check,
including those with no fix. Nothing here reads state, and no text names a path, a host or a
value. This module never imports ``deploy_check``, which imports it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

DOC = "docs/deploy-check-troubleshooting.md"
# The statuses that get a next step; ``ok`` and ``skipped`` need none.
ACTIONABLE = ("fail", "warn")

_CONFIG_ID = re.compile(r"config\.[^.]+\.(keys|source_pin|valid)")
_STARTUP_ID = re.compile(r"startup\.(serve|salad-executor|salad-guardian)\.[^.]+")


@dataclass(frozen=True)
class Guidance:
    key: str  # the canonical check id, e.g. ``config.N.keys``
    anchor: str  # the heading anchor in ``DOC``
    next_step: str  # one to three plain sentences; no path, host or secret

    @property
    def doc(self) -> str:
        return f"{DOC}#{self.anchor}"


def _guidance(key: str, next_step: str) -> Guidance:
    return Guidance(key, key.lower().replace(".", ""), next_step)


GUIDANCE: tuple[Guidance, ...] = (
    _guidance(
        "state.schema",
        "If migrations are pending, back up the state directory, then run `tessera migrate` or "
        "use `--apply migrate --backup-confirmed --receipt-dir DIR`. If the schema is newer than "
        "this code, install a newer release. Otherwise check `--state-dir`.",
    ),
    _guidance(
        "backup.cap",
        "If the estimate is over or close to the bound, pass a larger `--max-backup-bytes N` to "
        "`tessera backup` and `tessera restore`; no setting stores the bound. At the 64 GiB "
        "maximum, reduce state. Otherwise correct what the summary names.",
    ),
    _guidance(
        "disk.state",
        "Free space on each filesystem that `detail.filesystems` marks `warn` or `floor` before "
        "growing state. If one is `unknown`, check the path its `roles` name: `--state-dir` or "
        "the retention policy's backup root.",
    ),
    _guidance(
        "state.stored_specs",
        "A person reviews each campaign in `detail.listed`, whose stored spec this release cannot "
        "read; at runtime it is blocked, not failed. With none listed, the summary says what was "
        "not read. The check has no fix.",
    ),
    _guidance(
        "state.stored_attempts",
        "A person reviews each attempt in `detail.listed`, whose guardian final or live receipt "
        "this release cannot read. With none listed, the summary says what was not read. The "
        "check has no fix.",
    ),
    _guidance(
        "config.N.keys",
        "For keys a release removed, use `--apply drop_removed_keys --receipt-dir DIR`. An "
        "unknown key, a wrong schema or an unreadable file is yours to correct in the config.",
    ),
    _guidance(
        "config.N.source_pin",
        "Use `--apply refresh_source_pin --source-commit COMMIT --receipt-dir DIR` with the "
        "installed release's 40-hex commit, or let `tessera deploy-upgrade` re-pin it.",
    ),
    _guidance(
        "config.N.valid",
        "Edit the executor config until every entry in `detail.errors` is resolved, then run the "
        "check again.",
    ),
    _guidance(
        "config.storage_backends",
        "Correct `storage-backends.json` in the state directory, or add the credential files its "
        "profiles name as owner-only files.",
    ),
    _guidance(
        "config.storage_stage_outputs",
        "Add the owner-only credential files for the profile that `artifact_large` is placed on, "
        "or change that placement in `storage-backends.json`.",
    ),
    _guidance(
        "config.storage_r2_plugin",
        "Reinstall or remove the optional `cloudflare.r2` provider package; `detail.error_type` "
        "names the error. Core does not need it.",
    ),
    _guidance(
        "config.connector_secrets",
        "Correct `research-data.json` if the summary refuses it. Otherwise, for each entry in "
        "`detail.problems`, add the missing secret ref to that file or add the secret as an "
        "owner-only file; that connector's ingests are refused until then.",
    ),
    _guidance(
        "providers.file",
        "Correct what the summary names: the `--providers-file` path or the file's content. "
        "Register and update entries through `tessera providers`, which validates each change.",
    ),
    _guidance(
        "providers.audit",
        "A person compares the providers file with its audit file, from record "
        "`detail.broken_at` when it is given. The check has no fix, and `tessera providers` "
        "refuses changes while the chain is broken.",
    ),
    _guidance(
        "providers.trust",
        "Correct the provider trust file named by `--trust-file`; the summary says what was "
        "refused.",
    ),
    _guidance(
        "providers.frame_verdict_read",
        "Upgrade the guardian so its `status` returns `frame_record`, then set "
        "`salad_guardian_read` in the providers file or pass `tessera serve "
        "--salad-guardian-read FILE`. `detail.reason` says which part is missing.",
    ),
    _guidance(
        "providers.executor_profiles",
        "Register the named profile through `tessera providers`, and keep the profiles file an "
        "owner-only absolute JSON file. If the summary refuses the executor config, correct that "
        "first.",
    ),
    _guidance(
        "smoke.cpu",
        "Pull the pinned image in `detail.image` once with `docker pull`, then run the check "
        "again with `--smoke`; the smoke never pulls. If the image is present, read "
        "`detail.output`.",
    ),
    _guidance(
        "startup.serve.N",
        "Edit the file or `--serve-args` argument the message names. If the check did not "
        "complete, run `tessera serve --check-config` with the same arguments to see why.",
    ),
    _guidance(
        "startup.salad-executor.N",
        "Edit the file or `--executor-args` argument the message names. If the check did not "
        "complete, run the executor with `--check-config` and the same arguments to see why.",
    ),
    _guidance(
        "startup.salad-guardian.N",
        "Edit the file or `--guardian-args` argument the message names. If the check did not "
        "complete, run the guardian with `--check-config` and the same arguments to see why.",
    ),
    _guidance(
        "startup.route_width",
        "Set control's `salad_max_concurrent_routes` to at most the executors' summed "
        "`max_concurrent_paid_routes`, and that to at most the guardians' summed "
        "`max_open_billable_frames`. Split an executor too wide for one guardian into more pairs.",
    ),
    _guidance(
        "startup.width_journal_mode",
        "Stop every service and run `tessera db journal-mode --to wal`, or lower the width to 4 "
        "or less. If the journal mode could not be read, pass `--state-dir`.",
    ),
    _guidance(
        "startup.request_budget",
        "Give the guardian a `unix_socket` and set the executor's `guardian_socket` to the same "
        "path.",
    ),
    _guidance(
        "startup.guardian_labels",
        "Set a distinct `group_label` in each guardian config.",
    ),
    _guidance(
        "startup.guardian_total_cap",
        "Set each guardian's `total_cap_cents` so the sum is within the program budget, or raise "
        "the budget; with none there is nothing to compare. If it could not be compared, pass "
        "`--serve-args` and fix the cause in `detail.program_budget`.",
    ),
)

FALLBACK = Guidance(
    "(unlisted)",
    "unlisted-checks",
    "Read this check's summary and detail in the JSON report, then see the deploy check guide.",
)

_BY_KEY = {item.key: item for item in GUIDANCE}


def canonical_id(check_id: str) -> str:
    """The registry key for an emitted id: the config or startup label becomes ``N``."""
    match = _CONFIG_ID.fullmatch(check_id)
    if match is not None:
        return f"config.N.{match[1]}"
    match = _STARTUP_ID.fullmatch(check_id)
    if match is not None:
        return f"startup.{match[1]}.N"
    return check_id


def lookup(check_id: str) -> Guidance:
    """The guidance for a check id; ``FALLBACK`` for one this release does not list."""
    return _BY_KEY.get(canonical_id(check_id), FALLBACK)


def next_steps(checks: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """One entry per failed or warning check payload, in check order."""
    entries = []
    for check in checks:
        if check["status"] in ACTIONABLE:
            guidance = lookup(check["id"])
            entries.append(
                {
                    "id": check["id"],
                    "status": check["status"],
                    "next_step": guidance.next_step,
                    "doc": guidance.doc,
                }
            )
    return entries
