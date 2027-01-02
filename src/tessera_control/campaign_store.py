"""Campaign submission, approval, cancel and reads (ADR 0038).

Submission grants nothing. A human approves the exact spec digest; the runner (WP2)
then acts through ``campaign_delegation``. Everything here is one ``_mutate``
transaction per command, so state, events and the idempotency row commit together.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError

from . import campaign_heavy_guard_readout as heavy_guard_readout
from . import campaign_heavy_remote as heavy_remote
from . import (
    campaign_hold,
    campaign_placement,
    campaign_preapproval,
    control_stall,
    program_budget,
    provider_trust,
    research_experiment_checks,  # noqa: F401 - registers experiment check verifiers
    research_split_checks,  # noqa: F401 - registers the purged_walk_forward verifier
    smoke_credentials,
)
from .approval_trust import decision_provenance, require_decision_actor
from .availability import check_spec_availability
from .campaign_bookkeeping_hold import BookkeepingReplay
from .campaign_comparison import ComparisonRefused, compare_arms
from .campaign_completion_cancel import CompletionCancelRecovery
from .campaign_gates import (
    CampaignGateCommands,
    evaluate_unlock,
    readmission_requirements,
    record_evaluations,
)
from .campaign_hold import not_before_reaches
from .campaign_holdout import HTTP_REFUSAL_CODES, campaign_claims, check_unclaimed
from .campaign_image_pull import SECTION as image_pull_section
from .campaign_image_pull import latest_by_stage as image_pull_latest
from .campaign_io import (
    refuse_submitted_lineage,
    resolve_artifact,
    resolve_artifact_folder,
    resolve_image_refs,
    resolve_receipt_refs,
)
from .campaign_late_outputs import LateOutputRejudge
from .campaign_models import (
    GRANT_SETTLE_MARGIN_SECONDS,
    TERMINAL_CAMPAIGN,
    ApproveCampaign,
    CancelCampaign,
    SubmitCampaign,
    candidate_path,
    normalize,
    parse_spec,
    parse_spec_json,
    placement_candidates,
    spec_digest,
    stage_input_class,
    stage_output_class,
    stage_provider,
    submitted_metric_categories,
    topological_order,
)
from .campaign_pending_approval import pending_human_approval
from .campaign_problems import Refusals, request_refusal
from .campaign_read_scope import may_read, own_clause, reads_every_campaign
from .campaign_receipt_read import load_verified_receipt
from .campaign_remeasure import CampaignRemeasure
from .campaign_rerun import (
    RERUN_EVENT,
    RerunCampaign,
    RerunRefused,
    lineage_of,
    lineage_remaining,
    load_source,
    plan_rerun,
    rerun_tree,
    reruns_of,
)
from .campaign_salad_adapter import expand_with_registered
from .campaign_salad_commands import (  # noqa: F401
    SALAD_ACTIVE_PHASES,
    SaladWorkerCommands,
    _GuardianFinal,
)
from .campaign_salad_retry_default import with_salad_infra_retry_default
from .campaign_standing_store import StandingApprovalCommands
from .campaign_steering import CampaignSteeringCommands
from .campaign_unclaimed_recovery import UnclaimedRecovery
from .data_class import DataClassRefused, snapshot_data_class
from .execution import ExecutionStore
from .external_agents import ExternalAgentStore
from .plan_ref_visibility import PlanRefView, visible_claims
from .project_modules import MODULE_NOT_ACTIVATED, check_project_module
from .receipt_agent_view import agent_receipt_response
from .research_checks import check_required_checks
from .research_experiments import check_spec_experiments
from .research_modules import (
    check_server_module,
    pinned_required_checks,
    refuse_disabled_stored_pin,
)
from .snapshots import SnapshotStore
from .sqlite_diagnostics import caller_site, log_if_slow
from .store import (
    Conflict,
    Forbidden,
    NotFound,
    Store,
    StoreError,
    _connect,
    _parse_utc,
    _utc_string,
    canonical_digest,
    utc_now,
)

SALAD_REFUSAL = "salad-gpu-v1 stages are not enabled: no Salad profile is configured"
RUNNABLE_STATUSES = (
    "running",
    "stopping",
    "cancel_requested",
    "blocked",
    "paused_delegation_lapsed",
)
MAX_LISTED_INTENTS = 500
# Statuses a human may re-approve. Only the first two resume forward work; in the others
# a re-approval installs a live delegation for reduce-only cleanup and changes no status.
REAPPROVABLE_STATUSES = ("submitted", "paused_delegation_lapsed", "cancel_requested", "blocked")
FORWARD_APPROVAL_STATUSES = ("submitted", "paused_delegation_lapsed")


def _runner_hold_detail(
    started: float, marks: dict[str, float], changes: int, lock: str = "write"
) -> str:
    """Timings, row count, lock kind and code site of a slow runner transaction; never SQL or
    data. ``lock`` is ``write`` for ``runner_connection()`` (BEGIN IMMEDIATE) and ``shared`` for
    a ``runner_read()`` snapshot, which logs under the same ``slow_write_transaction`` prefix."""

    def ms(start: float | None, end: float | None) -> str:
        return "-" if start is None or end is None else f"{(end - start) * 1000:.0f}"

    locked, commit, done = marks.get("locked"), marks.get("commit"), marks.get("done")
    return (
        f"wait_ms={ms(started, locked)} body_ms={ms(locked, commit)} "
        f"commit_ms={ms(commit, done)} changes={changes} lock={lock} "
        f"site={caller_site(('campaign_store.py',))}"
    )


def _invalid(error: ValidationError, body: Any = None) -> StoreError:
    return request_refusal(error, body)


def infra_retry_policy(spec: Any) -> list[dict[str, Any]]:
    """What an approver is agreeing to for infrastructure retries (ADR 0058), stage by stage.

    The stored spec omits the policy fields at their defaults, so "off" would be invisible in
    it; this states every stage's bound, the exit codes that count, the providers a retry may
    move to, the pre-custody reallocation retries (ADR 0179) and the attempts its holds are
    counted over, always, and the startup retries (ADR 0270) when the spec has them."""
    return [
        {
            "stage_key": stage.key,
            "infra_retries": stage.retry.infra_retries,
            "infra_exit_codes": list(stage.retry.infra_exit_codes),
            "reroute_providers": list(stage.retry.reroute_providers),
            # ADR 0179: shown even at its default (2), which the stored spec omits.
            "max_reallocation_retries": stage.retry.max_reallocation_retries,
            "worst_case_attempts": stage.retry.hold_attempts,
            # ADR 0270: present only when the spec has startup retries, so an approver sees why
            # the worst case is higher (and that exit-1 retries are limited to this number).
            **(
                {"startup_retries": stage.retry.startup_retries}
                if stage.retry.startup_retries
                else {}
            ),
            # ADR 0060 addendum: present only when the spec enables class fallbacks.
            **(
                {"max_class_fallbacks": stage.retry.max_class_fallbacks}
                if stage.retry.max_class_fallbacks
                else {}
            ),
        }
        for stage in normalize(spec).stages
    ]


def _summary(row: Mapping[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in dict(row).items() if key != "spec_json"}
    return result


def _read_summary(row: Mapping[str, Any]) -> dict[str, Any]:
    """The summary plus, while an approved campaign waits for its ``not_before``, ``waiting``."""
    result = _summary(row)
    hold = campaign_hold.waiting(row["spec_json"], row["status"], _parse_utc(utc_now()))
    if hold is not None:
        result["waiting"] = hold
    return result


def _normal_upstream_outputs(normal: Any) -> Any:
    """``UpstreamOutputs`` over a normalized spec: a ``stage`` input is resolved to paths, so its
    sizes are the declared ``max_bytes`` of the upstream stage's outputs at exactly those paths."""
    declared = {stage.key: {o.path: o.max_bytes for o in stage.outputs} for stage in normal.stages}

    def find(source: Any) -> list[tuple[str, int]] | None:
        outputs = declared.get(source.stage)
        paths = list(getattr(source, "paths", None) or ())
        if outputs is None or not paths or any(outputs.get(path) is None for path in paths):
            return None
        return [(path, outputs[path]) for path in paths]

    return find


def _with_upstream(normal: Any, key: str) -> set[str]:
    """``key`` and every stage it reads from, directly or through other stages."""
    reads = {
        stage.key: {item.stage for item in stage.inputs if item.kind == "stage"}
        for stage in normal.stages
    }
    found: set[str] = set()
    pending = [key]
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(reads.get(current, ()))
    return found


class LicenseRefused(Conflict):
    """A provider's licence-label restriction refuses a stage's inputs (a permanent refusal for
    that provider; placement records it as ``license_label``). ``labels`` are the sorted
    effective labels that were refused."""

    def __init__(self, message: str = "", labels: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.labels: list[str] = sorted(labels)


class DataClassConflict(Conflict):
    """An input's data class the provider instance is not trusted to receive (ADR 0040).
    ``data_class`` is that class when the refusal names one (None for a mismatched code approval
    or an unreadable manifest); ADR 0141 records it as a structured cause."""

    def __init__(self, message: str = "", data_class: str | None = None) -> None:
        super().__init__(message)
        self.data_class = data_class


def _verified_spec_stages(spec_json: str, stored_digest: str) -> list | None:
    """The stages of a stored spec, only if the text still hashes to ``stored_digest``.

    The digest is recomputed exactly as at submit and approval (parse, then ``spec_digest``).
    A spec that was edited after approval is refused by name (``spec_digest_mismatch``) and
    never read. A spec that cannot be parsed cannot be verified: ``None`` (the caller refuses it
    as ``spec_unavailable``). The stages come from the verified parsed model, not from the raw
    text, so a field the model would drop is not read either."""
    try:
        parsed = parse_spec_json(spec_json)
        recomputed = spec_digest(parsed)
    except (ValueError, TypeError):
        return None
    if recomputed != stored_digest:
        raise ComparisonRefused(
            "spec_digest_mismatch",
            "The stored spec no longer matches the digest the receipt names.",
        )
    return parsed.model_dump(mode="json").get("stages")


class CampaignStore(
    CompletionCancelRecovery,
    LateOutputRejudge,
    UnclaimedRecovery,
    BookkeepingReplay,
    CampaignRemeasure,
    CampaignGateCommands,
    CampaignSteeringCommands,
    StandingApprovalCommands,
    SaladWorkerCommands,
    ExternalAgentStore,
):
    def __init__(self, state_dir):
        super().__init__(state_dir)

    # -- actor classification -------------------------------------------------------

    @staticmethod
    def _external_scope(connection: sqlite3.Connection, actor: Mapping[str, Any]) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM external_agent_scopes WHERE credential_id=?",
                (actor["credential_id"],),
            ).fetchone()
            is not None
        )

    def _require_action(
        self, connection: sqlite3.Connection, actor: dict[str, Any], action: str
    ) -> None:
        """External agents need the enrolled scope; workers never reach campaigns."""
        if actor.get("kind") == "worker":
            raise Forbidden("Workers cannot use campaigns.")
        if self._external_scope(connection, actor):
            self._scope(connection, actor, action)

    @staticmethod
    def _campaign(
        connection: sqlite3.Connection, actor: dict[str, Any], campaign_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """SELECT c.* FROM campaigns c JOIN projects p ON p.id = c.project_id
            WHERE c.id = ? AND p.org_id = ?""",
            (campaign_id, actor["org_id"]),
        ).fetchone()
        if row is None:
            raise NotFound("Campaign was not found.")
        Store._project(connection, actor, row["project_id"])
        return row

    @staticmethod
    def _readable_campaign(
        connection: sqlite3.Connection, actor: dict[str, Any], campaign_id: str
    ) -> sqlite3.Row:
        """``_campaign`` for a read (audit O-05): an agent finds only a campaign it submitted.

        The submitter filter is part of the one lookup query, so another agent's campaign and a
        missing id take the same path to the same ``NotFound``."""
        clause, args = own_clause(actor, "c.id")
        row = connection.execute(
            f"""SELECT c.* FROM campaigns c JOIN projects p ON p.id = c.project_id
            WHERE c.id = ? AND p.org_id = ?{clause}""",
            (campaign_id, actor["org_id"], *args),
        ).fetchone()
        if row is None:
            raise NotFound("Campaign was not found.")
        Store._project(connection, actor, row["project_id"])
        return row

    # -- spec reference checks (submit and approve) ---------------------------------

    @staticmethod
    def adapter_entries(connection: sqlite3.Connection, live: dict[str, Any], project_id: str):
        """The stage adapter's view of a pinned input: (path, sha256, size) of each file it holds.

        Reads only: a snapshot's recorded manifest (same project) or a pinned artifact resolved as
        an ``artifact`` input is at submit. Anything else is a 409 naming the input."""
        project = {"org_id": live["org_id"], "project_id": project_id}

        def entries(source: Any) -> list[tuple[str, str, int]]:
            if source.kind == "public_artifact":
                return []  # fetched on the provider (ADR 0097): no custody bytes
            if source.kind == "artifact":
                found = resolve_artifact(connection, project, source)
                return [(found.path, found.sha256, found.size_bytes)]
            if source.kind == "artifact_folder":  # ADR 0209: one entry per pinned file
                return [
                    (found.path, found.sha256, found.size_bytes)
                    for found in resolve_artifact_folder(connection, project, source)
                ]
            row = connection.execute(
                "SELECT manifest_json FROM source_snapshots WHERE id=? AND project_id=?",
                (source.snapshot_id, project_id),
            ).fetchone()
            if row is None:
                raise Conflict(f"Input {source.name!r}: the pinned snapshot was not found.")
            return [
                (e["relative_path"], e["sha256"], int(e["size"]))
                for e in json.loads(row["manifest_json"])["entries"]
            ]

        return entries

    @staticmethod
    def recorded_snapshot_class(connection: sqlite3.Connection, snapshot_id: str) -> str:
        """The ADR 0039 recorded class of a snapshot (the one source of truth).

        A thin reader over ``data_class.snapshot_data_class``: an unrecorded snapshot reads
        as private_derived. The spec's claim is never consulted.
        """
        return snapshot_data_class(connection, snapshot_id)["data_class"]

    @staticmethod
    def check_grant_lifetime(provider: Any, stage: Any) -> None:
        """Refuse a grant that expires before its stage can finish (ADR 0048).

        The grant is the only authority a run has, and the worker stops at its expiry, so a
        ``grant_ttl_seconds`` shorter than the stage's ``max_duration_seconds`` plus the
        settle margin can never complete. It is refused at admission with the reason."""
        from .campaign_steps import StepFailed

        try:
            # The provider decides the lifetime (a plugin may take it from its own config).
            ttl = int(provider.grant_request(None, None, stage).ttl_seconds)
        except StepFailed:
            return  # the worker lookup reports this refusal with its own reason
        except (AttributeError, TypeError):
            # A provider whose lifetime needs a live runner cannot be checked here; its
            # ``grant_request`` must be pure when called with ``None`` to be checked. The
            # skip is logged so a provider bug does not pass unnoticed.
            logging.getLogger("tessera.campaign_store").warning(
                "grant lifetime of stage %s not checked: provider needs a runner", stage.key
            )
            return
        required = int(stage.max_duration_seconds) + GRANT_SETTLE_MARGIN_SECONDS
        if ttl < required:
            raise Conflict(
                f"Stage {stage.key!r}: grant_shorter_than_stage_duration: grant_ttl_seconds "
                f"{ttl} is shorter than max_duration_seconds "
                f"{int(stage.max_duration_seconds)} plus the {GRANT_SETTLE_MARGIN_SECONDS}s "
                f"settle margin ({required}s), so the grant would expire before the stage "
                "can finish; raise grant_ttl_seconds or lower max_duration_seconds."
            )

    @staticmethod
    def stage_worker(provider: Any, stage: Any) -> str | None:
        """The worker principal the provider would grant this stage to (a pure lookup)."""
        from .campaign_steps import StepFailed

        try:
            return provider.grant_request(None, None, stage).worker_principal_id
        except StepFailed as error:
            raise Conflict(f"Stage {stage.key!r}: {error.detail}") from None

    @staticmethod
    def trust_hint(provider_id: str, worker: str | None, cls: str = "private_derived") -> str:
        """What the operator adds to the provider trust file to admit ``cls``.

        Provider trust stays explicit operator policy: this only names the entry."""
        who = worker or "<worker principal id>"
        return (
            f'To admit it, make the provider trust file\'s "providers" entry for '
            f'"{provider_id}" list "{cls}" under data_classes and "{who}" under '
            "worker_principal_ids (merge into the existing entry; do not replace it, or other "
            "listed workers lose access), then restart serve."
        )

    @staticmethod
    def check_stage_inputs(
        connection: sqlite3.Connection,
        stage: Any,
        provider: Any,
        approval_digest: str | None = None,
        *,
        spec: Any = None,
        scope: tuple[str, str] | None = None,
    ) -> frozenset[str] | None:
        """ADR 0040 section 4: every input must be one the provider instance may receive.

        A snapshot input goes through ``provider_admits`` (recorded class and code approval);
        a stage or artifact input is always ``private_derived``. Raises Conflict (409) naming
        the stage, input, provider and worker principal; used at submit, at approve and again
        when the runner reserves the stage. Returns the effective licence labels checked
        (None when the provider is unrestricted).
        """
        from .licensed_inputs import require_stage_allowed

        # First: licensed inputs, through lineage too, reach rented compute (Salad included) only
        # under approved policies naming its tier; else a permanent ``license_label`` refusal.
        require_stage_allowed(connection, stage, spec, scope)
        # Then: experimental data (the experimental security master) is never gate evidence.
        from .experimental_inputs import require_stage_not_experimental

        require_stage_not_experimental(connection, stage, spec, scope)
        worker = CampaignStore.stage_worker(provider, stage)
        narrowed = frozenset(stage.send_classes) if stage.send_classes else None
        who = f"provider {stage.provider!r} with worker principal {worker!r}"
        for source in stage.inputs:
            if source.kind == "public_artifact":
                continue  # public data fetched on the provider (ADR 0097): never custody
            if source.kind == "snapshot":
                try:
                    provider_trust.provider_admits(
                        connection,
                        stage.provider,
                        worker,
                        source.snapshot_id,
                        narrowed,
                        approval_digest,
                    )
                except DataClassRefused as error:
                    hint = ""
                    if error.admit_class is not None:
                        hint = " " + CampaignStore.trust_hint(
                            stage.provider, worker, error.admit_class
                        )
                    raise DataClassConflict(
                        f"Stage {stage.key!r} input {source.name!r}: {error} ({who}).{hint}",
                        error.data_class,
                    ) from None
            elif not provider_trust.provider_admits_class(
                stage.provider,
                worker,
                "private_derived",
                narrowed,
                approval_digest,
                connection=connection,
            ):
                raise DataClassConflict(
                    f"Stage {stage.key!r} input {source.name!r} is derived data and {who} is "
                    "not trusted to receive private_derived (provider trust setting). "
                    + CampaignStore.trust_hint(stage.provider, worker),
                    "private_derived",
                )
        return CampaignStore.check_license_labels(connection, stage, spec, scope)

    @staticmethod
    def check_license_labels(
        connection: sqlite3.Connection,
        stage: Any,
        spec: Any,
        scope: tuple[str, str] | None,
    ) -> frozenset[str] | None:
        """Licence-label placement guard (fail closed).

        A provider whose trust entry lists ``allowed_license_labels`` receives a stage only if
        every effective label of every input (snapshot labels, inherited through lineage) is in
        that list; a provider the trust file does not list, or lists without the key while
        it is third-party (or unregistered), may receive only ``unlabelled`` data; an
        operator-owned provider listed without the key is unrestricted (ADR 0113 amendment
        2026-11-23). When the labels cannot be
        determined for a restricted provider the stage is refused, never admitted. A busy or
        locked database (``sqlite3.OperationalError``) is transient and propagates so the
        caller retries; it is never turned into a refusal. Returns the labels checked."""
        policy = provider_trust.current_policy(connection)
        allowed = policy.allowed_license_labels(stage.provider)
        if allowed is None:
            return None
        from . import license_labels

        if spec is None or scope is None:
            raise Conflict(
                f"Stage {stage.key!r}: provider {stage.provider!r} restricts licence labels and "
                "they cannot be determined here; refused (fail closed)."
            )
        try:
            labels = license_labels.stage_labels(
                connection, spec, stage.key, org_id=scope[0], project_id=scope[1]
            )
        except sqlite3.OperationalError:
            raise
        except Exception:  # noqa: BLE001 - an unreadable lineage is a refusal, never an admit
            raise Conflict(
                f"Stage {stage.key!r}: licence labels of its inputs could not be determined for "
                f"provider {stage.provider!r}; refused (fail closed)."
            ) from None
        reason = license_labels.license_refusal(stage.provider, labels, policy)
        if reason:
            raise LicenseRefused(f"Stage {stage.key!r}: {reason}", labels)
        return frozenset(labels)

    @staticmethod
    def _check_worker(
        connection: sqlite3.Connection, live: dict[str, Any], project_id: str, worker_id: str
    ) -> None:
        try:
            worker = Store._live_principal(
                connection, {"id": worker_id, "org_id": live["org_id"]}, audience="worker"
            )
        except Forbidden:
            raise Conflict("Campaign worker is not registered.") from None
        if (
            worker["kind"] != "worker"
            or worker["role"] != "agent"
            or worker["project_id"] != project_id
        ):
            raise Conflict("Campaign worker is not authorized for this project.")

    def _check_references(
        self,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        project_id: str,
        spec: Any,
        campaign_id: str | None = None,
        found: Refusals | None = None,
    ) -> None:
        """Check a parsed spec against the control plane.

        Raises the first refusal, or with a collecting ``found`` records every one there. The
        order is the same either way. A check that needs a stage's inputs is not run for a
        stage where one did not resolve (or that reads such a stage): it could only repeat it."""
        found = Refusals(collect=False) if found is None else found
        # ADR 0192: a module pin must match the live registry (submit, approve, delegated
        # approve and standing start all pass here) and the as-of check must hold.
        found.run("module_pin_refused", "module_digest", check_server_module, connection, spec)
        # The project's own choice of modules, next to the server's: both must hold.
        found.run(
            MODULE_NOT_ACTIVATED, "module_id", check_project_module, connection, project_id, spec
        )
        required = pinned_required_checks(spec)
        found.run(
            "availability_refused", "spec", check_spec_availability, connection, spec, required
        )
        # ADR 0194: bound experiments must be locked and current (unless allowed).
        found.run("experiment_refused", "experiments", check_spec_experiments, connection, spec)
        # Fail closed on every other required check (unknown or unverifiable refuses).
        for check in required:
            found.run(
                "required_check_refused",
                "module_id",
                check_required_checks,
                connection,
                spec,
                (check,),
            )
        normal = normalize(spec)
        # ADR 0060: every approved candidate passes the checks the stage's own provider does,
        # here and again whenever the runner places the stage.
        providers: dict[tuple[str, str], Any] = {}
        for index, stage in enumerate(normal.stages):
            for position, candidate in enumerate(placement_candidates(stage)):
                self._check_candidate(
                    connection,
                    live,
                    project_id,
                    normal,
                    candidate,
                    candidate_path(index, position),
                    providers,
                    found,
                )
        if normal.worker_principal_id is not None:
            found.run(
                "worker_refused",
                "worker_principal_id",
                self._check_worker,
                connection,
                live,
                project_id,
                normal.worker_principal_id,
            )
        digest = provider_trust.current_policy(connection).digest
        project = {"org_id": live["org_id"], "project_id": project_id}
        admission = {"spec": normal, "scope": (live["org_id"], project_id)}
        unresolved: set[str] = set()
        for index, stage in enumerate(normal.stages):
            at = f"stages[{index}]"
            for position, source in enumerate(stage.inputs):
                if not found.run(
                    "input_refused",
                    f"{at}.inputs[{position}]",
                    self._check_input,
                    connection,
                    live,
                    project,
                    source,
                ):
                    unresolved.add(stage.key)
            if unresolved and unresolved & _with_upstream(normal, stage.key):
                continue
            found.run(
                "code_input_refused",
                f"{at}.code_input",
                self._check_code_input,
                connection,
                stage,
            )
            found.run(
                "build_context_refused",
                f"{at}.build",
                self._check_build_context,
                connection,
                stage,
            )
            for position, candidate in enumerate(placement_candidates(stage)):
                provider = providers.get((stage.key, candidate.provider))
                if provider is None:
                    continue  # refused above as unknown
                found.run(
                    "input_not_admitted",
                    candidate_path(index, position),
                    self.check_stage_inputs,
                    connection,
                    candidate,
                    provider,
                    digest,
                    **admission,
                )
            for position, provider_id in enumerate(stage.retry.reroute_providers):
                # Every provider an infrastructure retry may move to is checked as the stage's
                # own is, at submit and approval (ADR 0058, ADR 0047).
                found.run(
                    "reroute_refused",
                    f"{at}.retry.reroute_providers[{position}]",
                    self.check_reroute,
                    connection,
                    project_id,
                    stage,
                    provider_id,
                    digest,
                    **admission,
                )
        found.run(
            "holdout_refused",
            "stages",
            self._check_unclaimed,
            connection,
            project_id,
            spec,
            campaign_id,
        )

    def _check_candidate(
        self,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        project_id: str,
        normal: Any,
        stage: Any,
        at: str,
        providers: dict[tuple[str, str], Any],
        found: Refusals,
    ) -> None:
        """One placement candidate of a stage against its provider (not its inputs)."""

        def registered() -> None:
            try:
                providers[stage.key, stage.provider] = stage_provider(stage.provider)
            except KeyError:
                raise Conflict(
                    f"Stage {stage.key!r} names unknown compute provider {stage.provider!r}."
                ) from None

        def scratch() -> None:
            if stage.scratch_bytes is not None and not getattr(provider, "grants_scratch", False):
                raise Conflict(
                    f"Stage {stage.key!r}: provider {stage.provider!r} does not grant a "
                    "scratch request (scratch_bytes applies to worker-grant CPU providers)."
                )

        def narrowing() -> None:
            try:
                provider_trust.check_narrowing(
                    stage.provider,
                    None if stage.send_classes is None else list(stage.send_classes),
                    self.stage_worker(provider, stage),
                    connection=connection,
                )
            except ValueError as error:
                raise Conflict(f"Stage {stage.key!r}: {error}") from None

        if not found.run("unknown_provider", f"{at}.provider", registered):
            return
        provider = providers[stage.key, stage.provider]
        found.run("scratch_unsupported", f"{at.split('.')[0]}.scratch_bytes", scratch)
        found.run("provider_refused_stage", at, provider.check_stage, connection, project_id, stage)
        check_contract = getattr(provider, "check_adapted_input", None)
        if check_contract is not None:
            found.run(
                "adapted_input_stale",
                at,
                check_contract,
                connection,
                stage,
                self.adapter_entries(connection, live, project_id),
                _normal_upstream_outputs(normal),
            )
        found.run(
            "grant_shorter_than_stage",
            f"{at.split('.')[0]}.grant_ttl_seconds",
            self.check_grant_lifetime,
            provider,
            stage,
        )
        found.run("send_classes_refused", f"{at.split('.')[0]}.send_classes", narrowing)

    @staticmethod
    def _check_input(
        connection: sqlite3.Connection, live: dict[str, Any], project: dict[str, Any], source: Any
    ) -> None:
        """A pinned input names something of this project with the pinned digest and class."""
        if source.kind == "artifact":
            resolve_artifact(connection, project, source)
        if source.kind == "artifact_folder":
            resolve_artifact_folder(connection, project, source)
        if source.kind != "snapshot":
            return  # stage, public_artifact (ADR 0097): no snapshot admission
        snapshot = SnapshotStore._snapshot(connection, live, source.snapshot_id)
        if snapshot["project_id"] != project["project_id"] or snapshot["digest"] != source.digest:
            raise Conflict("Campaign input snapshot does not match its pinned digest.")
        if (
            source.data_class == "public"
            and snapshot_data_class(connection, source.snapshot_id)["data_class"] != "public"
        ):
            raise Conflict(
                "Campaign input snapshot is not recorded public (ADR 0039) "
                "and cannot be declared public."
            )

    @staticmethod
    def _check_unclaimed(
        connection: sqlite3.Connection, project_id: str, spec: Any, campaign_id: str | None
    ) -> None:
        try:
            # ADR 0068: a sealed partition opens once per scope; a claimed one is refused here
            # as well as at the claim itself.
            check_unclaimed(connection, project_id, spec, campaign_id)
        except ValueError as error:
            conflict = Conflict(str(error))
            code = getattr(error, "code", None)
            if isinstance(code, str):
                conflict.code = code  # type: ignore[attr-defined]
            if code in HTTP_REFUSAL_CODES:
                # docs/trading-module-v1.md: at submit, approval and the other admission routes
                # that run this check (validate, approved submissions, standing approvals; all
                # intentional), the documented refusals are a 409 carrying the typed code.
                # The plain-HTTP handler adds it for this marker only; ``sealed_partition``
                # has no top-level code.
                conflict.coded_refusal = True  # type: ignore[attr-defined]
            raise conflict from None

    @staticmethod
    def _check_code_input(connection: sqlite3.Connection, stage: Any) -> None:
        """ADR 0095: a stage's code input is a non-empty pinned snapshot whose code approval, if
        it has one, still matches its files. Trust and destination checks are the ordinary
        input checks (``check_stage_inputs``); this only refuses a bundle that cannot be code."""
        if stage.code_input is None:
            return
        from .code_approval import _entries, snapshot_code_approval

        source = next(
            (i for i in stage.inputs if i.name == stage.code_input and i.kind == "snapshot"), None
        )
        if source is None:  # validate_structure refuses this; fail closed if it ever slips
            raise Conflict(f"Stage {stage.key!r}: code_input is not a pinned snapshot input.")
        try:
            files = _entries(connection, source.snapshot_id)
        except (ValueError, TypeError, KeyError):
            files = []
        if not files:
            raise Conflict(
                f"Stage {stage.key!r}: code_input {stage.code_input!r} holds no files, so it "
                "cannot carry the stage's code."
            )
        approval = snapshot_code_approval(connection, source.snapshot_id)
        if approval is not None and approval.get("valid") is not True:
            raise Conflict(
                f"Stage {stage.key!r}: code_input {stage.code_input!r} has a code approval that "
                "does not match its files."
            )

    @staticmethod
    def _check_build_context(connection: sqlite3.Connection, stage: Any) -> None:
        """ADR 0123: an image-build stage's context is baked into layers that are pushed to a
        registry, so it must be a snapshot recorded public with no private-code approval, and the
        Dockerfile must be one of its files. Registry and trust are checked elsewhere."""
        if stage.build is None:
            return
        from .code_approval import _entries, snapshot_code_approval

        label = f"Stage {stage.key!r}: build context {stage.build['context_input']!r}"
        source = next(
            (
                i
                for i in stage.inputs
                if i.name == stage.build["context_input"] and i.kind == "snapshot"
            ),
            None,
        )
        if source is None:  # validate_structure refuses this; fail closed if it ever slips
            raise Conflict(f"{label} is not a pinned snapshot input.")
        recorded = snapshot_data_class(connection, source.snapshot_id)["data_class"]
        if recorded != "public":
            raise Conflict(
                f"{label} is recorded {recorded}, not public: a build context is pushed inside "
                "the image and is never private data."
            )
        if snapshot_code_approval(connection, source.snapshot_id) is not None:
            raise Conflict(
                f"{label} has a private code approval: approved private code is never baked "
                "into a pushed image."
            )
        try:
            files = {entry["relative_path"] for entry in _entries(connection, source.snapshot_id)}
        except (ValueError, TypeError, KeyError):
            files = set()
        if stage.build["dockerfile"] not in files:
            raise Conflict(
                f"{label} holds no file {stage.build['dockerfile']!r} to use as the Dockerfile."
            )

    @staticmethod
    def check_reroute(
        connection: sqlite3.Connection,
        project_id: str,
        stage: Any,
        provider_id: str,
        digest: Any,
        *,
        spec: Any = None,
        scope: tuple[str, str] | None = None,
    ) -> Any:
        """One reroute target must be registered, an unbilled worker-grant provider of the
        stage's runtime, pass the provider's own stage check and the trust narrowing, and be
        trusted to receive the stage's inputs. Raises Conflict naming what failed; returns
        the stage as it would run there. The runner repeats it when it reserves the retry, so
        a registry or trust change after approval is honoured."""
        try:
            provider = stage_provider(provider_id)
        except KeyError:
            raise Conflict(
                f"Stage {stage.key!r}: reroute provider {provider_id!r} is not registered."
            ) from None
        descriptor = provider.descriptor
        if (
            descriptor.kind != "worker_grant"
            or descriptor.billable
            or stage.runtime not in descriptor.runtimes
        ):
            raise Conflict(
                f"Stage {stage.key!r}: reroute provider {provider_id!r} cannot run this "
                "stage (it must be an unbilled worker-grant provider of the same runtime)."
            )
        moved = dataclasses.replace(
            stage, provider=provider_id, worker_principal_id=None, provider_config={}
        )
        provider.check_stage(connection, project_id, moved)
        try:
            provider_trust.check_narrowing(
                provider_id,
                None if moved.send_classes is None else list(moved.send_classes),
                CampaignStore.stage_worker(provider, moved),
                connection=connection,
            )
        except ValueError as error:
            raise Conflict(f"Stage {stage.key!r}: {error}") from None
        CampaignStore.check_stage_inputs(
            connection, moved, provider, digest, spec=spec, scope=scope
        )
        return moved

    # -- commands -------------------------------------------------------------------

    @staticmethod
    def _resolve_image_refs(connection, live, project_id, spec, predecessors):
        """ADR 0123: ``image_from`` becomes the literal built image, before the Salad adapter
        expansion reads the image and before the spec is digested. Returns the spec and the
        predecessor names it used."""
        if getattr(spec, "version", None) != 2 or not any(
            stage.image_from is not None for stage in spec.stages
        ):
            return spec, set()
        value = spec.model_dump(mode="json")
        project = {"org_id": live["org_id"], "project_id": project_id}
        try:
            resolved, used = resolve_image_refs(connection, project, value, predecessors)
        except StoreError:
            # Refused: name every reference that is, one stage at a time.
            found = Refusals()
            for index, stage in enumerate(value["stages"]):
                if stage.get("image_from"):
                    found.run(
                        "image_from_refused",
                        f"stages[{index}].image_from",
                        resolve_image_refs,
                        connection,
                        project,
                        {"stages": [stage]},
                        predecessors,
                    )
            found.raise_found()
            raise
        try:
            return parse_spec(resolved), used
        except ValidationError as error:
            raise _invalid(error, {"spec": resolved}) from None

    @staticmethod
    def _resolve_receipt_refs(
        connection,
        live,
        project_id,
        spec,
        predecessors,
        raw=None,
        used_predecessors=(),
        rerun=False,
    ):
        if raw is not None:
            refuse_submitted_lineage(raw, allow_image_lineage=rerun)
        # ADR 0276: a preflight campaign's outputs are never another campaign's inputs (they
        # are short probe runs and can never be scored).
        found = Refusals()
        for name, ident in sorted(predecessors.items()):
            found.run(
                "preflight_output_input",
                f"predecessors.{name}",
                CampaignStore._check_predecessor,
                connection,
                live,
                project_id,
                name,
                ident,
            )
        value = spec.model_dump(mode="json")
        project = {"org_id": live["org_id"], "project_id": project_id}
        try:
            resolved = resolve_receipt_refs(connection, project, value, predecessors)
        except StoreError:
            # Refused: name every reference that is, one input at a time.
            for index, stage in enumerate(value["stages"]):
                for position, item in enumerate(stage.get("inputs", [])):
                    if item.get("kind") == "receipt_output":
                        found.run(
                            "receipt_output_refused",
                            f"stages[{index}].inputs[{position}]",
                            resolve_receipt_refs,
                            connection,
                            project,
                            {"stages": [{"key": stage["key"], "inputs": [item]}]},
                            predecessors,
                        )
            found.raise_found()
            raise
        found.raise_found()
        # A predecessor must be named by some input or stage ``image_from``; one nothing
        # references is refused, whether or not another predecessor was used.
        referenced = set(used_predecessors) | {
            item["predecessor"]
            for stage in value.get("stages", [])
            for item in stage.get("inputs", [])
            if item.get("kind") == "receipt_output" and item.get("predecessor") is not None
        }
        for name in sorted(set(predecessors) - referenced):
            found.add(
                "unused_predecessor",
                f"predecessors.{name}",
                Conflict("predecessors were given but no input references one."),
            )
        found.raise_found()
        if resolved == value:
            return spec
        try:
            return parse_spec(resolved)
        except ValidationError as error:
            raise _invalid(error, {"spec": resolved}) from None

    @staticmethod
    def _check_predecessor(connection, live, project_id, name, ident) -> None:
        row = connection.execute(
            "SELECT spec_json FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
            (ident, live["org_id"], project_id),
        ).fetchone()
        if row is not None and json.loads(row["spec_json"]).get("preflight_of") is not None:
            raise Conflict(
                f"Predecessor {name!r} is a preflight campaign: its outputs cannot be used "
                "by another campaign."
            )

    def _prepare_submission(self, connection, live, project_id, body, raw_spec, *, rerun=False):
        """``_prepare_spec``, reading the spec as its request model did, so that a module that is
        not active is refused as that and not for the metric categories it would register."""
        with submitted_metric_categories(body.spec):
            return self._prepare_spec(connection, live, project_id, body, raw_spec, rerun=rerun)

    def _prepare_spec(self, connection, live, project_id, body, raw_spec, *, rerun):
        """Everything submit decides about a request before it writes: who may submit, the exact
        spec that would be stored and every check on it. ``validate_campaign_spec`` and
        ``submit_campaign`` both call this and add no spec check of their own, so they cannot
        differ. Returns ``(spec, its normal form)`` or raises a refusal carrying every problem.

        A step that rewrites the spec (image and receipt references, the Salad adapter, the
        heavy-stage candidate) refuses on its own: what follows reads its result. ``rerun`` is
        a re-run's stored spec, which keeps its lineage records and is not defaulted again."""
        self._project(connection, live, project_id)
        self._require_action(connection, live, "campaign:submit")
        if live["role"] not in {"human", "agent"}:
            raise Forbidden("This credential cannot submit campaigns.")
        # ADR 0076/0077: a Salad adapter request becomes the explicit candidate before the spec
        # is digested; the identity for a spec without one.
        # ADR 0215: a fresh Salad stage that leaves retry.infra_retries unset gets the Salad
        # default written in before the digest; a re-run keeps its stored value.
        submitted = body.spec if rerun else with_salad_infra_retry_default(body.spec)
        # ADR 0123: image_from becomes the built image before expansion and the digest.
        image_spec, used_predecessors = self._resolve_image_refs(
            connection, live, project_id, submitted, body.predecessors
        )
        entries = self.adapter_entries(connection, live, project_id)
        spec = expand_with_registered(image_spec, entries, tenant=(live["org_id"], project_id))
        # ADR 0080: receipt_output references become pinned artifact inputs before the
        # spec is digested, so approval binds the exact bytes and lineage.
        spec = self._resolve_receipt_refs(
            connection,
            live,
            project_id,
            spec,
            body.predecessors,
            raw_spec,
            used_predecessors,
            rerun=rerun,
        )
        # ADR 0276: a preflight campaign's outputs never feed another campaign.
        from .campaign_preflight import preflight_sources

        found = Refusals()
        preflights = set(preflight_sources(connection, live["org_id"], spec))
        for index, stage in enumerate(spec.stages if preflights else ()):
            for position, item in enumerate(stage.inputs):
                if getattr(item, "campaign_id", None) in preflights:
                    found.add(
                        "preflight_output_input",
                        f"stages[{index}].inputs[{position}]",
                        Conflict(
                            "An input pins an output of a preflight campaign: preflight outputs "
                            "never feed another campaign."
                        ),
                    )
        # ADR 0141: the operator's remote candidate for heavy stages, before the digest.
        spec = heavy_remote.apply(self, connection, live, project_id, spec, entries)
        normal = normalize(spec)
        # About the credential, not the spec: refused at once.
        smoke_credentials.check_submission(connection, live, normal)
        self._check_references(connection, live, project_id, spec, found=found)
        found.raise_found()
        return spec, normal

    def submit_campaign(
        self,
        principal,
        project_id,
        key,
        digest,
        payload,
        *,
        lineage=None,
        agent_run=None,
        agent_recheck=None,
    ) -> tuple[int, dict]:
        """``agent_run``: the submitting run's ``{run_id, root_run_id}`` when the agent loop
        commits the submit; recorded on the ``campaign.submitted`` event (``self_approval``)."""
        command = self.submission_command(
            project_id, payload, lineage=lineage, agent_run=agent_run, agent_recheck=agent_recheck
        )
        return self._mutate(
            principal, key, "POST", f"/projects/{project_id}/campaigns", digest, command
        )

    def submission_command(
        self, project_id, payload, *, lineage=None, agent_run=None, agent_recheck=None
    ):
        """The ``_mutate`` command that checks and stores one submission.

        A wave runs several in one transaction (``campaign_wave.submit_wave``), so every
        campaign passes exactly the checks of a single submit."""
        try:
            body = SubmitCampaign.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error, payload) from None
        raw_spec = payload.get("spec") if isinstance(payload, dict) else None

        def command(connection, live):
            spec, normal_spec = self._prepare_submission(
                connection, live, project_id, body, raw_spec, rerun=lineage is not None
            )
            encoded_spec = json.dumps(spec.model_dump(mode="json"), sort_keys=True)
            spec_hash = spec_digest(spec)
            if lineage is not None:
                # The tree's budget is re-read here, under the write lock, so two re-runs planned
                # against the same state cannot both fit (ADR 0074): the plan's check gives the
                # good message, this one is the bound.
                parent = connection.execute(
                    "SELECT * FROM campaigns WHERE id=?", (lineage["rerun_of"],)
                ).fetchone()
                left = 0 if parent is None else lineage_remaining(connection, parent)
                if spec.budget_cap_cents > left:
                    raise Conflict(
                        f"The tree's remaining budget ({max(left, 0)} cents) no longer covers this "
                        f"re-run's cap of {spec.budget_cap_cents} cents: another re-run was "
                        "submitted since it was planned."
                    )
                if agent_recheck is not None:
                    # A loop agent's retry limits (the exit-1 rerun count, the tree's agent
                    # retry budget, the rate guard) are counted again under the write lock, so
                    # two concurrent re-runs cannot both pass them (ADR 0281).
                    agent_recheck(connection, live)
            now, ident = utc_now(), "campaign_" + uuid.uuid4().hex
            campaign = {
                "id": ident,
                "org_id": live["org_id"],
                "project_id": project_id,
                "spec_json": encoded_spec,
                "spec_digest": spec_hash,
                "status": "submitted",
                "stop_reason": None,
                "budget_cap_cents": spec.budget_cap_cents,
                "held_cents": 0,
                "settled_cents": 0,
                "revision": 1,
                "submitted_by_principal_id": live["id"],
                "submitted_credential_id": live["credential_id"],
                "created_at": now,
                "updated_at": now,
            }
            connection.execute(
                """INSERT INTO campaigns VALUES (:id,:org_id,:project_id,:spec_json,:spec_digest,
                :status,:stop_reason,:budget_cap_cents,:held_cents,:settled_cents,:revision,
                :submitted_by_principal_id,:submitted_credential_id,:created_at,:updated_at)""",
                campaign,
            )
            for index, stage_key in enumerate(topological_order(spec)):
                connection.execute(
                    """INSERT INTO campaign_stages (campaign_id, stage_key, topo_index, status,
                    prep_phase, input_data_class, output_data_class, revision, updated_at,
                    provider_id) VALUES (?, ?, ?, 'pending', 'none', ?, ?, 1, ?, ?)""",
                    (
                        ident,
                        stage_key,
                        index,
                        stage_input_class(spec, stage_key),
                        stage_output_class(spec, stage_key),
                        now,
                        normal_spec.stage(stage_key).provider,
                    ),
                )
            self._event(
                connection,
                live,
                project_id,
                None,
                "campaign.submitted",
                1,
                {
                    "campaign_id": ident,
                    "spec_digest": spec_hash,
                    "stage_keys": [stage.key for stage in spec.stages],
                    **({} if agent_run is None else {"agent_run": dict(agent_run)}),
                },
            )
            if lineage is not None:
                # The link to the campaign this one re-runs, in the same transaction (ADR 0069).
                self._event(
                    connection,
                    live,
                    project_id,
                    None,
                    RERUN_EVENT,
                    1,
                    {"campaign_id": ident, **lineage},
                )
            return 201, {
                **_summary(campaign),
                "spec": spec.model_dump(mode="json"),
                "infra_retry_policy": infra_retry_policy(spec),
                **({} if lineage is None else {"rerun": lineage}),
            }

        return command

    def rerun_campaign(self, principal, campaign_id, key, digest, payload) -> tuple[int, dict]:
        """Submit a new campaign that re-runs a finished one's failed stages (or its identical
        spec) and reuses its succeeded outputs (ADR 0069). It is an ordinary submission: it
        grants nothing and a person approves the new digest."""
        try:
            request = RerunCampaign.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None
        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            self._require_action(connection, actor, "campaign:submit")
            if request.mode == "failed_stages":
                # Reusing outputs hands the caller their digests (in the pins and the receipt):
                # the same scope the offline retry tool needs to read them.
                self._require_action(connection, actor, "artifact:read")
            retry_rule = None
            old = self._readable_campaign(connection, actor, campaign_id)
            project_id = old["project_id"]
            request_digest = canonical_digest(payload)
            stored = connection.execute(
                """SELECT request_digest, response_json FROM idempotency WHERE principal_id=?
                AND org_id=? AND idempotency_key=? AND method='POST' AND path=?""",
                (actor["id"], actor["org_id"], key, f"/projects/{project_id}/campaigns"),
            ).fetchone()
            if stored is None:
                from . import agent_campaign_ops as agent_ops

                # ADR 0281: a loop agent retries only its own campaign's infrastructure
                # failures, within the stages' own retry budget, with a plain-words reason
                # (read here for the good message; the submit below counts them again, with
                # the tree's budget, under its write lock). A replay answers from the record.
                retry_rule = agent_ops.check_retry(connection, actor, old, request)
            source = None if stored is not None else load_source(connection, old)
        finally:
            connection.close()
        if stored is not None:
            earlier = json.loads(stored["response_json"]).get("rerun") or {}
            if (
                earlier.get("rerun_of") == campaign_id
                and earlier.get("request_digest") == request_digest
            ):
                # The same request again: answer from the record without planning, so a custody
                # or output change since then cannot turn a replay into a refusal.
                def refuse(connection, live):
                    raise Conflict("The recorded re-run could not be replayed.")

                return self._mutate(
                    principal,
                    key,
                    "POST",
                    f"/projects/{project_id}/campaigns",
                    stored["request_digest"],
                    refuse,
                )
            source = None
            connection = _connect(self.database_path)
            try:
                source = load_source(
                    connection, self._readable_campaign(connection, actor, campaign_id)
                )
            finally:
                connection.close()
        try:
            plan = plan_rerun(source, request)
        except RerunRefused as error:
            raise Conflict(str(error)) from None
        plan["lineage"]["request_digest"] = request_digest
        if request.reason is not None:
            plan["lineage"]["reason"] = request.reason
        if stored is None and retry_rule == "exit1_identical":
            # Recorded on the lineage event so the per-campaign exit-1 rerun count survives.
            plan["lineage"]["agent_rule"] = retry_rule
        try:
            body = SubmitCampaign.model_validate({"spec": plan["spec"]}).model_dump(mode="json")
        except ValidationError as error:
            raise Conflict("The re-run spec is not valid: " + str(_invalid(error))) from None
        agent_recheck = None
        if stored is None and retry_rule:
            from . import agent_campaign_ops as agent_ops

            def agent_recheck(connection, live):
                # A campaign that is gone (or no longer readable) by now is a 404 here too.
                current = self._readable_campaign(connection, live, campaign_id)
                again = agent_ops.check_retry(connection, live, current, request)
                if (again == agent_ops.EXIT1_RULE) != (retry_rule == agent_ops.EXIT1_RULE):
                    raise Conflict("The re-run's retry rule changed since it was planned.")

        # Digested as the submit route digests its body, so a replay and a plain submit agree.
        return self.submit_campaign(
            principal,
            project_id,
            key,
            canonical_digest(body),
            body,
            lineage=plan["lineage"],
            agent_recheck=agent_recheck,
        )

    def approve_campaign(self, principal, campaign_id, key, digest, payload) -> tuple[int, dict]:
        try:
            body = ApproveCampaign.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            campaign = self._readable_campaign(connection, live, campaign_id)
            if live["role"] != "human":
                raise Forbidden("A human must approve a campaign.")
            require_decision_actor(live, forbidden=Forbidden)
            # A key already used to approve another campaign is a client bug (a batch helper
            # reusing one key): refuse it loudly instead of letting the second approval pass
            # as if it were the first. The same key and campaign with another body is refused
            # by the idempotency check itself (409). An approval made through the owner's inbox
            # is stored under the inbox item's path, which other inbox actions share.
            reused = connection.execute(
                """SELECT 1 FROM idempotency WHERE principal_id=? AND org_id=?
                AND idempotency_key=? AND method='POST' AND (
                    (path LIKE '/campaigns/%/approve' AND path<>?)
                    OR (path LIKE '/inbox/campaign_approval:%/decide' AND path<>?
                        AND json_extract(response_json,'$.action')='approve')
                ) LIMIT 1""",
                (
                    live["id"],
                    live["org_id"],
                    key,
                    f"/campaigns/{campaign_id}/approve",
                    f"/inbox/campaign_approval:{campaign_id}/decide",
                ),
            ).fetchone()
            if reused is not None:
                raise Conflict(
                    "Idempotency key was already used to approve a different campaign; "
                    "use a fresh key for each approval."
                )
            if (
                campaign["revision"] != body.expected_revision
                or campaign["spec_digest"] != body.expected_spec_digest
            ):
                raise Conflict("Campaign revision or spec digest is no longer current.")
            if campaign["status"] not in REAPPROVABLE_STATUSES:
                raise Conflict("Campaign is not awaiting approval.")
            forward = campaign["status"] in FORWARD_APPROVAL_STATUSES
            if forward:
                refuse_disabled_stored_pin(connection, campaign["spec_json"])
            try:
                # Provider validation applies to a forward approval only; a cleanup
                # re-approval must not depend on the provider registry.
                spec = parse_spec_json(campaign["spec_json"], providers=forward)
            except ValidationError:
                raise Conflict("Stored campaign spec failed validation.") from None
            if spec_digest(spec) != campaign["spec_digest"]:
                raise Conflict("Stored campaign spec digest changed.")
            smoke_grant_id = smoke_credentials.check_approval(
                connection, live, campaign, normalize(spec)
            )
            if forward:
                # Cleanup re-approvals must not depend on forward-only references (a retired
                # worker or snapshot must not strand a cancel).
                self._check_references(
                    connection, live, campaign["project_id"], spec, campaign_id=campaign["id"]
                )
            unlock_evaluations: list[dict[str, Any]] = []
            if body.unlock and not forward:
                # Never accept a stated condition and then drop it (ADR 0045).
                raise Conflict("An unlock applies to a campaign's first approval only.")
            if forward:
                # Admission (ADR 0045): the program cap and the unlock requirements are
                # checked in this transaction; a refusal writes nothing. A forward
                # re-approval of a lapsed campaign re-checks both: the campaign is already
                # counted as committed, so it must still fit with no new amount, and the
                # first approval's requirements (restated exactly) must still hold.
                first_admission = campaign["status"] == "submitted"
                requirements = (
                    list(body.unlock or [])
                    if first_admission
                    else readmission_requirements(connection, campaign, body.unlock)
                )
                refusal = program_budget.check_admission(
                    connection,
                    campaign["project_id"],
                    campaign["budget_cap_cents"] if first_admission else 0,
                )
                if refusal is None:
                    # ADR 0276: a campaign that asks for a preflight needs a passed one for its
                    # exact stored spec; a preflight never mounts a claimed holdout partition.
                    from .campaign_preflight import admission_refusal

                    refusal = admission_refusal(connection, campaign, spec)
                if refusal is None and requirements:
                    refusal, unlock_evaluations = evaluate_unlock(
                        connection, campaign["org_id"], campaign["project_id"], requirements
                    )
                if refusal is not None:
                    raise Conflict(f"Admission refused: {refusal}")
            now_dt = _parse_utc(utc_now())
            now = _utc_string(now_dt)
            superseded = connection.execute(
                "SELECT id FROM campaign_approvals WHERE campaign_id=? AND status='active'",
                (campaign_id,),
            ).fetchone()
            if superseded is not None:
                connection.execute(
                    "UPDATE campaign_approvals SET status='superseded', ended_at=? WHERE id=?",
                    (now, superseded["id"]),
                )
                # A pending intent committed nothing; the runner re-issues it.
                connection.execute(
                    """UPDATE campaign_step_intents SET status='abandoned', completed_at=?
                    WHERE approval_id=? AND status='pending'""",
                    (now, superseded["id"]),
                )
            expires_dt = now_dt + timedelta(seconds=spec.deadline_seconds)
            if forward:
                # Re-approval never extends the campaign's wall-clock bound: it ends
                # ``deadline_seconds`` after the first approval. Cleanup re-approvals are
                # reduce-only and keep a full window so a cancel is never stranded.
                first = connection.execute(
                    "SELECT MIN(approved_at) AS at FROM campaign_approvals WHERE campaign_id=?",
                    (campaign_id,),
                ).fetchone()["at"]
                if first is not None:
                    bound = _parse_utc(first) + timedelta(seconds=spec.deadline_seconds)
                    if bound <= now_dt:
                        raise Conflict("The campaign deadline has passed; submit a new campaign.")
                    expires_dt = min(expires_dt, bound)
            if not_before_reaches(spec, expires_dt) is not None:
                # The approval would lapse before the campaign may start, so it could never run.
                raise Conflict(
                    "not_before is not before this approval's expiry "
                    f"({_utc_string(expires_dt)}); the campaign could never start. Submit it "
                    "with an earlier not_before or a longer deadline_seconds."
                )
            provenance = decision_provenance(live)
            approval = {
                "id": "approval_" + uuid.uuid4().hex,
                "campaign_id": campaign_id,
                "spec_digest": campaign["spec_digest"],
                "approving_principal_id": live["id"],
                "decision_class": provenance["decision_class"],
                "automation_label": provenance.get("automation_label"),
                "approved_at": now,
                "expires_at": _utc_string(expires_dt),
                "status": "active",
                "ended_at": None,
                # The setting this approval was checked against; enforcement points use the
                # intersection of it, the current setting and the stage's send_classes.
                "trust_policy_digest": provider_trust.current_policy(connection).digest,
            }
            connection.execute(
                """INSERT INTO campaign_approvals (id, campaign_id, spec_digest,
                approving_principal_id, decision_class, automation_label, approved_at,
                expires_at, status, ended_at, trust_policy_digest) VALUES (:id,:campaign_id,
                :spec_digest,:approving_principal_id,:decision_class,:automation_label,
                :approved_at,:expires_at,:status,:ended_at,:trust_policy_digest)""",
                approval,
            )
            record_evaluations(
                connection,
                org_id=campaign["org_id"],
                project_id=campaign["project_id"],
                campaign_id=campaign_id,
                approval_id=approval["id"],
                standing_approval_id=None,
                evaluations=unlock_evaluations,
                now=now,
            )
            # Checked before any pre-approval row is written (it refuses combining the two).
            review_delegation = self._bind_review_delegation(
                connection, live, campaign, approval, body, forward, spec
            )
            declared = self._insert_preapprovals(
                connection, campaign, spec, approval, body.preapprovals, forward
            )
            revision = campaign["revision"] + 1
            # Re-approval never resumes forward work after cancel (or while blocked) in this
            # transaction. A campaign the runner breaker blocked (ADR 0210) is resumed by the
            # runner's next pass after this approval, once no attempt is unknown.
            resulting = "running" if forward else campaign["status"]
            connection.execute(
                "UPDATE campaigns SET status=?, revision=?, updated_at=? WHERE id=?",
                (resulting, revision, now, campaign_id),
            )
            self._event(
                connection,
                live,
                campaign["project_id"],
                None,
                "campaign.approved",
                revision,
                {
                    "campaign_id": campaign_id,
                    "approval_id": approval["id"],
                    "spec_digest": campaign["spec_digest"],
                    "expires_at": approval["expires_at"],
                    "superseded_approval_id": superseded["id"] if superseded else None,
                    "resulting_status": resulting,
                    "preapprovals": declared,
                    **({"smoke_grant_id": smoke_grant_id} if smoke_grant_id else {}),
                    **(
                        {"review_delegation_id": review_delegation["id"]}
                        if review_delegation
                        else {}
                    ),
                },
            )
            if review_delegation:
                # Recorded in the approval's own transaction: the binding exists exactly when
                # the approval does, and cannot be added or changed later (re-approve instead).
                self._event(
                    connection,
                    live,
                    campaign["project_id"],
                    None,
                    campaign_preapproval.REVIEW_DELEGATION_EVENT,
                    revision,
                    {
                        "campaign_id": campaign_id,
                        "approval_id": approval["id"],
                        "delegation_id": review_delegation["id"],
                        "terms_digest": review_delegation["terms_digest"],
                        "kinds": review_delegation["kinds"],
                    },
                )
            return 200, {
                **_summary(campaign),
                "status": resulting,
                "revision": revision,
                "updated_at": now,
                "approval": approval,
            }

        return self._mutate(
            principal, key, "POST", f"/campaigns/{campaign_id}/approve", digest, command
        )

    @staticmethod
    def _bind_review_delegation(connection, live, campaign, approval, body, forward, spec):
        """ADR 0150 amendment (2026-11-25): validate the approving owner's named review
        delegation, or None when the body names none. Fail closed with a stable reason: a
        forward approval only, never with explicit pre-approvals, a delegation of this org and
        project, active and unexpired, signed by this same person with a live credential, whose
        terms parse and carry a review rule. Nothing about the delegation's other powers (gate
        decisions, approvals, budgets) is used here."""
        delegation_id = body.review_delegation_id
        if delegation_id is not None and body.no_review_delegation:
            raise Conflict(
                "review_delegation_refused: name either review_delegation_id or "
                "no_review_delegation."
            )
        if delegation_id is None:
            if forward and not body.preapprovals and not body.no_review_delegation:
                CampaignStore._refuse_unnamed_review_delegation(
                    connection, live, campaign, spec, approval["approved_at"]
                )
            return None
        if not forward:
            raise Conflict("review_delegation_refused: a cleanup re-approval cannot bind one.")
        if body.preapprovals:
            raise Conflict(
                "review_delegation_refused: name either preapprovals or review_delegation_id."
            )
        from .delegation_rules import (
            _creator_reasons,
            _delegation_reasons,
            _scope_reasons,
            parse_terms,
        )

        delegation = connection.execute(
            "SELECT * FROM approval_delegations WHERE id=? AND org_id=? AND project_id=?",
            (delegation_id, campaign["org_id"], campaign["project_id"]),
        ).fetchone()
        if delegation is None:
            raise NotFound("Approval delegation was not found.")
        now_dt = _parse_utc(approval["approved_at"])
        reasons = _delegation_reasons(delegation, now_dt)
        reasons += _scope_reasons(delegation, campaign)
        reasons += _creator_reasons(connection, delegation, None)
        if delegation["created_by_principal_id"] != live["id"]:
            reasons.append("not_the_delegating_owner")
        terms = parse_terms(delegation)
        if terms is None:
            reasons.append("delegation_terms_invalid")
        elif terms.review_rule is None:
            reasons.append("no_review_rule")
        if reasons:
            raise Conflict("review_delegation_refused: " + ",".join(dict.fromkeys(reasons)))
        return {
            "id": delegation["id"],
            "terms_digest": delegation["terms_digest"],
            "kinds": sorted(terms.review_rule.kinds),  # type: ignore[union-attr]
        }

    @staticmethod
    def _refuse_unnamed_review_delegation(connection, live, campaign, spec, approved_at) -> None:
        """ADR 0302: a bare forward approval (no review delegation, no pre-approvals, no
        ``no_review_delegation``) is refused while the approver holds a review delegation that
        would bind here: their own, of this org and project, active and unexpired, with a live
        signer, terms that parse and a review rule every Salad candidate of the spec sits
        inside. A spec with no Salad stage needs no review and is never refused."""
        from .delegation_rules import (
            _creator_reasons,
            _delegation_reasons,
            _needs_human,
            _review_reasons,
            _scope_reasons,
            parse_terms,
        )

        if not _needs_human(spec):
            return
        now_dt = _parse_utc(approved_at)
        rows = connection.execute(
            """SELECT * FROM approval_delegations WHERE org_id=? AND project_id=?
            AND created_by_principal_id=? AND status='active' ORDER BY id""",
            (campaign["org_id"], campaign["project_id"], live["id"]),
        ).fetchall()
        covering = []
        for delegation in rows:
            if _delegation_reasons(delegation, now_dt) or _scope_reasons(delegation, campaign):
                continue
            terms = parse_terms(delegation)
            if terms is None or terms.review_rule is None or _review_reasons(terms, spec):
                continue
            if _creator_reasons(connection, delegation, None):
                continue
            covering.append(delegation["id"])
        if covering:
            raise Conflict(
                "review_delegation_not_named: you hold review delegation(s) "
                f"{', '.join(covering)} covering this campaign; name one with "
                "review_delegation_id (CLI --review-delegation-id) to bind it, or set "
                "no_review_delegation (CLI --no-review-delegation) for a deliberate manual review."
            )

    @staticmethod
    def _insert_preapprovals(connection, campaign, spec, approval, entries, forward) -> list[dict]:
        """Store the approve body's Salad review pre-approvals (ADR 0044), fail closed.

        Only a forward approval may carry them; each names a distinct Salad stage of the
        approved spec and covers all of its listed profiles (ADR 0151); nothing carries over
        from a superseded approval."""
        if not entries:
            return []
        if not forward:
            raise Conflict("A cleanup re-approval cannot carry review pre-approvals.")
        from .campaign_models import normalize, stage_on_candidate, stage_provider
        from .campaign_preapproval import bound_profiles

        normal = normalize(spec)
        cap = approval["expires_at"]
        declared, seen = [], set()
        for entry in entries:
            if entry.stage_key in seen:
                raise Conflict("Duplicate pre-approval stage.")
            seen.add(entry.stage_key)
            try:
                stage = normal.stage(entry.stage_key)
            except (StopIteration, ValueError, KeyError):
                raise Conflict("Pre-approval names an unknown stage.") from None
            # The stage's own provider, or one Salad alternate it names (ADR 0066). Only a
            # candidate of the approved spec is reachable, and only while it is registered.
            wanted = entry.provider or stage.provider
            if wanted != stage.provider and wanted not in {a.provider for a in stage.alternates}:
                raise Conflict("Pre-approval provider is not a candidate of that stage.")
            try:
                billable = stage_provider(wanted).descriptor.kind == "salad_route"
            except KeyError:
                raise Conflict("Pre-approval provider is not registered.") from None
            if not billable:
                raise Conflict("Pre-approvals apply to Salad stages only.")
            stage = stage_on_candidate(stage, wanted)
            # ADR 0151: an entry covers every profile the candidate lists, each named with its
            # own plan digest; an unlisted profile can never be bound, a missing one refuses.
            try:
                profiles = bound_profiles(stage, entry)
            except ValueError as error:
                raise Conflict(str(error)) from None
            if entry.max_total_cents < entry.max_attempt_cents:
                raise Conflict("max_total_cents must be at least max_attempt_cents.")
            if entry.max_total_cents > normal.budget_cap_cents:
                raise Conflict("max_total_cents exceeds the campaign's approved budget cap.")
            if entry.max_attempt_cents < stage.max_exposure_cents:
                raise Conflict("max_attempt_cents is below the stage's max_exposure_cents.")
            expires = cap
            if entry.expires_at is not None:
                try:
                    requested = _utc_string(_parse_utc(entry.expires_at))
                except ValueError:
                    raise Conflict("Pre-approval expires_at is not a UTC timestamp.") from None
                expires = min(expires, requested)  # never extended past the approval
            row = {
                "id": "preapproval_" + uuid.uuid4().hex,
                "campaign_id": campaign["id"],
                "approval_id": approval["id"],
                "stage_key": entry.stage_key,
                "source_digest": entry.source_assessment_digest,
                "plan_digest": entry.plan_digest,
                "source_use_digest": entry.source_use_digest,
                "max_attempt_cents": entry.max_attempt_cents,
                "max_total_cents": entry.max_total_cents,
                "expires_at": expires,
                "created_at": approval["approved_at"],
            }
            connection.execute(
                """INSERT INTO campaign_review_preapprovals (id, campaign_id, approval_id,
                stage_key, source_digest, plan_digest, source_use_digest, max_attempt_cents,
                max_total_cents, expires_at, created_at) VALUES (:id,:campaign_id,:approval_id,
                :stage_key,:source_digest,:plan_digest,:source_use_digest,:max_attempt_cents,
                :max_total_cents,:expires_at,:created_at)""",
                row,
            )
            declared.append(
                {k: v for k, v in row.items() if k != "created_at"}
                | {"provider_id": wanted}
                | ({} if profiles is None else {"profiles": profiles})
            )
        return declared

    def cancel_campaign(self, principal, campaign_id, key, digest, payload) -> tuple[int, dict]:
        try:
            body = CancelCampaign.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            from . import agent_campaign_ops as agent_ops

            campaign = self._readable_campaign(connection, live, campaign_id)
            # ADR 0281: a loop agent's own-campaign, reason and rate checks come first.
            guarded = agent_ops.guard(connection, live, campaign, "cancel", body.reason)
            if self._external_scope(connection, live):
                self._scope(connection, live, "campaign:cancel")
                if campaign["submitted_by_principal_id"] != live["id"]:
                    raise Forbidden("Only the submitting agent may cancel this campaign.")
            elif live["role"] != "human":
                raise Forbidden("A human must cancel a campaign.")
            if campaign["status"] in TERMINAL_CAMPAIGN:
                if guarded:
                    # A second cancel is a no-op answer for an agent, not an error it loops on.
                    return 200, {**_summary(campaign), "already_finished": True}
                raise Conflict("Campaign is already finished.")
            if campaign["status"] == "cancel_requested":
                return 200, _summary(campaign)
            if campaign["revision"] != body.expected_revision:
                raise Conflict("Campaign revision is no longer current.")
            now, revision = utc_now(), campaign["revision"] + 1
            # A campaign never approved has no effects to unwind, so it ends here.
            status = "cancelled" if campaign["status"] == "submitted" else "cancel_requested"
            reason = ("cancel: " + body.reason)[:300]
            connection.execute(
                "UPDATE campaigns SET status=?, stop_reason=?, revision=?, updated_at=? WHERE id=?",
                (status, reason, revision, now, campaign_id),
            )
            if status == "cancelled":
                connection.execute(
                    """UPDATE campaign_stages SET status='cancelled', revision=revision+1,
                    updated_at=? WHERE campaign_id=? AND status='pending'""",
                    (now, campaign_id),
                )
            revoked = self._revoke_unleased_grants(connection, live, campaign_id)
            self._event(
                connection,
                live,
                campaign["project_id"],
                None,
                "campaign.cancel_requested",
                revision,
                {
                    "campaign_id": campaign_id,
                    "reason": body.reason,
                    "resulting_status": status,
                    "requested_status": campaign["status"],
                    "revoked_grant_ids": revoked,
                },
            )
            return 200, {
                **_summary(campaign),
                "status": status,
                "stop_reason": reason,
                "revision": revision,
                "updated_at": now,
            }

        return self._mutate(
            principal, key, "POST", f"/campaigns/{campaign_id}/cancel", digest, command
        )

    def _revoke_unleased_grants(
        self, connection: sqlite3.Connection, live: dict[str, Any], campaign_id: str
    ) -> list[str]:
        """Fence this campaign's active, never-leased grants in the cancel transaction.

        Same transition and events as a human revoke; a leased grant is left for the
        runner's unwind, which needs observation before it can settle.
        """
        revoked: list[str] = []
        executor = ExecutionStore(self.database_path.parent)
        rows = connection.execute(
            """SELECT DISTINCT g.id, g.revision FROM campaign_stage_attempts a
            JOIN execution_grants g ON g.id = a.grant_id
            WHERE a.campaign_id = ? AND g.status = 'active'
            AND NOT EXISTS (SELECT 1 FROM execution_leases l WHERE l.grant_id = g.id)
            ORDER BY g.id""",
            (campaign_id,),
        ).fetchall()
        for row in rows:
            executor._cancel_grant_transaction(connection, live, row["id"], row["revision"])
            revoked.append(row["id"])
        return revoked

    # -- reads ----------------------------------------------------------------------

    def _read_actor(self, connection, principal) -> dict[str, Any]:
        actor = self._actor(connection, principal)
        self._require_action(connection, actor, "campaign:read")
        return actor

    def get_campaign(self, principal, campaign_id) -> dict:
        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            campaign = self._readable_campaign(connection, actor, campaign_id)
            approvals = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM campaign_approvals WHERE campaign_id=? ORDER BY approved_at, id",
                    (campaign_id,),
                )
            ]
            if self._external_scope(connection, actor):
                # An agent sees what was approved (digest, class, expiry, delegation) but not
                # who approved it: the same projection the gate decisions use. The receipt
                # (the owner's audit record, one digest) is unchanged.
                for approval in approvals:
                    approval.pop("approving_principal_id", None)
            stages = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM campaign_stages WHERE campaign_id=? ORDER BY topo_index",
                    (campaign_id,),
                )
            ]
            # ADR 0107: the latest heavy-stage placement warning or refusal per stage (read-only).
            for entry in heavy_guard_readout.status_view(
                connection, campaign["project_id"], campaign_id
            ):
                for stage in stages:
                    if stage["stage_key"] == entry["stage_key"]:
                        stage["heavy_guard"] = {k: v for k, v in entry.items() if k != "stage_key"}
            # The image pull-size preflight recorded for each stage's newest attempt (read-only).
            pulls = image_pull_latest(connection, campaign)
            for stage in stages:
                if stage["stage_key"] in pulls:
                    stage[image_pull_section] = pulls[stage["stage_key"]]
            attempts = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? "
                    "ORDER BY created_at, stage_key, attempt",
                    (campaign_id,),
                )
            ]
            counts = {
                row["status"]: row["n"]
                for row in connection.execute(
                    "SELECT status, count(*) AS n FROM campaign_step_intents "
                    "WHERE campaign_id=? GROUP BY status",
                    (campaign_id,),
                )
            }
            intents = [
                dict(row)
                for row in connection.execute(
                    """SELECT id, approval_id, stage_key, attempt, step, ordinal, status,
                    idempotency_key, response_status, error_class, created_at, completed_at
                    FROM campaign_step_intents WHERE campaign_id=? ORDER BY created_at, id
                    LIMIT ?""",
                    (campaign_id, MAX_LISTED_INTENTS),
                )
            ]
            rerun_of = lineage_of(connection, campaign_id, campaign["project_id"])
            reruns = reruns_of(connection, campaign_id, campaign["project_id"])
            tree = rerun_tree(connection, campaign) if (rerun_of or reruns) else None
            steering = connection.execute(
                "SELECT paused FROM campaign_steering WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            if not reads_every_campaign(actor):
                # Audit O-05: an agent sees re-run links only to campaigns it may read, and the
                # tree's totals only when every member is its own (they sum the others' spend).
                if rerun_of is not None and not may_read(
                    connection, actor, rerun_of.get("rerun_of")
                ):
                    rerun_of = None
                reruns = [r for r in reruns if may_read(connection, actor, r["campaign_id"])]
                if tree is not None and (
                    tree["truncated"]
                    or not all(
                        may_read(connection, actor, m["campaign_id"]) for m in tree["members"]
                    )
                ):
                    tree = {
                        "withheld": "the re-run tree includes campaigns another principal submitted"
                    }
            return {
                **_read_summary(campaign),
                # ADR 0061: a pause keeps the status; present only while no new stage may start.
                **({"paused": True} if steering is not None and steering["paused"] else {}),
                **({} if rerun_of is None else {"rerun": rerun_of}),
                **({} if not reruns else {"reruns": reruns}),
                # ADR 0074: the re-run tree's first cap, what it has committed, what is left.
                **({} if tree is None else {"rerun_tree": tree}),
                "spec": json.loads(campaign["spec_json"]),
                "infra_retry_policy": infra_retry_policy(parse_spec_json(campaign["spec_json"])),
                "approval": next((a for a in approvals if a["status"] == "active"), None),
                "approvals": approvals,
                "stages": stages,
                "attempts": attempts,
                "intents": {"counts": counts, "items": intents},
                # ADR 0060: where each stage with candidates was placed and why others were
                # skipped, its steering and, while it waits, the reasons.
                "placement": campaign_placement.status_view(connection, campaign),
                # ADR 0070: the operator's placement preference and the stages it covers.
                "placement_preference": campaign_placement.preference_view(campaign),
                # ADR 0068: one-time holdout claims this campaign opened, with scored values.
                # A private plan's reference is in them for the instance owner only.
                "holdout_claims": visible_claims(
                    connection, actor, campaign_claims(connection, campaign_id)
                ),
                # Audit G-11: what a person still has to decide; empty once nothing is awaited.
                "pending_human_approval": pending_human_approval(connection, campaign),
            }
        finally:
            connection.close()

    def list_campaigns(self, principal, project_id, offset=0, limit=50) -> dict:
        """The project's campaign summaries, newest first."""
        if not 0 <= offset <= 2**63 - 1 or not 1 <= limit <= 200:
            raise StoreError("Invalid page bounds.")
        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            self._project(connection, actor, project_id)
            # Audit O-05: an agent pages through its own campaigns only.
            clause, args = own_clause(actor, "c.id")
            rows = connection.execute(
                f"""SELECT c.* FROM campaigns c WHERE c.project_id=? AND c.org_id=?{clause}
                ORDER BY c.created_at DESC, c.id DESC LIMIT ? OFFSET ?""",
                (project_id, actor["org_id"], *args, limit, offset),
            ).fetchall()
            return {"campaigns": [_read_summary(row) for row in rows]}
        finally:
            connection.close()

    def get_campaign_receipt(self, principal, campaign_id) -> dict:
        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            self._readable_campaign(connection, actor, campaign_id)
            # A stored receipt is returned only when its digest verifies (409 otherwise).
            verified = load_verified_receipt(connection, campaign_id)
            if verified is None:
                raise NotFound("Campaign receipt was not found.")
            stored = {
                "campaign_id": campaign_id,
                # The plan a holdout claim names is shown to the instance owner only. The stored
                # row and receipt_digest are unchanged.
                "receipt": PlanRefView(connection, actor).receipt(verified.receipt),
                "receipt_digest": verified.digest,
                "created_at": verified.created_at,
            }
            if self._external_scope(connection, actor):
                # An agent gets the approver-hiding view (receipt_agent_view); the stored row
                # and what a person reads are unchanged. receipt_digest stays the stored one.
                return agent_receipt_response(stored)
            return stored
        finally:
            connection.close()

    def get_campaign_comparison(
        self,
        principal,
        campaign_id,
        *,
        baseline,
        interventions,
        metrics,
        evaluation_inputs,
        **roles,
    ) -> dict:
        """Baseline-versus-intervention arithmetic on the terminal receipt (read-only).

        What each arm declared (its split lock and held-out input) is read from the approved
        spec the receipt's digest names, never from the caller."""
        receipt = self.get_campaign_receipt(principal, campaign_id)
        connection = _connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT spec_json, spec_digest FROM campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
        finally:
            connection.close()
        stages = None
        if row is not None and row["spec_digest"] == (receipt.get("receipt") or {}).get(
            "spec_digest"
        ):
            stages = _verified_spec_stages(row["spec_json"], row["spec_digest"])
        if not isinstance(stages, list):
            raise ComparisonRefused(
                "spec_unavailable", "The approved spec the receipt names could not be read."
            )
        declared = {s["key"]: s for s in stages if isinstance(s, dict) and "key" in s}
        return compare_arms(
            receipt,
            baseline=baseline,
            interventions=interventions,
            metrics=metrics,
            evaluation_inputs=evaluation_inputs,
            declared=declared,
            **roles,
        )

    def get_campaign_report(self, principal, campaign_id, *, detail: bool = False) -> dict:
        """The plain-words report of one campaign, from its receipt data (campaign:read)."""
        from . import campaign_report

        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            self._readable_campaign(connection, actor, campaign_id)
            report = campaign_report.build_report(connection, campaign_id, detail=detail)
            return {**report, "text": campaign_report.render_text(report)}
        finally:
            connection.close()

    def get_campaign_preflight(self, principal, campaign_id) -> dict:
        """The preflight spec derived from a campaign's stored spec, and whether a succeeded
        preflight campaign binds to it (ADR 0276). Read-only (campaign:read)."""
        from .campaign_preflight import PreflightError, preflight_view

        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            campaign = self._readable_campaign(connection, actor, campaign_id)
            try:
                spec = parse_spec_json(campaign["spec_json"])
                return preflight_view(connection, campaign, spec, actor)
            except (PreflightError, ValidationError) as error:
                raise Conflict(f"No preflight can be derived: {error}") from None
        finally:
            connection.close()

    def get_campaign_window_report(
        self, principal, project_id, since, until, *, detail: bool = False, limit: int = 100
    ) -> dict:
        """The plain-words report of the project's campaigns created in [since, until)."""
        from . import campaign_report

        if not 1 <= limit <= 200:
            raise StoreError("Invalid report bounds.")
        for value in (since, until):
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                raise StoreError("since and until must be ISO-8601 timestamps.") from None
        connection = _connect(self.database_path)
        try:
            actor = self._read_actor(connection, principal)
            self._project(connection, actor, project_id)
            report = campaign_report.window_report(
                connection,
                project_id,
                since,
                until,
                detail=detail,
                limit=limit,
                reader=None if reads_every_campaign(actor) else actor,
            )
            return {**report, "text": campaign_report.render_text(report)}
        finally:
            connection.close()

    # -- runner side (never exposed over HTTP) --------------------------------------

    @contextlib.contextmanager
    def runner_connection(self) -> Iterator[sqlite3.Connection]:
        """One IMMEDIATE transaction for the runner; refuses while restore state is held."""
        connection = _connect(self.database_path)
        started = time.monotonic()
        # Split of a slow line (ADR 0267): wait_ms waiting for the write lock, body_ms the
        # caller's work, commit_ms the COMMIT (in rollback-journal mode it waits for readers to
        # leave and then writes; readers are locked out meanwhile), changes the rows changed.
        marks: dict[str, float] = {}
        changes_before = connection.total_changes
        try:
            connection.execute("BEGIN IMMEDIATE")
            marks["locked"] = time.monotonic()
            recovery = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
            if recovery is None or recovery["state"] != "active":
                raise Forbidden("Control state is held after restore; mutations are disabled.")
            yield connection
            marks["commit"] = time.monotonic()
            changes = connection.total_changes - changes_before
            connection.execute("COMMIT")
            marks["done"] = time.monotonic()
        except BaseException:
            changes = connection.total_changes - changes_before
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
            control_stall.note_monotonic(started)
            log_if_slow(
                "runner_connection",
                started,
                detail=lambda: _runner_hold_detail(started, marks, changes, "write"),
            )

    @contextlib.contextmanager
    def runner_read(self) -> Iterator[sqlite3.Connection]:
        """One read-only snapshot for a runner lookup, without the write lock (ADR 0310).

        A deferred ``BEGIN`` takes no RESERVED lock, so a concurrent writer (an executor's
        lease renewal, a command) is not refused while a slow lookup runs; ``query_only``
        makes an accidental write fail instead of upgrading the lock. With the WAL the
        snapshot never blocks a writer; in rollback-journal mode a writer's COMMIT waits for
        it within ``busy_timeout``. Refuses while restore state is held, as
        ``runner_connection()`` does. A value read here that decides a write is re-checked by
        that write's own transaction."""
        connection = _connect(self.database_path)
        started = time.monotonic()
        marks: dict[str, float] = {}
        try:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            marks["locked"] = time.monotonic()
            recovery = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
            if recovery is None or recovery["state"] != "active":
                raise Forbidden("Control state is held after restore; mutations are disabled.")
            yield connection
            marks["commit"] = time.monotonic()
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            marks["done"] = time.monotonic()
            connection.close()
            control_stall.note_monotonic(started)
            log_if_slow(
                "runner_read",
                started,
                detail=lambda: _runner_hold_detail(started, marks, 0, "shared"),
            )

    def runnable_campaigns(self, connection: sqlite3.Connection) -> list[dict]:
        marks = ",".join("?" for _ in RUNNABLE_STATUSES)
        return [
            dict(row)
            for row in connection.execute(
                f"SELECT * FROM campaigns WHERE status IN ({marks}) ORDER BY created_at, id",
                RUNNABLE_STATUSES,
            )
        ]

    def record_runner_event(
        self,
        connection: sqlite3.Connection,
        campaign: Mapping,
        event_type: str,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
    ) -> None:
        """Append an event attributed to the active approver (else the submitter)."""
        approval = connection.execute(
            """SELECT approving_principal_id FROM campaign_approvals WHERE campaign_id=?
            ORDER BY (status='active') DESC, approved_at DESC, id DESC LIMIT 1""",
            (campaign["id"],),
        ).fetchone()
        actor_id = (
            approval["approving_principal_id"]
            if approval is not None
            else campaign["submitted_by_principal_id"]
        )
        current = connection.execute(
            "SELECT revision FROM campaigns WHERE id=?", (campaign["id"],)
        ).fetchone()
        self._event(
            connection,
            {"id": actor_id, "org_id": campaign["org_id"]},
            campaign["project_id"],
            task_id,
            event_type,
            current["revision"] if current is not None else campaign["revision"],
            {"campaign_id": campaign["id"], **payload},
        )
