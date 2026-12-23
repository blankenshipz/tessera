"""Transactional remote-route overlay; default store admits synthetic evidence only.

Events retain proposals, one-shot effect intents and receipts in the existing
control backup/held-recovery boundary. No provider client or credential lives here.
"""

import json
import uuid
import warnings
from contextlib import closing
from datetime import UTC, datetime

from .approval_trust import decision_provenance, require_decision_actor
from .capabilities import CapabilityStore
from .execution_targets import get_target
from .experiments import admitted_attempt_package_identity
from .programs import program_context
from .remote_execution_hooks import cleanup_hooks, hooks_for
from .remote_execution_models import (
    ExecutionSelection,
    ProviderReadback,
    RemoteCommand,
    RemoteExecutionPackage,
    RemoteProposal,
    TargetPolicy,
    route_window_limit,
)
from .route_propose_checks import (
    TASK_ROUTE_LIMIT,
    ProposeScan,
    propose_counts,
    scan_before_propose,
)
from .store import (
    Conflict,
    Forbidden,
    NotFound,
    _connect,
    _connected,
    _parse_utc,
    canonical_digest,
    idempotency_stub,
    utc_now,
)


class RouteRevisionChanged(Conflict):
    """Another writer advanced the route between evaluation and dispatch (a transient race)."""


def _admit_workload(db, project_id, selection, worker_principal_id=None, *, create_shape=True):
    """Workload_v1 admission bounds (disk, staged input, input-carried manifest), and
    the Salad create-shape limits unless ``create_shape`` is False (start).

    ``worker_principal_id`` is the operation's worker: with the target's provider id it is
    the instance the provider trust setting (ADR 0040 section 4) is checked for. Returns
    the admission evidence, or None without a staged input.
    """
    try:
        return hooks_for(selection["target"]).admit_workload(
            db, project_id, selection, worker_principal_id, create_shape=create_shape
        )
    except ValueError as error:
        raise Conflict(f"Workload route refused: {error}.") from None


# The budget scales with the approved window so a slow pull cannot exhaust it, but stays
# bounded: max_seconds is capped at 7200 by the model, so the effective maximum is 752.
# Storage cost: each effect plus its receipt is ~0.7 KB of route state, and every save
# appends the whole state as a new event row. Unchanged consecutive observes are folded into
# one effect and receipt (``_collapse_unchanged_poll``), so a quiet running route's state
# stays small and its history grows linearly; only polls whose answer changes still add
# entries, and history grows with the square of THOSE. Accepted until the execution-frame
# model (ADR 0041) replaces route-state history; create/start/stop/delete remain one
# attempt each and observes, folded or not, consume the remainder (``effects_spent``).
MIN_OBSERVE_INTERVAL_SECONDS = 10  # The live driver never observes faster than this.
EFFECT_BUDGET_FLOOR = 128
EFFECT_BUDGET_CEILING = 1024
EFFECT_BUDGET_SLACK = 32  # create/start/stop/delete plus stop-confirmation observes.


def digest_only(_status, response):
    """Idempotency record for a server-made one-use key: a digest, never the full state.

    ``begin``, the proxy claim and its recheck, the cleanup audit and the claim refusal mint
    their key with ``uuid4`` inside the store call and never return it, so no caller can
    send the same key again and the row can never be replayed. Storing the whole route
    state there only copied it (the route state is already kept as a
    ``remote_execution.state`` event); a digest stub keeps the row, its one-transaction
    write and its key uniqueness, and a replay of it would fail closed.
    """
    return idempotency_stub(response)


# Receipt fields that differ on every read of an unchanged resource: which effect it
# answers, when, and the provider's per-request id. Everything else must be equal for two
# consecutive observe receipts to be one unchanged run (``_collapse_unchanged_poll``).
_POLL_VOLATILE_FIELDS = frozenset(
    {"effect_id", "observed_at", "request_id", "polls", "first_observed_at"}
)


def _poll_key(receipt):
    return {k: v for k, v in receipt.items() if k not in _POLL_VOLATILE_FIELDS}


def effects_spent(state):
    """Effects counted against the budget, including observes folded into a later one."""
    return len(state["effects"]) + state.get("effects_collapsed", 0)


def _collapse_unchanged_poll(state, receipt):
    """Fold the previous observe into this one when the provider reported nothing new.

    Only when this receipt answers an ``observe``, the effect before it is an ``observe``
    whose receipt is the newest one, neither carries evidence, and the two receipts are
    equal except for ``_POLL_VOLATILE_FIELDS``. Then that previous observe effect and its
    receipt leave the current state (they stay in the earlier state events, which are never
    rewritten), the new receipt records how many polls it stands for (``polls``) and when
    the run began (``first_observed_at``), and ``effects_collapsed`` keeps the effect budget
    exact. Create/start/stop/delete effects, any receipt that changed anything, and the
    newest effect are never removed, so the route's current state grows only when the
    provider's answer changes. Returns the receipt to append.
    """
    effects, receipts = state["effects"], state["receipts"]
    if (
        len(effects) < 2
        or effects[-1]["action"] != "observe"
        or effects[-2]["action"] != "observe"
        or not receipts
        or receipts[-1]["effect_id"] != effects[-2]["id"]
        or receipts[-1].get("evidence")
        or receipt.get("evidence")
        or _poll_key(receipts[-1]) != _poll_key(receipt)
    ):
        return receipt
    previous = receipts.pop()
    effects.pop(-2)
    state["effects_collapsed"] = state.get("effects_collapsed", 0) + 1
    return dict(
        receipt,
        polls=previous.get("polls", 1) + 1,
        first_observed_at=previous.get("first_observed_at", previous["observed_at"]),
    )


def effect_budget(max_seconds):
    """Route effect cap derived from the approved window, clamped to [128, 1024]."""
    needed = -(-int(max_seconds) // MIN_OBSERVE_INTERVAL_SECONDS) + EFFECT_BUDGET_SLACK
    return max(EFFECT_BUDGET_FLOOR, min(EFFECT_BUDGET_CEILING, needed))


class RemoteExecutionStore(CapabilityStore):
    def __init__(self, state_dir, *, policies=()):
        super().__init__(state_dir)
        # Snapshot operator configuration. There is no policy/credential write API.
        self.policies = tuple(
            TargetPolicy.model_validate_json(p.model_dump_json()) for p in policies
        )

    def _load(self, db, actor, ident):
        row = db.execute(
            "SELECT payload_json FROM events WHERE org_id=? "
            "AND event_type='remote_execution.state' "
            "AND json_extract(payload_json,'$.id')=? ORDER BY cursor DESC LIMIT 1",
            (actor["org_id"], ident),
        ).fetchone()
        if row is None:
            raise NotFound("Remote execution route not found.")
        state = json.loads(row[0])
        self._project(db, actor, state["project_id"])
        return state

    def _save(self, db, actor, state):
        state["revision"] += 1
        self._event(
            db,
            actor,
            state["project_id"],
            state["task_id"],
            "remote_execution.state",
            state["revision"],
            state,
        )
        return state

    def _operation(self, db, actor, proposal):
        op = db.execute(
            "SELECT * FROM external_operations WHERE operation_id=? AND org_id=?",
            (proposal["operation_id"], actor["org_id"]),
        ).fetchone()
        if op is None:
            raise NotFound("Admitted operation not found.")
        self._project(db, actor, op["project_id"])
        row = db.execute(
            "SELECT * FROM execution_runtime_packages WHERE operation_id=?", (op["operation_id"],)
        ).fetchone()
        if row is None:
            raise Conflict("A retained remote runtime package is required.")
        package = json.loads(row["package_json"])
        if (
            op["adapter_version"] != "kubernetes-job-v1"
            or canonical_digest(package) != proposal["package_digest"]
            or row["package_digest"] != proposal["package_digest"]
            or op["package_digest"] != proposal["package_digest"]
            or op["experiment_attempt_id"] != proposal["attempt_id"]
            or op["lease_id"] != proposal["lease_id"]
            or op["epoch"] != proposal["epoch"]
            or package["plan_digest"] != proposal["plan_digest"]
            or package["pinned_image"] != proposal["selection"]["manifests"]["image"]
            or package["snapshot_digest"] != proposal["selection"]["manifests"]["data"]
            or proposal["selection"]["resources"]["max_seconds"]
            > route_window_limit(
                proposal["selection"]["target"], package["plan"]["max_duration_seconds"]
            )
        ):
            raise Conflict("Remote tenant/plan/attempt/package/manifest binding mismatch.")
        return dict(op), package

    def _reviews(self, db, actor, proposal, project_id):
        context = program_context(db, actor, proposal["study_id"])
        if context["project_id"] != project_id:
            raise Conflict("Program review project mismatch.")
        if not any(
            a["id"] == proposal["attempt_id"]
            for execution in context["basis"]["executions"]
            for a in execution["admissions"]
        ):
            raise Conflict("Program study does not link this admitted experiment attempt.")
        reviews = {r["id"]: r for r in context["reviews"]}
        selected = []
        for field, action in (("program_review_id", "plan"), ("source_review_id", "source_use")):
            review = reviews.get(proposal[field])
            if (
                not review
                or not review["is_effective_review"]
                or not review["is_proposal_head"]
                or review["scope"]["action"] != action
            ):
                raise Conflict("Current human program and source-use reviews are required.")
            reviewer = self._live_principal(
                db, {"id": review["reviewer_principal_id"], "org_id": actor["org_id"]}
            )
            self._human(reviewer)
            self._project(db, reviewer, project_id)
            selected.append(review["scope"])
        plan, source = selected
        if (
            plan["outcome"] != source["outcome"]
            or plan["brief"]["missing_prerequisites"]
            or not set(plan["brief"]["data_source_ids"]) <= set(source["source_ids"])
        ):
            raise Conflict("Program/source-use review is incomplete.")
        target = proposal["selection"]["target"]
        if plan["brief"]["compute"]["target"] != target:
            raise Conflict("Program did not review this exact remote target.")
        protocol = plan.get("evaluation_protocol")
        if protocol:
            manifests = proposal["selection"]["manifests"]
            if protocol["identity"] != {
                f"{name}_digest": manifests[name] for name in ("code", "data", "environment")
            }:
                raise Conflict("Program evaluation manifests mismatch.")

    def _policy(self, proposal):
        hooks_for(proposal["selection"]["target"]).refuse(proposal)
        if not any(
            p.selection == ExecutionSelection.model_validate(proposal["selection"])
            for p in self.policies
        ):
            raise Forbidden("Exact execution target/resources/manifests are not allowlisted.")

    def _current(self, db, actor, state, *, soft_lease_lapse_ok=False):
        """Use-time authority. ``soft_lease_lapse_ok`` is for the trusted Salad heartbeat of a
        launched route only: its liveness is the guardian's own 30 s heartbeat bound, so a soft
        lease that lapsed because renewals stalled behind a control lock is not a revocation.
        The epoch, hard expiry, grant, admission state, reviews and policy are still enforced."""
        if (
            db.execute("SELECT state FROM control_recovery WHERE singleton=1").fetchone()[0]
            != "active"
        ):
            raise Forbidden("Held recovery has no remote execution authority.")
        proposal = state["proposal"]
        op, package = self._operation(db, actor, proposal)
        worker = self._live_principal(
            db, {"id": op["worker_principal_id"], "org_id": op["org_id"]}, audience="worker"
        )
        if actor["kind"] == "worker" and actor["id"] != worker["id"]:
            raise Forbidden("Wrong dispatcher worker.")
        grant = self._active_worker_grant(db, worker, op["grant_id"])
        lease = db.execute(
            "SELECT * FROM execution_leases WHERE id=?", (op["lease_id"],)
        ).fetchone()
        if (
            grant["epoch"] != proposal["epoch"]
            or lease["epoch"] != proposal["epoch"]
            or (not soft_lease_lapse_ok and _parse_utc(lease["expires_at"]) <= datetime.now(UTC))
            or _parse_utc(lease["hard_expires_at"]) <= datetime.now(UTC)
            or op["desired_state"] != "admitted"
        ):
            raise Conflict("Remote execution lease/epoch is fenced.")
        admitted_attempt_package_identity(db, worker, package, proposal["attempt_id"])
        self._reviews(db, actor, proposal, op["project_id"])
        self._policy(proposal)
        if state["approved_by"]:
            reviewer = self._live_principal(
                db, {"id": state["approved_by"], "org_id": op["org_id"]}
            )
            self._human(reviewer)
            self._project(db, reviewer, op["project_id"])
        return op

    def _queue_kubernetes(self, db, actor, state, op):
        """Atomically bind a reviewed route to the existing worker dispatch outbox.

        A route is the human decision; the old standalone dispatch endpoint must
        not be used to create a second decision for the same operation.
        """
        proposal = state["proposal"]
        package = json.loads(
            db.execute(
                "SELECT package_json FROM execution_runtime_packages WHERE operation_id=?",
                (op["operation_id"],),
            ).fetchone()[0]
        )
        attempt = db.execute(
            "SELECT * FROM research_experiment_admitted_attempts WHERE id=?",
            (proposal["attempt_id"],),
        ).fetchone()
        if (
            state["effects"]
            or package.get("provider_enabled") is not False
            or op["profile_version"] != "development-minikube-opencode-v1"
            or attempt is None
            or attempt["operation_id"] != op["operation_id"]
            or attempt["package_digest"] != proposal["package_digest"]
            or attempt["outcome"] is not None
            or db.execute(
                "SELECT 1 FROM kubernetes_dispatches WHERE operation_id=? OR admitted_attempt_id=?",
                (op["operation_id"], proposal["attempt_id"]),
            ).fetchone()
        ):
            raise Conflict("Route cannot queue this admitted Kubernetes package twice.")
        now = utc_now()
        dispatch = dict(
            id="kubernetes_dispatch_" + uuid.uuid4().hex,
            operation_id=op["operation_id"],
            admitted_attempt_id=proposal["attempt_id"],
            org_id=actor["org_id"],
            project_id=state["project_id"],
            grant_id=op["grant_id"],
            lease_id=op["lease_id"],
            worker_principal_id=op["worker_principal_id"],
            epoch=op["epoch"],
            package_digest=proposal["package_digest"],
            target_digest=proposal["selection"]["target_digest"],
            profile_version=op["profile_version"],
            state="queued",
            claimed_at=None,
            claimed_by_principal_id=None,
            created_at=now,
            updated_at=now,
            created_by_principal_id=actor["id"],
        )
        db.execute(
            """INSERT INTO kubernetes_dispatches
            (id,operation_id,admitted_attempt_id,org_id,project_id,grant_id,lease_id,
             worker_principal_id,epoch,package_digest,target_digest,profile_version,state,
             claimed_at,claimed_by_principal_id,created_at,updated_at,created_by_principal_id)
            VALUES (:id,:operation_id,:admitted_attempt_id,:org_id,:project_id,:grant_id,:lease_id,
            :worker_principal_id,:epoch,:package_digest,:target_digest,:profile_version,:state,
            :claimed_at,:claimed_by_principal_id,:created_at,:updated_at,:created_by_principal_id)""",
            dispatch,
        )
        state["dispatch_id"] = dispatch["id"]
        self._event(
            db,
            actor,
            state["project_id"],
            state["task_id"],
            "experiment.kubernetes_dispatch_approved",
            state["revision"],
            {
                "dispatch_id": dispatch["id"],
                "operation_id": op["operation_id"],
                "admitted_attempt_id": proposal["attempt_id"],
                "target_digest": dispatch["target_digest"],
                "profile_version": dispatch["profile_version"],
                "execution_dispatched": True,
            },
        )

    def _scan_before_propose(self, actor, task_id, body) -> ProposeScan | None:
        """The proposal's event-log checks, walked before the writer lock (ADR 0258).

        Only a head start: ``propose_counts`` uses it inside the transaction for the
        authenticated org, task and operation alone and re-reads every newer event, so a
        foreign, stale or missing scan costs time, never authority. Any failure: no scan."""
        org_id = actor.get("org_id") if isinstance(actor, dict) else None
        operation_id = body["operation_id"]
        if not all(isinstance(value, str) for value in (org_id, task_id, operation_id)):
            return None
        try:
            hooks = hooks_for(body["selection"]["target"])
            with closing(_connect(self.database_path)) as db:
                return scan_before_propose(
                    db,
                    org_id,
                    task_id,
                    operation_id,
                    group_reserved=lambda c, low, high: hooks.group_reserved(
                        c, body["selection"], low, high
                    ),
                )
        except Exception:  # noqa: BLE001 - no scan only means the whole log is read in the lock
            return None

    def propose(self, actor, task_id, key, payload):
        body = self._body(RemoteProposal, payload)
        scan = self._scan_before_propose(actor, task_id, body)

        def command(db, live):
            task = self._task(db, live, task_id)
            op, _ = self._operation(db, live, body)
            if op["task_id"] != task_id or task["current_plan_digest"] != body["plan_digest"]:
                raise Conflict("Task plan mismatch.")
            # Both event-log checks: newer events only when the pre-lock scan matches (ADR 0258).
            count, routed = propose_counts(db, live["org_id"], task_id, body["operation_id"], scan)
            if count >= TASK_ROUTE_LIMIT:
                raise Conflict("Task remote proposal limit reached.")
            hooks_for(body["selection"]["target"]).on_propose(
                db,
                op,
                body["selection"],
                _admit_workload,
                reserved_through=None
                if scan is None
                else scan.reserved_through(live["org_id"], task_id, body["operation_id"]),
            )
            if (
                db.execute(
                    "SELECT 1 FROM kubernetes_dispatches WHERE operation_id=?",
                    (body["operation_id"],),
                ).fetchone()
                or routed
            ):
                raise Conflict("Operation already has a route; never retarget or retry it.")
            routing_package = RemoteExecutionPackage(
                org_id=live["org_id"],
                project_id=op["project_id"],
                task_id=task_id,
                proposal=body,
            ).model_dump(mode="json")
            state = dict(
                id="route_" + uuid.uuid4().hex,
                org_id=live["org_id"],
                project_id=op["project_id"],
                task_id=task_id,
                proposal=body,
                proposal_digest=canonical_digest(routing_package),
                routing_package=routing_package,
                revision=0,
                approved_by=None,
                proposed_by=live["id"],
                state="proposed",
                desired="hold",
                effects=[],
                receipts=[],
                dispatch_id=None,
                provider_id=None,
                allocation_id=None,
                reallocated=False,
                provider_status="not_queried",
                termination_confirmed=False,
                cancellation="not_requested",
                provider_enabled=False,
                live_activation="blocked",
                evidence="synthetic",
                cost_cents=None,
            )
            return 201, self._save(db, live, state)

        return self._mutate(
            actor,
            key,
            "POST",
            f"/tasks/{task_id}/remote-executions",
            canonical_digest(body),
            command,
            replay_guard=lambda db, live, r: self._load(db, live, r["id"]),
        )

    def _request_stop(self, db, live, state, **provenance):
        """Reduce-only stop: desired stop, pending cancellation, active grant cancelling."""
        state.update(desired="stop", cancellation="pending", state="stop_requested")
        state["stop_provenance"] = {**decision_provenance(live), **provenance}
        # Pause means stop/hold, never process suspension or automatic resume.
        op, _ = self._operation(db, live, state["proposal"])
        grant = self._grant(db, live, op["grant_id"])
        if grant["status"] == "active":
            updated, operation_ids = self._request_grant_cancellation(db, grant, grant["revision"])
            self._event(
                db,
                live,
                grant["project_id"],
                grant["task_id"],
                "execution.grant_cancel_requested",
                updated["revision"],
                {
                    "grant_id": grant["id"],
                    "epoch": updated["epoch"],
                    "operation_ids": operation_ids,
                    "cancellation": self._cancellation_payload(db, updated),
                    "operational_only": True,
                },
            )

    def worker_cancel(self, worker, ident, key, *, expected_revision, proposal_digest):
        """Reduce-only cancel of the worker's own route, authorized by its worker credential.

        No human credential is involved: the dispatcher worker of the admitted operation
        (the executor enrollment's worker principal) may only stop a route it dispatches,
        never pause, approve, start or touch another worker's route. The route state
        records the credential kind and ``cancel_authority``.
        """

        def command(db, live):
            state = self._load(db, live, ident)
            op, _ = self._operation(db, live, state["proposal"])
            if live.get("kind") != "worker" or live["id"] != op["worker_principal_id"]:
                raise Forbidden("Only the route's own dispatcher worker may cancel here.")
            if state["proposal_digest"] != proposal_digest:
                raise Conflict("Review the current exact remote proposal.")
            if state["revision"] != expected_revision:
                # Another writer moved the route: the caller re-reads it and asks again.
                raise RouteRevisionChanged("Review the current exact remote proposal.")
            self._request_stop(
                db,
                live,
                state,
                cancel_authority="executor_worker",
                worker_principal_id=live["id"],
            )
            return 200, self._save(db, live, state)

        return self._mutate(
            worker,
            key,
            "POST",
            f"/internal/remote/{ident}/cancel",
            canonical_digest(["cancel", expected_revision, proposal_digest]),
            command,
            audience="worker",
            replay_guard=lambda db, live, r: self._load(db, live, ident),
        )[1]

    def command(self, actor, ident, key, payload):
        body = self._body(RemoteCommand, payload)

        def command(db, live):
            self._human(live)
            if body["command"] in {"approve", "start"}:
                require_decision_actor(live, forbidden=Forbidden)
            state = self._load(db, live, ident)
            if (
                state["revision"] != body["expected_revision"]
                or state["proposal_digest"] != body["proposal_digest"]
            ):
                raise Conflict("Review the current exact remote proposal.")
            choice = body["command"]
            if choice in {"pause", "cancel"}:
                self._request_stop(db, live, state)
            else:
                op = self._current(db, live, state)
                if choice == "approve" and state["state"] == "proposed":
                    admission = _admit_workload(
                        db,
                        state["project_id"],
                        state["proposal"]["selection"],
                        op["worker_principal_id"],
                    )
                    if admission is not None:
                        state["input_admission"] = admission
                    state.update(approved_by=live["id"], state="reviewed")
                    state["approval_provenance"] = decision_provenance(live)
                elif choice == "start" and state["state"] == "reviewed":
                    if state["proposal"]["selection"]["target"] == "kubernetes":
                        self._queue_kubernetes(db, live, state, op)
                    state.update(desired="run", state="queued")
                    state["start_provenance"] = decision_provenance(live)
                else:
                    raise Conflict("No resumable route; reconcile and obtain fresh authority.")
            return 200, self._save(db, live, state)

        return self._mutate(
            actor,
            key,
            "POST",
            f"/remote-executions/{ident}/commands",
            canonical_digest(body),
            command,
            replay_guard=lambda db, live, r: self._load(db, live, ident),
        )

    def begin(self, worker, ident, action, *, preflight_digest=None, expected_revision=None):
        """No idempotent cached effect permission: commit one intent, then call provider.

        ``expected_revision`` (default None: unchecked) makes a caller that evaluated the
        route earlier fail with Conflict if the route changed since, in the same
        transaction that commits the effect.
        """
        if action not in {"create", "start", "stop", "delete", "observe"}:
            raise Conflict("Unsupported remote effect.")

        def command(db, live):
            state = self._load(db, live, ident)
            op, _ = self._operation(db, live, state["proposal"])
            if live["id"] != op["worker_principal_id"]:
                raise Forbidden("Wrong dispatcher worker.")
            if expected_revision is not None and state["revision"] != expected_revision:
                raise RouteRevisionChanged("Route changed since it was evaluated.")
            if state.get("dispatch_id") is not None:
                raise Conflict(
                    "Kubernetes route uses the claimed dispatch outbox, not route effects."
                )
            # The one stop a route may send (below) is never refused for spent observations.
            if action != "stop" and effects_spent(state) >= effect_budget(
                state["proposal"]["selection"]["resources"]["max_seconds"]
            ):
                raise Conflict(
                    "Remote observation budget exhausted; manual reconciliation required."
                )
            if action != "observe" and any(e["action"] == action for e in state["effects"]):
                # ADR 0331: the one exception is a start whose every earlier start the trusted
                # server provably refused before its provider call (its own claim_refused
                # record for the nonce plus the unsent receipt shape), read in this
                # transaction under the caller's org. Create, stop and delete never repeat.
                from .salad_unclaimed import prior_starts_unsent

                if action != "start" or not prior_starts_unsent(db, live["org_id"], state):
                    raise Conflict("Effect already attempted; read-only reconciliation required.")
            if action in {"create", "start"}:
                self._current(db, live, state)
                spec = get_target(state["proposal"]["selection"]["target"])
                if spec.billable and spec.admission_hook is None:
                    raise Conflict("Billable target has no admission hook; refusing.")
                if spec.admission_hook is not None:
                    spec.admission_hook(db, live, state["proposal"], op)
                if action == "start" and state["proposal"]["selection"]["target"] == "kubernetes":
                    raise Conflict(
                        "Kubernetes create includes start; separate restart is forbidden."
                    )
                if (
                    not state["approved_by"]
                    or state["desired"] != "run"
                    or state["reallocated"]
                    or state["state"] not in {"queued", "stopped"}
                    or not preflight_digest
                ):
                    raise Conflict("Fresh preflight and reviewed remote authority required.")
                if action == "start" and (
                    not state["termination_confirmed"] or state["provider_status"] != "stopped"
                ):
                    raise Conflict("Exact stopped-group readback required before start.")
                if action == "create" and state["effects"]:
                    raise Conflict("Observed/uncertain operations cannot be created again.")
            elif action == "stop":
                # Expired/revoked leases retain narrowly scoped stop-only authority.
                if state["desired"] != "stop" and op["desired_state"] != "cancel_requested":
                    raise Conflict("Human stop/pause or grant cancellation required.")
            elif action == "delete" and (
                not state["termination_confirmed"] or state["desired"] != "stop"
            ):
                raise Conflict("Confirmed termination and stop intent required before deletion.")
            effect = dict(
                id=uuid.uuid4().hex,
                action=action,
                requested_at=utc_now(),
                epoch=state["proposal"]["epoch"],
                preflight_digest=preflight_digest,
            )
            state["effects"].append(effect)
            state["state"] = "unknown"  # A crash/lost reply is durably unresolved.
            if action == "stop":
                state["cancellation"] = "unknown"
                state["desired"] = "stop"
            return 201, self._save(db, live, state)

        return self._mutate(
            worker,
            uuid.uuid4().hex,
            "POST",
            f"/internal/remote/{ident}/{action}",
            canonical_digest([action, preflight_digest]),
            command,
            audience="worker",
            stub_response=digest_only,
        )[1]

    def record(self, worker, ident, effect_id, readback):
        body = self._body(ProviderReadback, readback)

        def command(db, live):
            state = self._load(db, live, ident)
            op, _ = self._operation(db, live, state["proposal"])
            if op["worker_principal_id"] != live["id"]:
                raise Forbidden("Wrong receipt worker.")
            if state["effects"][-1]["id"] != effect_id:
                raise Conflict("Late/out-of-order receipt cannot overwrite current evidence.")
            effect = state["effects"][-1]
            if body["provenance"] != "synthetic" and not self._provider_receipt_allowed(
                db, live, state, effect_id, body
            ):
                raise Forbidden("Live provider evidence intake is not activated.")
            observed = _parse_utc(body["observed_at"])
            if not _parse_utc(effect["requested_at"]) <= observed <= datetime.now(UTC):
                raise Conflict("Receipt timestamp outside the effect window.")
            if state["provider_id"] and body["provider_id"] not in {None, state["provider_id"]}:
                raise Conflict("Provider identity substitution.")
            for link in body["evidence"]:
                if link["manifest_id"] or link["custody"] == "quarantined":
                    manifest = db.execute(
                        "SELECT * FROM artifact_manifests WHERE id=? AND project_id=? "
                        "AND operation_id=? AND epoch=? AND plan_digest=?",
                        (
                            link["manifest_id"],
                            state["project_id"],
                            op["operation_id"],
                            op["epoch"],
                            state["proposal"]["plan_digest"],
                        ),
                    ).fetchone()
                    if manifest is None or manifest["manifest_digest"] != link["sha256"]:
                        raise Conflict("Evidence has no matching operation-bound artifact custody.")
                    link["custody"] = "quarantined"
            if (
                state["allocation_id"]
                and body["allocation_id"]
                and state["allocation_id"] != body["allocation_id"]
            ):
                state["reallocated"] = True
            state["provider_id"] = state["provider_id"] or body["provider_id"]
            state["allocation_id"] = state["allocation_id"] or body["allocation_id"]
            state["provider_status"] = body["state"]
            state["termination_confirmed"] = (
                body["termination_confirmed"] and not state["reallocated"]
            )
            state["cost_cents"] = body["cost_cents"]
            state["state"] = "unknown" if state["reallocated"] else body["state"]
            if state["cancellation"] != "not_requested":
                state["cancellation"] = (
                    "confirmed"
                    if state["termination_confirmed"]
                    else ("pending" if body["response_status"] == 202 else "unknown")
                )
            receipt = dict(
                effect_id=effect_id,
                target=state["proposal"]["selection"]["target"],
                route_digest=state["proposal_digest"],
                **body,
            )
            state["receipts"].append(_collapse_unchanged_poll(state, receipt))
            return 200, self._save(db, live, state)

        return self._mutate(
            worker,
            effect_id,
            "POST",
            f"/internal/remote/{ident}/receipts",
            canonical_digest(body),
            command,
            audience="worker",
            # A retried receipt (same effect id and body) is answered from the exact state
            # event this receipt saved, checked against the digest kept here.
            stub_response=lambda _status, state: idempotency_stub(
                state, route_id=state["id"], revision=state["revision"]
            ),
            replay_stub=lambda db, live, stub: self._saved_state(db, live, ident, stub),
        )[1]

    def _saved_state(self, db, actor, ident, stub):
        """The route state event a receipt saved, for an idempotent replay of that receipt.

        Read in the replay's own transaction, scoped to the caller's organization, like the
        stored response it replaces. Anything missing or different refuses the retry; the
        caller then reads the route instead.
        """
        if stub.get("route_id") != ident or not isinstance(stub.get("revision"), int):
            raise Conflict("Receipt replay record does not name this route.")
        row = db.execute(
            "SELECT payload_json FROM events WHERE org_id=? "
            "AND event_type='remote_execution.state' AND resource_revision=? "
            "AND json_extract(payload_json,'$.id')=? ORDER BY cursor DESC LIMIT 1",
            (actor["org_id"], stub["revision"], ident),
        ).fetchone()
        if row is None:
            raise Conflict("Receipt replay state is no longer available; read the route.")
        return json.loads(row[0])

    def route_snapshots(self, worker):
        """Read-only latest states of the routes THIS worker may act on (cleanup input).

        A route is returned only if its organization is the worker's, its project is
        accessible to the worker's credential, and its admitted external operation
        names this worker principal: the same checks ``begin`` and ``record`` apply. A
        route failing any of them is never returned, so it never reaches a provider port.
        """
        hooks = cleanup_hooks()
        with closing(hooks.open_readonly(self.database_path)) as db:
            live = self._live_principal(db, worker, audience="worker")

        def admit(db, state):
            try:
                self._project(db, live, state["project_id"])
                op, _ = self._operation(db, live, state["proposal"])
            except (Forbidden, NotFound, Conflict):
                return False
            return op["worker_principal_id"] == live["id"]

        return hooks.read_route_snapshots(self.database_path, org_id=live["org_id"], admit=admit)

    def record_group_cleanup(self, worker, ident, audit):
        """Append one cleanup audit event; route identity fields come from the record."""

        cleanup = cleanup_hooks()
        try:
            audit = cleanup.parse_cleanup_audit(audit)
        except ValueError:
            raise Conflict("Cleanup audit has an unsupported shape.") from None

        def command(db, live):
            state = self._load(db, live, ident)
            op, _ = self._operation(db, live, state["proposal"])
            if live["id"] != op["worker_principal_id"]:
                raise Forbidden("Wrong dispatcher worker.")
            payload = dict(
                audit,
                route_id=ident,
                route_digest=state["proposal_digest"],
                operation_id=state["proposal"]["operation_id"],
                group=hooks_for(state["proposal"]["selection"]["target"]).cleanup_group(
                    state["proposal"]["selection"]
                ),
                provider_id=state.get("provider_id"),
                route_state=state["state"],
            )
            self._event(
                db,
                live,
                state["project_id"],
                state["task_id"],
                "remote.group_cleanup_recorded",
                state["revision"],
                payload,
            )
            return 201, payload

        return self._mutate(
            worker,
            uuid.uuid4().hex,
            "POST",
            f"/internal/remote/{ident}/group-cleanup",
            canonical_digest(audit),
            command,
            audience="worker",
            stub_response=digest_only,
        )[1]

    def _provider_receipt_allowed(self, db, worker, state, effect_id, body=None):
        # Only a separately server-composed store can accept provider evidence.
        # Neither a public payload nor adapter injection activates this boundary.
        return False

    def get(self, actor, ident):
        with _connected(self.database_path) as db:
            live = self._live_principal(db, actor, audience=actor.get("audience", "control"))
            state = self._load(db, live, ident)
            # Connection presence never renews a lease, cancels or grants execution.
            from .campaign_route_live_path import (
                CONTROL_SURFACE,
                builtin_proxy_view,
                campaign_live_path,
            )

            state["control_surface"] = "desktop_control_only"
            state["go_no_go"] = "no_go_live_activation_blocked"
            hooks_for(state["proposal"]["selection"]["target"]).project_state(state)
            live_path = campaign_live_path(db, live["org_id"], ident)
            if live_path is not None:
                # A campaign stage's route runs through the Salad executor and the guardian, not
                # control's disabled built-in proxy: report the real path, and keep the built-in
                # proxy's state under its own label (read-only; nothing here enables anything).
                # go_no_go and proxy_safety stay for existing readers (desktop renderer).
                from .salad_proxy_contract import safety_projection

                state["control_surface"] = CONTROL_SURFACE
                state["live_path"] = live_path
                state["builtin_proxy"] = builtin_proxy_view(safety_projection())
            state["authority_status"] = "unreviewed"
            if state["approved_by"]:
                try:
                    self._current(db, live, state)
                except (Conflict, Forbidden, NotFound):
                    state["authority_status"] = "fenced_reconciliation_only"
                else:
                    state["authority_status"] = "current_offline_only"
            return state

    def claim_proxy(self, worker, ident, effect_id, policy, preflight, *, recheck=False):
        """Server-only use-time admission and durable one-use nonce. No public API.

        The target's hooks supply the admission checks, event and idempotency path;
        they run inside this ``_mutate`` transaction.
        """
        hooks = hooks_for(policy.target.selection.target)
        path = hooks.claim_path(ident)

        def command(db, live):
            return hooks.claim_proxy(self, db, live, ident, effect_id, policy, preflight, recheck)

        return self._mutate(
            worker,
            uuid.uuid4().hex,
            "POST",
            path,
            canonical_digest([ident, effect_id]),
            command,
            audience="worker",
            stub_response=digest_only,
        )[1]

    def claim_salad_proxy(self, worker, ident, effect_id, policy, preflight, *, recheck=False):
        """Deprecated alias of ``claim_proxy`` (identical behaviour)."""
        warnings.warn(
            "claim_salad_proxy is deprecated; use claim_proxy",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.claim_proxy(worker, ident, effect_id, policy, preflight, recheck=recheck)

    def list(self, actor, task_id):
        with _connected(self.database_path) as db:
            live = self._live_principal(db, actor)
            self._task(db, live, task_id)
            rows = db.execute(
                "SELECT payload_json FROM events WHERE org_id=? AND task_id=? "
                "AND event_type='remote_execution.state' AND resource_revision=1 LIMIT 33",
                (live["org_id"], task_id),
            ).fetchall()
            if len(rows) > 32:
                raise Conflict("Remote route listing exceeds bound.")
            return {"routes": [self.get(live, json.loads(r[0])["id"]) for r in rows]}
