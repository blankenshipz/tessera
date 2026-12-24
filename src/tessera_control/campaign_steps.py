"""Delegated campaign steps (ADR 0038): intent first, then one ordinary store call.

Every step is an existing store command invoked with an in-process delegation marker.
``Store._mutate`` hands the marker to ``campaign_delegation.admit`` inside the command's
own transaction, which completes the intent in the same transaction as the effect. This
module builds each request with the same model, ``model_dump`` and digest expression the
HTTP routes use, writes the intent, makes the call, and reports the completed intent.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import campaign_bookkeeping_hold as bookkeeping
from . import campaign_held_reason as held_reasons
from . import runner_faults as faults
from .artifact_custody import ArtifactCustodyReleaseRequest, ArtifactCustodyStore
from .artifact_dispositions import ArtifactDispositionRequest, ArtifactDispositionStore
from .artifact_lineage import ArtifactLineageStore, LineageEdgeRequest, LineageNodeRequest
from .campaign_delegation import (
    FORWARD_LEGAL_STATUSES,
    REDUCE_ONLY_STEPS,
    STEP_TABLE,
    delegated_principal,
    intent_key,
    write_intent,
)
from .campaign_store import CampaignStore
from .capabilities import CapabilityStore
from .capability_models import ApproveCapabilities, RequestCapabilities
from .execution import ExecutionStore
from .execution_models import (
    IssueExecutionGrant,
    ReconcileExecutionGrant,
    ReconcileExpiredUnattemptedGrant,
    RevokeExecutionGrant,
)
from .experiment_budget_models import AuthorizeExperimentBudget
from .experiments import ExperimentStore
from .experiments_models import (
    AdmitExperimentAttempt,
    CreateExperiment,
    DeriveOutputMeasurement,
    LinkAttemptArtifacts,
    ResolveAdmittedAttempt,
)
from .gate_evidence import GateEvidenceStore
from .gate_evidence_ingest import IngestEvidenceRows
from .gate_evidence_models import BindAttemptSplit, CreateSplitLock, RecordMetric
from .interaction import InteractionStore
from .interaction_models import CreateDecision, ResolveDecision
from .models import ApproveTask, CreateTask, ReviseTaskPlan
from .provider_fetch_record import RecordProviderFetch
from .remote_execution import RemoteExecutionStore
from .remote_execution_models import RemoteCommand, RemoteProposal, TargetPolicy
from .research import ResearchStore
from .research_models import AssessSource, CreateSource, CreateStudy, RegisterVariant
from .salad_unclaimed import ReconcileUnclaimedSalad, SaladUnclaimedStore
from .snapshot_composition import ComposeSnapshot, SnapshotCompositionStore
from .snapshot_releases import ReleaseSnapshot, RevokeSnapshotRelease, SnapshotReleaseStore
from .store import (
    Conflict,
    Forbidden,
    Store,
    StoreError,
    _parse_utc,
    canonical_digest,
    utc_now,
)

# One generation of approval is 1000 ordinals wide so that a re-issued intent (after a
# re-approval abandoned the pending one) gets a fresh idempotency key and slot.
GENERATION_WIDTH = 1000

STEP_MODELS: dict[str, type] = {
    "create_task": CreateTask,
    "revise_plan": ReviseTaskPlan,
    "approve_task": ApproveTask,
    "compose_snapshot": ComposeSnapshot,
    "release_snapshot": ReleaseSnapshot,
    "revoke_release": RevokeSnapshotRelease,
    "create_experiment": CreateExperiment,
    "authorize_budget": AuthorizeExperimentBudget,
    "issue_grant": IssueExecutionGrant,
    "admit_attempt": AdmitExperimentAttempt,
    "revoke_grant": RevokeExecutionGrant,
    "reconcile_grant": ReconcileExecutionGrant,
    "reconcile_unattempted": ReconcileExpiredUnattemptedGrant,
    "record_disposition": ArtifactDispositionRequest,
    "custody_release": ArtifactCustodyReleaseRequest,
    "resolve_attempt": ResolveAdmittedAttempt,
    "link_artifacts": LinkAttemptArtifacts,
    "derive_measurement": DeriveOutputMeasurement,
    "bind_split": BindAttemptSplit,
    "record_gate_metric": RecordMetric,
    "ingest_evidence_rows": IngestEvidenceRows,
    "record_provider_fetch": RecordProviderFetch,
    "register_lineage_node": LineageNodeRequest,
    "record_lineage_edge": LineageEdgeRequest,
    "create_study": CreateStudy,
    "create_study_source": CreateSource,
    "register_study_variant": RegisterVariant,
    "create_split_lock": CreateSplitLock,
    "propose_decision": CreateDecision,
    "assess_source": AssessSource,
    "resolve_decision": ResolveDecision,
    "request_capability": RequestCapabilities,
    "approve_capability": ApproveCapabilities,
    "propose_route": RemoteProposal,
    "approve_route": RemoteCommand,
    "start_route": RemoteCommand,
    "cancel_route": RemoteCommand,
    "reconcile_unclaimed_salad": ReconcileUnclaimedSalad,
}


_LOG = logging.getLogger(__name__)

# A revision step's pending intent keeps two counts in its one marker: the transient replays and
# the rebuilds at a stale revision. The second follows the first as a suffix, so a transient
# failure between two Conflicts no longer resets the way to STALE_REBUILD_LIMIT. A marker with
# only one of the two reads and is written exactly as before.
_STALE_SUFFIX = "|" + bookkeeping.STALE_PREFIX


def _stale_rebuilds(marker: str | None) -> int:
    """The stale rebuilds counted in a marker of either form (``stale:N`` or a suffix)."""
    if marker and marker.startswith(faults.REPLAY_PREFIX):
        _, found, count = marker.rpartition(_STALE_SUFFIX)
        return int(count) if found and count.isdecimal() else 0
    return bookkeeping.stale_count(marker)


def _with_stale(marker: str | None, stale: int) -> str | None:
    """``marker`` with its stale count set to ``stale``; its transient part is unchanged."""
    if not marker or not marker.startswith(faults.REPLAY_PREFIX):
        return bookkeeping.stale_marker(stale) if stale else marker
    replay = marker.split(_STALE_SUFFIX, 1)[0]
    return f"{replay}{_STALE_SUFFIX}{stale}" if stale else replay


class StepFailed(Exception):
    """A delegated step was refused or failed permanently (intent marked ``failed``)."""

    def __init__(self, step: str, error_class: str, detail: str) -> None:
        super().__init__(f"{step}: {error_class}: {detail}")
        self.step = step
        self.error_class = error_class
        self.detail = detail


class StepTransient(Exception):
    """The call may or may not have committed; the intent stays pending and is replayed.

    ``deterministic`` marks a replay that the same error will refuse again (a reduce-only
    step's store call raised something other than contention or I/O): it is still replayed,
    but the runner counts ``error_class`` toward its breaker (ADR 0210). ``kind`` is the
    ``runner_faults`` class of the underlying error (``io`` feeds the runner's host I/O
    streak); a plain deferral is ``contention``."""

    def __init__(
        self,
        message: str = "",
        *,
        deterministic: bool = False,
        error_class: str | None = None,
        kind: str | None = None,
    ) -> None:
        super().__init__(message)
        self.deterministic = deterministic
        self.error_class = error_class
        self.kind = kind or (faults.DETERMINISTIC if deterministic else faults.CONTENTION)


class StepHeld(StepTransient):
    """A verified attempt's bookkeeping step was refused (ADR 0237): the intent stays pending
    with its held count, the attempt keeps its status, and nothing is failed, freed or settled.
    ``needs_operator`` once the automatic replays are spent and no owner replay is asked."""

    def __init__(
        self,
        step: str,
        error_class: str,
        tries: int,
        *,
        needs_operator: bool,
        reason: dict[str, str] | None = None,
    ) -> None:
        super().__init__(f"{step}: held after {error_class}", error_class=error_class)
        self.step = step
        self.held_class = error_class
        self.tries = tries
        self.needs_operator = needs_operator
        # ADR 0262: the refusal's closed code and bounded, redacted message
        # (``campaign_held_reason``); None when this raise did not see the refusal itself (a
        # backoff wait or an owner-replay wait of an earlier one).
        self.reason = reason


class DelegationLapsed(Exception):
    """The approver's authority is gone; the campaign pauses instead of failing the step."""


def is_transient_error(error: BaseException) -> bool:
    """A fault a replay of the same pending intent may get past (``runner_faults``): a busy
    or locked database, a timeout or dropped connection, a short list of errnos (``EAGAIN``,
    ``EINTR``, ``EBUSY``, ``ETIMEDOUT``), a brief I/O error, or a host fault such as a full
    disk. A missing file (``ENOENT``), any unlisted errno or none, and anything else a store
    call raises is deterministic for the same request."""
    return faults.classify(error) in faults.REPLAYABLE


@dataclass(frozen=True)
class StepResult:
    status: int
    response: dict[str, Any]
    intent_id: str
    executed: bool  # False when a completed intent was found (replay of a done slot)


@dataclass(frozen=True)
class Prepared:
    step: str
    path: str
    resources: dict[str, str]
    payload: dict[str, Any]
    digest: str
    call: Callable[[dict[str, Any], str], tuple[int, dict[str, Any]]]


class Stores:
    """Lazily constructed store instances; each is a thin wrapper over one database."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self._cache: dict[str, Any] = {}

    def _get(self, name: str, factory: Callable[[Path], Any]) -> Any:
        if name not in self._cache:
            self._cache[name] = factory(self.state_dir)
        return self._cache[name]

    @property
    def base(self) -> Store:
        return self._get("base", Store)

    @property
    def releases(self) -> SnapshotReleaseStore:
        return self._get("releases", SnapshotReleaseStore)

    @property
    def composition(self) -> SnapshotCompositionStore:
        return self._get("composition", SnapshotCompositionStore)

    @property
    def experiments(self) -> ExperimentStore:
        return self._get("experiments", ExperimentStore)

    @property
    def execution(self) -> ExecutionStore:
        return self._get("execution", ExecutionStore)

    @property
    def dispositions(self) -> ArtifactDispositionStore:
        return self._get("dispositions", ArtifactDispositionStore)

    @property
    def custody(self) -> ArtifactCustodyStore:
        return self._get("custody", ArtifactCustodyStore)

    @property
    def lineage(self) -> ArtifactLineageStore:
        return self._get("lineage", ArtifactLineageStore)

    @property
    def research(self) -> ResearchStore:
        return self._get("research", ResearchStore)

    @property
    def evidence(self) -> GateEvidenceStore:
        return self._get("evidence", GateEvidenceStore)

    @property
    def interactions(self) -> InteractionStore:
        return self._get("interactions", lambda _state_dir: InteractionStore(self.base))

    @property
    def capabilities(self) -> CapabilityStore:
        return self._get("capabilities", CapabilityStore)

    @property
    def unclaimed(self) -> SaladUnclaimedStore:
        return self._get("unclaimed", SaladUnclaimedStore)

    def routes(self, policy: TargetPolicy | None) -> RemoteExecutionStore:
        """Built per call: the allowlist is exactly the one operator-derived policy."""
        if policy is None:
            raise StepFailed(
                "route", "step_refused_operator_config", "no operator route policy is bound"
            )
        return RemoteExecutionStore(self.state_dir, policies=(policy,))


def prepare(
    stores: Stores,
    step: str,
    ids: Mapping[str, str],
    body: Mapping[str, Any],
    route_policy: TargetPolicy | None = None,
) -> Prepared:
    """Validate ``body`` with the route's model and bind the exact call, path and digest."""
    model = STEP_MODELS[step]
    try:
        parsed = model.model_validate(dict(body))
    except ValidationError as error:
        raise StepFailed(
            step, "step_refused_request_invalid", f"invalid request body: {error.error_count()}"
        ) from None
    payload = parsed.model_dump(mode="json", exclude_none=step == "approve_task")
    path = STEP_TABLE[step][1].format(**ids)
    resources = dict(ids)
    digest = canonical_digest(payload)

    def call(principal: dict[str, Any], key: str) -> tuple[int, dict[str, Any]]:
        if step == "create_task":
            return stores.base.create_task(principal, ids["project_id"], key, digest, payload)
        if step == "revise_plan":
            return stores.base.revise_task_plan(principal, ids["task_id"], key, digest, payload)
        if step == "approve_task":
            return stores.base.approve_task(
                principal,
                ids["task_id"],
                key,
                digest,
                payload["expected_revision"],
                payload.get("expected_plan_digest"),
            )
        if step == "compose_snapshot":
            return stores.composition.compose(principal, ids["project_id"], key, digest, payload)
        if step == "release_snapshot":
            return stores.releases.release_snapshot(
                principal, ids["snapshot_id"], key, digest, payload
            )
        if step == "revoke_release":
            return stores.releases.revoke_snapshot_release(
                principal, ids["release_id"], key, digest, payload["expected_revision"]
            )
        if step == "create_experiment":
            return stores.experiments.create_experiment(
                principal, ids["project_id"], key, digest, payload
            )
        if step == "authorize_budget":
            # budget_command derives the digest itself, from the same model dump.
            return stores.experiments.budget_command(principal, ids["experiment_id"], key, payload)
        if step == "issue_grant":
            return stores.execution.issue_execution_grant(
                principal, ids["project_id"], key, digest, payload
            )
        if step == "admit_attempt":
            return stores.experiments.admit_attempt(
                principal, ids["variant_id"], key, digest, payload
            )
        if step == "revoke_grant":
            return stores.execution.revoke_execution_grant(
                principal, ids["grant_id"], key, digest, payload["expected_revision"]
            )
        if step == "reconcile_grant":
            return stores.execution.reconcile_execution_grant(
                principal, ids["grant_id"], key, digest, payload
            )
        if step == "reconcile_unattempted":
            return stores.execution.reconcile_expired_unattempted_grant(
                principal, ids["grant_id"], key, digest, payload
            )
        if step == "record_disposition":
            return stores.dispositions.record_disposition(
                principal, ids["manifest_id"], key, digest, payload
            )
        if step == "custody_release":
            return stores.custody.record_release(
                principal, ids["manifest_id"], key, digest, payload
            )
        if step == "resolve_attempt":
            return stores.experiments.resolve_admitted_attempt(
                principal, ids["attempt_id"], key, digest, payload
            )
        if step == "link_artifacts":
            return stores.experiments.link_attempt_artifacts(
                principal, ids["attempt_id"], key, digest, payload
            )
        if step == "derive_measurement":
            return stores.experiments.derive_output_measurement(
                principal, ids["attempt_id"], key, digest, payload
            )
        if step == "bind_split":
            return stores.evidence.bind_attempt_split(
                principal, ids["attempt_id"], key, digest, payload
            )
        if step == "record_gate_metric":
            return stores.evidence.record_metric(principal, ids["attempt_id"], key, digest, payload)
        if step == "ingest_evidence_rows":
            return stores.experiments.ingest_evidence_rows(
                principal, ids["attempt_id"], key, digest, payload
            )
        if step == "record_provider_fetch":
            return stores.experiments.record_provider_fetch(
                principal, ids["attempt_id"], key, digest, payload
            )
        if step == "register_lineage_node":
            # Lineage derives its digest from the same dump (no digest parameter).
            return stores.lineage.register_node(principal, ids["project_id"], key, payload)
        if step == "record_lineage_edge":
            return stores.lineage.record_edge(principal, ids["project_id"], key, payload)
        if step == "create_study":
            return stores.research.create_study(principal, ids["project_id"], key, digest, payload)
        if step == "create_study_source":
            return stores.research.create_source(principal, ids["study_id"], key, digest, payload)
        if step == "register_study_variant":
            return stores.research.register_variant(
                principal, ids["study_id"], key, digest, payload
            )
        if step == "create_split_lock":
            return stores.evidence.create_split_lock(
                principal, ids["project_id"], key, digest, payload
            )
        if step == "propose_decision":
            return stores.interactions.request_decision(
                principal,
                key,
                payload["project_id"],
                payload["kind"],
                payload["scope"],
                payload["expires_at"],
                priority=payload["priority"],
                task_id=payload["task_id"],
                expected_task_revision=payload["expected_task_revision"],
                reviewer_principal_id=payload["reviewer_principal_id"],
            )
        if step == "assess_source":
            return stores.research.assess_source(principal, ids["source_id"], key, digest, payload)
        if step == "resolve_decision":
            return stores.interactions.resolve_decision(
                principal,
                key,
                payload["decision_id"],
                payload["expected_revision"],
                payload["decision"],
                payload["rationale"],
            )
        if step == "request_capability":
            return stores.capabilities.request(principal, ids["task_id"], key, payload)
        if step == "approve_capability":
            return stores.capabilities.approve(principal, ids["capability_id"], key, payload)
        if step == "propose_route":
            return stores.routes(route_policy).propose(principal, ids["task_id"], key, payload)
        if step in {"approve_route", "start_route", "cancel_route"}:
            return stores.routes(route_policy).command(principal, ids["route_id"], key, payload)
        if step == "reconcile_unclaimed_salad":
            return stores.unclaimed.reconcile(principal, ids["grant_id"], key, digest, payload)
        raise StepFailed(step, "step_refused_request_invalid", "unknown step")

    if step == "record_disposition":
        resources["disposition"] = payload["disposition"]
    if step == "release_snapshot":
        resources["classification"] = payload["classification"]
    if step == "propose_decision":
        resources.update(
            project_id=payload["project_id"],
            study_id=payload["scope"]["study_id"],
            decision_action=payload["scope"]["action"],
        )
    if step in {"approve_route", "start_route", "cancel_route"}:
        resources["command"] = payload["command"]
    return Prepared(step, path, resources, payload, digest, call)


class StepExecutor:
    def __init__(
        self,
        store: CampaignStore,
        state_dir: Path,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.state_dir = Path(state_dir)
        self.stores = Stores(state_dir)
        self.monotonic = monotonic
        # Intent -> monotonic time before which its transient replay is not retried. In
        # memory: the count it derives from is persisted on the intent.
        self._replay_not_before: dict[str, float] = {}

    @staticmethod
    def _slot(
        connection: sqlite3.Connection,
        campaign_id: str,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        ordinal: int,
    ) -> list[sqlite3.Row]:
        return connection.execute(
            """SELECT * FROM campaign_step_intents WHERE campaign_id=? AND stage_key IS ?
            AND attempt IS ? AND step=? AND (ordinal % ?) = ? ORDER BY created_at, id""",
            (campaign_id, stage_key, attempt, step, GENERATION_WIDTH, ordinal),
        ).fetchall()

    def completed(
        self,
        connection: sqlite3.Connection,
        campaign_id: str,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        ordinal: int,
    ) -> StepResult | None:
        for row in self._slot(connection, campaign_id, stage_key, attempt, step, ordinal):
            if row["status"] == "done":
                return StepResult(
                    row["response_status"], json.loads(row["response_json"]), row["id"], False
                )
        return None

    def failed(
        self,
        connection: sqlite3.Connection,
        campaign_id: str,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        ordinal: int,
    ) -> sqlite3.Row | None:
        for row in self._slot(connection, campaign_id, stage_key, attempt, step, ordinal):
            if row["status"] == "failed":
                return row
        return None

    def run(
        self,
        *,
        campaign: Mapping[str, Any],
        approval: Mapping[str, Any],
        generation: int,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        ordinal: int,
        build: Callable[[], tuple[dict[str, str], dict[str, Any]]],
        approver_is_live: Callable[[sqlite3.Connection, Mapping], bool],
        route_policy: TargetPolicy | None = None,
        before_call: Callable[[], None] | None = None,
        provider_id: str | None = None,
        hold: Callable[[], bool] | None = None,
        _rebuilt: bool = False,
    ) -> StepResult:
        """Run one slot. A completed slot is returned without calling the store.

        ``hold`` (a post-verification step of a verified attempt, ADR 0237) says whether a
        refusal holds the step instead of failing it; it is evaluated only on a refusal or on a
        held intent whose rebuilt request differs."""
        with self.store.runner_connection() as connection:
            done = self.completed(connection, campaign["id"], stage_key, attempt, step, ordinal)
            if done is not None:
                return done
            failed = self.failed(connection, campaign["id"], stage_key, attempt, step, ordinal)
            if failed is not None:
                raise StepFailed(
                    step, failed["error_class"] or "step_refused_unclassified", "recorded"
                )
            if not approver_is_live(connection, approval):
                raise DelegationLapsed
        ids, body = build()
        prepared = prepare(self.stores, step, ids, body, route_policy)
        base = ordinal + GENERATION_WIDTH * generation
        resources = (
            prepared.resources
            if provider_id is None
            else {**prepared.resources, "provider_id": provider_id}
        )
        held_key = f"held|{campaign['id']}|{stage_key}|{attempt}|{step}|{ordinal}"

        def record(connection: sqlite3.Connection, at: int) -> dict[str, Any]:
            return write_intent(
                connection,
                campaign=campaign,
                approval=approval,
                stage_key=stage_key,
                attempt=attempt,
                step=step,
                ordinal=at,
                method=STEP_TABLE[step][0],
                path=prepared.path,
                request_digest=prepared.digest,
                idempotency_key=intent_key(campaign["id"], stage_key, attempt, step, at),
                resources=resources,
            )

        mismatch = False
        with self.store.runner_connection() as connection:
            # A held step rebuilt into a fresh slot (ADR 0237) continues at that slot.
            current, carried = self._current_ordinal(
                connection, campaign, approval, stage_key, attempt, step, base
            )
            try:
                intent = record(connection, current)
                if carried and not intent.get("error_class"):
                    intent["error_class"] = carried
                    self._set_marker(connection, intent["id"], carried)
            except Conflict:
                intent, mismatch = None, True
        if mismatch:
            # ``hold`` reads in its own transactions, so it is asked outside this slot's one.
            # A reduce-only revision step is always rebuilt: its target's revision moves on its
            # own, and a stale request would otherwise strand a stop for good. Each rebuild is
            # counted beside those after a Conflict, but only a Conflict is held to
            # STALE_REBUILD_LIMIT (below): here nothing refused the step, so nothing may fail it.
            revision = step in bookkeeping.REVISION_REBUILD_STEPS
            rebuild = revision or (
                step in bookkeeping.POST_VERIFICATION_STEPS and hold is not None and hold()
            )
            with self.store.runner_connection() as connection:
                current, _carried = self._current_ordinal(
                    connection, campaign, approval, stage_key, attempt, step, base
                )
                pending = self._pending_at(
                    connection, campaign, approval, stage_key, attempt, step, current
                )
                carried = None if pending is None else pending["error_class"]
                if revision and pending is not None:
                    carried = _with_stale(carried, _stale_rebuilds(carried) + 1)
                if rebuild and pending is not None:
                    # The held request is stale (a revision moved): it committed nothing (an
                    # intent completes in its effect's transaction), so it is abandoned and the
                    # fresh request takes the next slot, keeping the held count.
                    self._abandon(connection, pending["id"])
                    intent = record(connection, current + bookkeeping.REBUILD_STRIDE)
                    if carried:
                        intent["error_class"] = carried
                        self._set_marker(connection, intent["id"], carried)
                elif rebuild:
                    # A verified (or revision) step whose slot has no pending intent left: a runner
                    # that lost its lease completed (or abandoned) it after this run's
                    # ``completed()`` check. Failing here would fail a verified run, so the step
                    # defers and the next pass finds the completed intent through ``completed()``.
                    raise StepTransient(f"{step}: pending intent settled concurrently")
                else:
                    # The recorded intent for this slot no longer matches the rebuilt request.
                    self._mark_failed(
                        connection,
                        campaign,
                        approval,
                        stage_key,
                        attempt,
                        step,
                        current,
                        "step_refused_intent_mismatch",
                    )
                    intent = None
        if intent is None:
            raise StepFailed(
                step, "step_refused_intent_mismatch", "intent no longer matches request"
            )
        replays = faults.replay_count(intent.get("error_class"))
        tries = bookkeeping.held_count(intent.get("error_class"))
        if tries:
            held_class = bookkeeping.held_class(intent.get("error_class")) or "refused"
            with self.store.runner_connection() as connection:
                asked = bookkeeping.replay_requested(
                    connection, campaign, stage_key, attempt, step, ordinal, tries
                )
            if tries >= bookkeeping.HELD_REPLAY_LIMIT and not asked:
                # Past its automatic replays the held step waits for the owner (ADR 0237).
                raise StepHeld(step, held_class, tries, needs_operator=True)
            if not asked and self.monotonic() < self._replay_not_before.get(held_key, 0.0):
                raise StepHeld(step, held_class, tries, needs_operator=False)
        if self.monotonic() < self._replay_not_before.get(intent["id"], 0.0):
            # A replay that keeps failing transiently backs off (ADR 0210 addendum).
            raise StepTransient(f"{step}: replay backing off", kind=faults.TRANSIENT)
        principal = delegated_principal(approval, campaign, intent["id"])
        if before_call is not None:
            before_call()  # the runner lease is re-checked right before the write
        try:
            prepared.call(principal, intent["idempotency_key"])
        except (Conflict, Forbidden, StoreError) as error:
            # ADR 0237: asked before the transaction (``hold`` reads in its own).
            held = (
                step in bookkeeping.POST_VERIFICATION_STEPS
                and hold is not None
                and hold()
                and bookkeeping.is_holdable_refusal(step, error)
            )
            stale = _stale_rebuilds(intent.get("error_class")) + 1
            rebuildable = (
                step in bookkeeping.REVISION_REBUILD_STEPS
                and isinstance(error, Conflict)
                and stale <= bookkeeping.STALE_REBUILD_LIMIT
            )
            with self.store.runner_connection() as connection:
                if isinstance(error, Forbidden):
                    if not approver_is_live(connection, approval):
                        raise DelegationLapsed from None
                    if not self._authority_current(connection, campaign, approval):
                        # Cancel, expiry or supersession raced this step; it committed
                        # nothing, so it stays pending and is re-issued or abandoned.
                        raise StepTransient(f"{step}: authority changed") from None
                    if step not in REDUCE_ONLY_STEPS and not self._forward_legal(
                        connection, campaign
                    ):
                        # The campaign left a forward-legal state (blocked, cancel requested)
                        # while this forward step was prepared. The delegation deny is about
                        # the campaign, not the stage: the step committed nothing, so the
                        # intent stays pending and the attempt keeps its reservation and hold
                        # until a later pass may continue (ADR 0038 addendum, v0.104.0).
                        raise StepTransient(f"{step}: campaign not running") from None
                if rebuildable:
                    # The refused call committed nothing (an intent completes in its effect's
                    # transaction): the next pass asks again at the revision it then reads.
                    self._set_marker(connection, intent["id"], bookkeeping.stale_marker(stale))
                    self._abandon(connection, intent["id"])
                elif held and isinstance(error, Conflict) and not tries and not _rebuilt:
                    # ADR 0237: a Conflict (most often a revision another writer moved) is
                    # rebuilt from fresh state and replayed once, at once, before it is held.
                    self._abandon(connection, intent["id"])
                elif held:
                    tries += 1
                    self._set_marker(
                        connection,
                        intent["id"],
                        bookkeeping.held_marker(tries, type(error).__name__),
                    )
                else:
                    self._fail_intent(
                        connection, campaign, intent["id"], type(error).__name__, step
                    )
            if rebuildable:
                raise StepTransient(
                    f"{step}: refused at a stale revision", error_class=type(error).__name__
                ) from None
            if held:
                # ADR 0262: every held refusal names its closed code and redacted message.
                reason = held_reasons.held_reason(error)
                _LOG.warning(
                    "bookkeeping step held: step=%s class=%s tries=%d code=%s message=%s",
                    step,
                    type(error).__name__,
                    tries,
                    reason["refusal_code"],
                    reason["refusal_message"],
                )
            if held and isinstance(error, Conflict) and not tries and not _rebuilt:
                return self.run(
                    campaign=campaign,
                    approval=approval,
                    generation=generation,
                    stage_key=stage_key,
                    attempt=attempt,
                    step=step,
                    ordinal=ordinal,
                    build=build,
                    approver_is_live=approver_is_live,
                    route_policy=route_policy,
                    before_call=before_call,
                    provider_id=provider_id,
                    hold=hold,
                    _rebuilt=True,
                )
            if held:
                delay = bookkeeping.held_backoff_seconds(tries)
                self._replay_not_before[held_key] = self.monotonic() + delay
                raise StepHeld(
                    step,
                    type(error).__name__,
                    tries,
                    needs_operator=tries >= bookkeeping.HELD_REPLAY_LIMIT,
                    reason=reason,
                ) from None
            raise StepFailed(step, type(error).__name__, str(error)[:300]) from None
        except Exception as error:
            kind = faults.classify(error, self.state_dir)
            bounded = False
            if kind == faults.ENVIRONMENT:
                # The host cannot do work: the intent stays pending, the runner pauses and no
                # campaign is counted (ADR 0210 addendum).
                raise faults.HostFault(faults.fault_kind(error), type(error).__name__) from None
            if kind in (faults.TRANSIENT, faults.IO):
                replays += 1
                self._record_replay(
                    intent["id"],
                    replays,
                    type(error).__name__,
                    _stale_rebuilds(intent.get("error_class")),
                )
                if replays > faults.TRANSIENT_REPLAY_LIMIT:
                    if kind == faults.IO:
                        # A brief I/O error that never clears is the host's, not the step's.
                        raise faults.HostFault(
                            faults.fault_kind(error), type(error).__name__
                        ) from None
                    # Past its persisted bound a transient error is deterministic.
                    kind, bounded = faults.DETERMINISTIC, True
            transient = kind in faults.REPLAYABLE
            if step in REDUCE_ONLY_STEPS or transient:
                # Contention or I/O may or may not have committed: the intent stays pending
                # and is replayed. A reduce-only step (cancel, revoke, reconcile, release)
                # always stays replayable: it creates no authority, and a sticky failure would
                # strand a hold that only a later, fixed replay can give back. Its
                # deterministic error is marked so the runner's breaker counts it and blocks a
                # running or stopping campaign that keeps raising it (ADR 0210); a cancelling
                # campaign is not blocked and keeps replaying.
                raise StepTransient(
                    f"{step}: {type(error).__name__}",
                    deterministic=not transient,
                    error_class=type(error).__name__,
                    kind=kind,
                ) from None
            with self.store.runner_connection() as connection:
                row = connection.execute(
                    "SELECT * FROM campaign_step_intents WHERE id=?", (intent["id"],)
                ).fetchone()
                if row is not None and row["status"] == "done":
                    # The effect committed (the intent completes in its transaction) and the
                    # error came after: report the recorded result, never a failure.
                    return StepResult(
                        row["response_status"], json.loads(row["response_json"]), row["id"], True
                    )
                # A deterministic error of a forward step: recorded and fail-closed, so it is
                # not replayed forever as if it were contention.
                self._fail_intent(connection, campaign, intent["id"], type(error).__name__, step)
            self._replay_not_before.pop(intent["id"], None)
            raise StepFailed(
                step,
                type(error).__name__,
                "transient replay bound reached" if bounded else "store call raised",
            ) from None
        self._replay_not_before.pop(intent["id"], None)
        self._replay_not_before.pop(held_key, None)
        with self.store.runner_connection() as connection:
            row = connection.execute(
                "SELECT * FROM campaign_step_intents WHERE id=?", (intent["id"],)
            ).fetchone()
        if row is None or row["status"] != "done":
            raise StepTransient(f"{step}: intent not completed")
        return StepResult(row["response_status"], json.loads(row["response_json"]), row["id"], True)

    @staticmethod
    def _current_ordinal(
        connection: sqlite3.Connection,
        campaign: Mapping,
        approval: Mapping,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        base: int,
    ) -> tuple[int, str | None]:
        """The ordinal this approval's slot continues at, and a held or stale marker to carry:
        past an intent a rebuild abandoned (ADR 0237) the next stride; otherwise ``base``."""
        row = connection.execute(
            """SELECT ordinal, status, error_class FROM campaign_step_intents
            WHERE campaign_id=? AND approval_id=? AND stage_key IS ? AND attempt IS ? AND step=?
            AND (ordinal % ?) = ? ORDER BY ordinal DESC LIMIT 1""",
            (
                campaign["id"],
                approval["id"],
                stage_key,
                attempt,
                step,
                bookkeeping.REBUILD_STRIDE,
                base,
            ),
        ).fetchone()
        if row is None or row["status"] != "abandoned":
            return (base if row is None else int(row["ordinal"])), None
        marker = row["error_class"]
        stale = _stale_rebuilds(marker)
        carried = marker if bookkeeping.held_count(marker) else _with_stale(None, stale)
        return int(row["ordinal"]) + bookkeeping.REBUILD_STRIDE, carried

    @staticmethod
    def _pending_at(
        connection: sqlite3.Connection,
        campaign: Mapping,
        approval: Mapping,
        stage_key: str | None,
        attempt: int | None,
        step: str,
        at: int,
    ) -> sqlite3.Row | None:
        return connection.execute(
            """SELECT id, error_class FROM campaign_step_intents WHERE campaign_id=?
            AND approval_id=? AND stage_key IS ? AND attempt IS ? AND step=? AND ordinal=?
            AND status='pending'""",
            (campaign["id"], approval["id"], stage_key, attempt, step, at),
        ).fetchone()

    @staticmethod
    def _abandon(connection: sqlite3.Connection, intent_id: str) -> None:
        """A pending intent whose call committed nothing gives its slot to a rebuilt request."""
        connection.execute(
            """UPDATE campaign_step_intents SET status='abandoned', completed_at=?
            WHERE id=? AND status='pending'""",
            (utc_now(), intent_id),
        )

    @staticmethod
    def _set_marker(connection: sqlite3.Connection, intent_id: str, marker: str) -> None:
        connection.execute(
            "UPDATE campaign_step_intents SET error_class=? WHERE id=? AND status='pending'",
            (marker, intent_id),
        )

    def _record_replay(self, intent_id: str, count: int, error_class: str, stale: int = 0) -> None:
        """Persist a pending intent's transient replay count (beside its ``stale`` rebuilds, when
        it has any) and set its backoff. Best effort:
        a write that fails (contention, or the same fault) leaves the last recorded count."""
        delay = faults.replay_backoff_seconds(count)
        if delay:
            self._replay_not_before[intent_id] = self.monotonic() + delay
        try:
            with self.store.runner_connection() as connection:
                connection.execute(
                    """UPDATE campaign_step_intents SET error_class=?
                    WHERE id=? AND status='pending'""",
                    (_with_stale(faults.replay_marker(count, error_class), stale), intent_id),
                )
        except sqlite3.Error:
            return

    @staticmethod
    def _authority_current(
        connection: sqlite3.Connection, campaign: Mapping, approval: Mapping
    ) -> bool:
        row = connection.execute(
            """SELECT c.status AS campaign_status, a.status AS approval_status, a.expires_at
            FROM campaigns c JOIN campaign_approvals a ON a.campaign_id=c.id
            WHERE c.id=? AND a.id=?""",
            (campaign["id"], approval["id"]),
        ).fetchone()
        if row is None or row["approval_status"] != "active":
            return False
        if row["campaign_status"] not in {"running", "stopping", "cancel_requested", "blocked"}:
            return False
        return _parse_utc(row["expires_at"]) > _parse_utc(utc_now())

    @staticmethod
    def _forward_legal(connection: sqlite3.Connection, campaign: Mapping) -> bool:
        """The campaign's status still admits forward steps (``running`` or ``stopping``;
        delegation decides the in-flight rule for ``stopping``)."""
        row = connection.execute(
            "SELECT status FROM campaigns WHERE id=?", (campaign["id"],)
        ).fetchone()
        return row is not None and row["status"] in FORWARD_LEGAL_STATUSES

    def _fail_intent(
        self,
        connection: sqlite3.Connection,
        campaign: Mapping,
        intent_id: str,
        error_class: str,
        step: str,
    ) -> None:
        updated = connection.execute(
            """UPDATE campaign_step_intents SET status='failed', error_class=?, completed_at=?
            WHERE id=? AND status='pending'""",
            (error_class, utc_now(), intent_id),
        )
        if updated.rowcount:
            self.store.record_runner_event(
                connection,
                campaign,
                "campaign.step_failed",
                {"intent_id": intent_id, "step": step, "error_class": error_class},
            )

    def _mark_failed(
        self, connection, campaign, approval, stage_key, attempt, step, ordinal, error_class
    ) -> None:
        row = connection.execute(
            """SELECT id FROM campaign_step_intents WHERE campaign_id=? AND approval_id=?
            AND stage_key IS ? AND attempt IS ? AND step=? AND ordinal=? AND status='pending'""",
            (campaign["id"], approval["id"], stage_key, attempt, step, ordinal),
        ).fetchone()
        if row is not None:
            self._fail_intent(connection, campaign, row["id"], error_class, step)
