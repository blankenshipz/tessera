"""Control API routes for the security master, under the trading data area.

``build_router()`` returns an ``APIRouter`` for ``/trading/data/secmaster``. It is exposed
through the ``tessera.trading.routers`` entry point, which core mounts through
``tessera_control.trading_plugins``. Every route refuses with 409
``trading_module_disabled`` unless the trading module is enabled.

Permissions reuse the data API's: ``data:read`` agents read, ``data:propose`` agents
propose and withdraw their own proposals, and only the instance owner (``human_session`` or
the labelled root owner credential) runs a build, approves a policy, resolves a review item
or rejects a proposal. One exception: a ``data:decide_delegated`` agent may run a proposed build
that an owner-signed trading data rule covers (``tessera_control.trading_data_delegation``).
Reads take ``as_of_cursor`` and answer with ``cursor``.

A plan-sealed window (ADR 0345) binds every caller, the owner included: a read dated on or
after its first day is refused (``sealed_window_refused``) and every other read is clamped to
facts dated before it (``clamped_by_sealed_window`` in the answer).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tessera_control.execution_api import Key
from tessera_control.external_agent_api import Actor, external_actor
from tessera_control.research_api_errors import CodedErrorRoute, RefusalOut
from tessera_control.research_read_cursor import (
    CURSOR_MOVED,
    CURSOR_UNSTABLE,
    AsOfCursor,
    pinned_read,
)
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict, NotFound
from tessera_control.trading_data_delegation import (
    RUN_HEADER,
    RUN_ROOT_HEADER,
    TradingDataDelegationStore,
    agent_run,
)

from ._scope import CONNECTOR_IDS, trading_scope_problem
from .delegated import DelegatedDataLog
from .owner_decisions import owner_decision_source
from .service import (
    MAX_BUILD_BYTES,
    NotFoundError,
    SecmasterError,
    SecmasterService,
    flagged,
    locked_plan_pin,
    restore_hold_active,
    sealed_ceiling,
)

PREFIX = "/trading/data/secmaster"
READ_SCOPE = "data:read"
PROPOSE_SCOPE = "data:propose"

Day = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
Instant = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
]
SecurityId = Annotated[str, StringConstraints(pattern=r"^sm_[0-9a-f]{16}$")]
ItemId = Annotated[str, StringConstraints(pattern=r"^rv_[0-9a-f]{16}$")]
ProposalId = Annotated[str, StringConstraints(pattern=r"^smp_[0-9a-f]{32}$")]
Ticker = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,31}$")]
PolicyRef = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}@[a-f0-9]{64}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Rationale = Annotated[str, StringConstraints(min_length=1, max_length=500)]

CONFLICT_CODES: dict[str, str] = {
    "trading_module_disabled": "the trading module is not enabled on this instance",
    "data_not_configured": "the operator has not configured research data",
    "data_config_invalid": "research-data.json is unsafe or invalid",
    "connector_not_configured": "the operator config does not list a secmaster connector",
    "policy_unknown": "no built-in or approved policy has that ref",
    "policy_digest_mismatch": "the ref's digest does not match the policy content",
    "policy_ref_required": "final-return needs the plan's pinned policy ref; there is no default",
    "policy_unpinned": "no owner-approved policy has the pinned digest",
    "policy_is_resolver_default": "the pin names the built-in default policy, not an owner choice",
    "accept_assumed_not_planned": "accept_assumed differs from the locked plan's value",
    "plan_unreadable": "the Trading module's locked plan cannot be read",
    "proposal_invalid": "the proposal body does not validate",
    "proposal_not_pending": "the proposal was already decided or withdrawn",
    "proposal_digest_stale": "expected_digest does not match the proposal",
    "proposal_kind_mismatch": "the proposal is not of the kind this action takes",
    "proposal_not_yours": "only the proposer withdraws a proposal",
    "idempotency_key_reused": "the key was used for a different proposal",
    "idempotency_conflict": "the key was used for a different decision",
    "build_in_progress": "a build is running; wait for it to finish",
    "outcome_unknown": "a build stopped without recording its outcome; it is not run again "
    "automatically: read the proposal's or the status's reconciliation, then ask for a new build. "
    "Or an interrupted approval or resolution cannot be settled from the review log",
    "restore_hold": "control state is held after a restore; trading data decisions are disabled",
    "outside_delegation": "the delegation or the involvement level does not cover this proposal; "
    "it waits for the owner and the reasons are named",
    "already_decided": "another delegated request already named this proposal",
    "trading_data_kind_unknown": "no decision exists for this kind of proposal",
    "not_applied": "the recorded decision was closed without running the build",
    "review_not_recorded": "the decision could not be written to the review log",
    "sealed_window_refused": "the read is dated on or after the first day a locked plan seals for "
    "the security master's sources",
    "plan_seal_unreadable": "the sealed windows cannot be read, so every dated read is refused",
    CURSOR_MOVED: "the data state changed since as_of_cursor; read again without it",
    CURSOR_UNSTABLE: "the data state kept changing during the read; retry",
}


def _conflicts(*codes: str) -> dict[int | str, dict[str, Any]]:
    listed = "; ".join(f"`{code}`: {CONFLICT_CODES[code]}" for code in codes)
    return {409: {"model": RefusalOut, "description": "Conflict. Codes: " + listed}}


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(extra="allow")


class ProposeBuild(_In):
    """Sources to (re)build from. ``vendor``: the lifecycle request (fixed paths under the
    operator's library). ``edgar``: CIKs and options. ``max_bytes``: the build stops when its
    sources deliver more; a delegation covers only a build that declares it. Nothing runs until
    it is decided."""

    vendor: dict[str, Any] | None = None
    edgar: dict[str, Any] | None = None
    max_bytes: Annotated[int, Field(strict=True, ge=1, le=MAX_BUILD_BYTES)] | None = None
    rationale: Rationale | None = None


class ResolutionValues(_In):
    reason: (
        Literal["acquired", "bankruptcy_or_for_cause", "voluntary", "exchange_move", "unknown"]
        | None
    ) = None
    consideration: Literal["cash", "stock", "mixed", "unknown"] | None = None
    cash_per_share: Annotated[float, Field(ge=0)] | None = None
    exchange_ratio: Annotated[float, Field(gt=0)] | None = None
    acquirer_security: SecurityId | None = None
    final_price: Annotated[float, Field(ge=0)] | None = None
    distribution_ratio: Annotated[float, Field(gt=0)] | None = None
    accepted: bool | None = None


class ProposeResolution(_In):
    values: ResolutionValues
    rationale: Rationale | None = None


class ProposePolicy(_In):
    """A full final-return policy (GET /policies shows the built-in ones)."""

    policy: dict[str, Any]
    rationale: Rationale | None = None


class Decide(_In):
    """Name the exact proposal digest you decide (read it with GET /proposals/{id})."""

    expected_digest: Digest
    rationale: Rationale | None = None


class DecideDelegated(_In):
    """The delegation to decide under and the exact proposal digest."""

    delegation_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    expected_digest: Digest


class OwnerResolve(_In):
    values: ResolutionValues
    rationale: Rationale


class ProposalOut(_Out):
    id: str
    kind: str
    status: str
    digest: str
    body: dict[str, Any]


class ProposalListOut(_Out):
    proposals: list[ProposalOut]
    cursor: str


class ReadOut(_Out):
    cursor: str


class DecisionOut(_Out):
    pass


def _store(request: Request):
    return request.app.state.research_data


Store = Annotated[Any, Depends(_store)]


def _run_identity(
    run_id: Annotated[str | None, Header(alias=RUN_HEADER)] = None,
    root_run_id: Annotated[str | None, Header(alias=RUN_ROOT_HEADER)] = None,
) -> dict[str, str] | None:
    return agent_run(run_id, root_run_id)


Run = Annotated[Any, Depends(_run_identity)]


def _gate() -> None:
    problem = trading_scope_problem()
    if problem is not None:
        raise Conflict(f"trading_module_disabled: {problem}")


def _authorize(store, actor, level: str) -> str:
    _gate()
    return store.authorize(actor, level)


def _service(store) -> SecmasterService:
    config = store.data_config()

    def settings(connector_id: str):
        entry = config.connectors.get(connector_id)
        return None if entry is None else dict(entry.settings)

    return SecmasterService(
        store.storage(),
        settings=settings,
        plan_pin=lambda: locked_plan_pin(store.database_path),
        ceiling=lambda: sealed_ceiling(store.database_path),
        restore_hold=lambda: restore_hold_active(store.database_path),
    )


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except NotFoundError as error:
        raise NotFound(str(error)) from None
    except SecmasterError as error:
        raise Conflict(str(error)) from None
    except KeyError as error:
        raise NotFound(f"security_unknown: {error}") from None


def _read(store, actor, read, as_of_cursor):
    _authorize(store, actor, "read")
    service = _service(store)
    return flagged(pinned_read(service.revision, lambda: _call(read, service), as_of_cursor))


_READ_CODES = (
    "trading_module_disabled",
    "data_not_configured",
    "data_config_invalid",
    CURSOR_MOVED,
    CURSOR_UNSTABLE,
)
_READS = _conflicts(*_READ_CODES)  # no dated fact: policies and proposals
_DATED_READS = _conflicts(*_READ_CODES, "plan_seal_unreadable")  # clamped, never dated
_DAY_READS = _conflicts(*_READ_CODES, "plan_seal_unreadable", "sealed_window_refused")
_DECIDE = (
    "trading_module_disabled",
    "proposal_not_pending",
    "proposal_digest_stale",
    "proposal_kind_mismatch",
    "idempotency_conflict",
    "outcome_unknown",
    "restore_hold",
)


def build_router() -> APIRouter:
    # The module gate is a router-level dependency, so a route added later cannot forget it.
    # Authentication runs first (ADR 0202): a non-owner credential on an owner route is refused
    # with owner_route_denied before the gate or the handler. FastAPI caches the dependency, so
    # each handler's ``Actor`` is this same resolved caller.
    router = APIRouter(
        prefix=PREFIX,
        route_class=CodedErrorRoute,
        tags=["trading-secmaster", "experimental"],
        dependencies=[Depends(external_actor), Depends(_gate)],
    )

    @router.get("/status", response_model=ReadOut, responses=_DATED_READS)
    def status(actor: Actor, store: Store, as_of_cursor: AsOfCursor = None):
        """Log heads, the current final-return policy, coverage and pending proposals."""
        return _read(store, actor, lambda s: s.status(), as_of_cursor)

    @router.get("/universe", response_model=ReadOut, responses=_DAY_READS)
    def universe(
        actor: Actor,
        store: Store,
        on: Day,
        as_of: Instant | None = None,
        as_of_cursor: AsOfCursor = None,
    ):
        """Securities listed on ``on`` (dead ones included), using facts known at ``as_of``."""
        return _read(store, actor, lambda s: s.universe(on, as_of), as_of_cursor)

    @router.get("/resolve", response_model=ReadOut, responses=_DAY_READS)
    def resolve(
        actor: Actor,
        store: Store,
        ticker: Ticker,
        on: Day,
        as_of: Instant | None = None,
        as_of_cursor: AsOfCursor = None,
    ):
        """Who held ``ticker`` on ``on``. A recycled symbol resolves to the holder then."""
        return _read(store, actor, lambda s: s.resolve(ticker, on, as_of), as_of_cursor)

    @router.get("/securities/{security_id}", response_model=ReadOut, responses=_DATED_READS)
    def security(
        security_id: SecurityId,
        actor: Actor,
        store: Store,
        as_of: Instant | None = None,
        as_of_cursor: AsOfCursor = None,
    ):
        """One security: ticker intervals, CIK link, listing and its dated event history."""
        return _read(store, actor, lambda s: s.security(security_id, as_of), as_of_cursor)

    @router.get(
        "/securities/{security_id}/final-return",
        response_model=ReadOut,
        responses=_conflicts(
            "trading_module_disabled",
            "data_not_configured",
            "policy_unknown",
            "policy_digest_mismatch",
            "policy_ref_required",
            "policy_unpinned",
            "policy_is_resolver_default",
            "accept_assumed_not_planned",
            "plan_unreadable",
            "plan_seal_unreadable",
            CURSOR_MOVED,
            CURSOR_UNSTABLE,
        ),
    )
    def final_return(
        security_id: SecurityId,
        actor: Actor,
        store: Store,
        as_of: Instant | None = None,
        policy_ref: PolicyRef | None = None,
        accept_assumed: bool | None = None,
        plan_pin_digest: Digest | None = None,
        as_of_cursor: AsOfCursor = None,
    ):
        """The final return from facts known at ``as_of`` only. With a locked Trading plan, its
        pinned policy (owner-approved, by digest) and ``accept_assumed`` apply and a differing
        request value is refused. Without one, ``plan_pin_digest`` or ``policy_ref`` is required
        and the result is diagnostic only. The result echoes the policy digest used."""
        return _read(
            store,
            actor,
            lambda s: s.final_return(
                security_id, as_of, policy_ref, accept_assumed, plan_pin_digest=plan_pin_digest
            ),
            as_of_cursor,
        )

    @router.get("/audit", response_model=ReadOut, responses=_DATED_READS)
    def audit(
        actor: Actor, store: Store, as_of: Instant | None = None, as_of_cursor: AsOfCursor = None
    ):
        """Coverage: classified delistings, mergers with terms, unmatched, EDGAR-only."""
        return _read(store, actor, lambda s: s.audit(as_of), as_of_cursor)

    @router.get("/review", response_model=ReadOut, responses=_DATED_READS)
    def review(
        actor: Actor, store: Store, as_of: Instant | None = None, as_of_cursor: AsOfCursor = None
    ):
        """The needs_review queue: every flagged event, with its item_id."""
        return _read(store, actor, lambda s: s.review_queue(as_of), as_of_cursor)

    @router.get("/policies", response_model=ReadOut, responses=_READS)
    def policies(actor: Actor, store: Store, as_of_cursor: AsOfCursor = None):
        """Built-in, approved and proposed final-return policies, with their refs."""
        return _read(store, actor, lambda s: s.policies(), as_of_cursor)

    @router.get("/proposals", response_model=ReadOut, responses=_READS)
    def proposals(
        actor: Actor,
        store: Store,
        kind: Literal["build", "resolution", "policy"] | None = None,
        as_of_cursor: AsOfCursor = None,
    ):
        return _read(store, actor, lambda s: {"proposals": s.proposals(kind)}, as_of_cursor)

    @router.get("/proposals/{proposal_id}", response_model=ReadOut, responses=_READS)
    def proposal(
        proposal_id: ProposalId, actor: Actor, store: Store, as_of_cursor: AsOfCursor = None
    ):
        return _read(store, actor, lambda s: s.proposal(proposal_id), as_of_cursor)

    # -- propose (data:propose agents and people) ------------------------------------------

    def _propose(store, actor, key, kind, body, rationale, run):
        who = _authorize(store, actor, "propose")
        service = _service(store)
        return _call(
            service.propose,
            kind,
            body,
            by=who,
            rationale=rationale,
            idempotency_key=key,
            agent_run=run,
        )

    _PROPOSE = _conflicts("trading_module_disabled", "proposal_invalid", "idempotency_key_reused")

    @router.post("/builds", status_code=201, response_model=ProposalOut, responses=_PROPOSE)
    def propose_build(body: ProposeBuild, actor: Actor, key: Key, store: Store, run: Run):
        """Propose a rebuild. Nothing is fetched until it is decided."""
        payload = body.model_dump(exclude_none=True, exclude={"rationale"})
        return _propose(store, actor, key, "build", payload, body.rationale, run)

    @router.post(
        "/review/{item_id}/proposals",
        status_code=201,
        response_model=ProposalOut,
        responses=_PROPOSE,
    )
    def propose_resolution(
        item_id: ItemId, body: ProposeResolution, actor: Actor, key: Key, store: Store, run: Run
    ):
        """Propose how to resolve a needs_review item. The owner decides."""
        values = body.values.model_dump(exclude_none=True)
        return _propose(
            store,
            actor,
            key,
            "resolution",
            {"item_id": item_id, "values": values},
            body.rationale,
            run,
        )

    @router.post("/policies", status_code=201, response_model=ProposalOut, responses=_PROPOSE)
    def propose_policy(body: ProposePolicy, actor: Actor, key: Key, store: Store, run: Run):
        """Propose a final-return policy version. Only the owner approves one."""
        return _propose(store, actor, key, "policy", {"policy": body.policy}, body.rationale, run)

    @router.post(
        "/proposals/{proposal_id}/withdraw",
        response_model=ProposalOut,
        responses=_conflicts(*_DECIDE, "build_in_progress", "proposal_not_yours"),
    )
    def withdraw(proposal_id: ProposalId, body: Decide, actor: Actor, key: Key, store: Store):
        who = _authorize(store, actor, "propose")
        return _call(
            _service(store).withdraw,
            proposal_id,
            body.expected_digest,
            by=who,
            rationale=body.rationale,
            idempotency_key=key,
        )

    # -- under a delegation ------------------------------------------------------------------

    @router.post(
        "/proposals/{proposal_id}/delegated-decision",
        response_model=DecisionOut,
        responses=_conflicts(
            "trading_module_disabled",
            "outside_delegation",
            "already_decided",
            "trading_data_kind_unknown",
            "proposal_not_pending",
            "proposal_digest_stale",
            "build_in_progress",
            "connector_not_configured",
            "outcome_unknown",
            "not_applied",
            "restore_hold",
        ),
    )
    def delegated_decision(
        proposal_id: ProposalId,
        body: DecideDelegated,
        actor: Actor,
        key: Key,
        store: Store,
        run: Run,
    ):
        """Run a proposed build that an owner-signed trading data rule covers. Everything else,
        every policy and every resolution waits for the owner. Sending the request again finishes
        an interrupted one; it never runs a build twice."""
        control = TradingDataDelegationStore(store.state_dir)
        log = DelegatedDataLog(_service(store))
        return flagged(control.decide(actor, proposal_id, key, body.model_dump(), log=log, run=run))

    # -- owner only --------------------------------------------------------------------------

    @router.post(
        "/builds/{proposal_id}/run",
        response_model=DecisionOut,
        responses=_conflicts(
            *_DECIDE, "build_in_progress", "connector_not_configured", "data_not_configured"
        ),
    )
    def run_build(proposal_id: ProposalId, body: Decide, actor: Actor, key: Key, store: Store):
        """Owner only. Ingest the proposed sources, then materialize the master."""
        who = _authorize(store, actor, "owner")
        return _call(
            _service(store).run_build,
            {},
            by=who,
            proposal=(proposal_id, body.expected_digest),
            rationale=body.rationale,
            idempotency_key=key,
        )

    @router.post(
        "/policies/{proposal_id}/approve",
        response_model=DecisionOut,
        responses=_conflicts(*_DECIDE, "review_not_recorded"),
    )
    def approve_policy(proposal_id: ProposalId, body: Decide, actor: Actor, key: Key, store: Store):
        """Owner only. Approve a proposed policy; experiments then cite its ``policy_ref``."""
        who = _authorize(store, actor, "owner")
        return _call(
            _service(store).approve_policy,
            by=who,
            proposal=(proposal_id, body.expected_digest),
            rationale=body.rationale,
            idempotency_key=key,
        )

    @router.post(
        "/review/{item_id}/resolve",
        response_model=DecisionOut,
        responses=_conflicts(
            "trading_module_disabled",
            "proposal_invalid",
            "idempotency_conflict",
            "outcome_unknown",
            "restore_hold",
            "review_not_recorded",
        ),
    )
    def resolve_item(item_id: ItemId, body: OwnerResolve, actor: Actor, key: Key, store: Store):
        """Owner only. Record a resolution (``known_at`` = now; it never changes the past)."""
        who = _authorize(store, actor, "owner")
        return _call(
            _service(store).resolve_item,
            by=who,
            item_id=item_id,
            values=body.values.model_dump(exclude_none=True),
            rationale=body.rationale,
            idempotency_key=key,
        )

    @router.post(
        "/resolutions/{proposal_id}/approve",
        response_model=DecisionOut,
        responses=_conflicts(*_DECIDE, "review_not_recorded"),
    )
    def approve_resolution(
        proposal_id: ProposalId, body: Decide, actor: Actor, key: Key, store: Store
    ):
        """Owner only. Approve an agent's proposed resolution."""
        who = _authorize(store, actor, "owner")
        return _call(
            _service(store).resolve_item,
            by=who,
            proposal=(proposal_id, body.expected_digest),
            rationale=body.rationale,
            idempotency_key=key,
        )

    @router.post(
        "/proposals/{proposal_id}/reject",
        response_model=ProposalOut,
        responses=_conflicts(*_DECIDE, "build_in_progress"),
    )
    def reject(proposal_id: ProposalId, body: Decide, actor: Actor, key: Key, store: Store):
        """Owner only. Close a proposal without acting on it."""
        who = _authorize(store, actor, "owner")
        return _call(
            _service(store).reject,
            proposal_id,
            body.expected_digest,
            by=who,
            rationale=body.rationale,
            idempotency_key=key,
        )

    @router.post(
        "/delegated-decisions/reconcile",
        response_model=DecisionOut,
        responses=_conflicts("trading_module_disabled", "data_not_configured"),
    )
    def reconcile_delegated(actor: Actor, store: Store):
        """Owner only. Finish or report each delegated decision that an interrupted call left
        open. A build that stopped part way is reported, never run again."""
        _authorize(store, actor, "owner")
        control = TradingDataDelegationStore(store.state_dir)
        return flagged(control.reconcile(actor, log=DelegatedDataLog(_service(store))))

    # Route access (ADR 0202): the level each handler already passes to ``_authorize``.
    declare_routes(
        router,
        {
            "GET " + PREFIX + "/status": "read",
            "GET " + PREFIX + "/universe": "read",
            "GET " + PREFIX + "/resolve": "read",
            "GET " + PREFIX + "/securities/{security_id}": "read",
            "GET " + PREFIX + "/securities/{security_id}/final-return": "read",
            "GET " + PREFIX + "/audit": "read",
            "GET " + PREFIX + "/review": "read",
            "GET " + PREFIX + "/policies": "read",
            "GET " + PREFIX + "/proposals": "read",
            "GET " + PREFIX + "/proposals/{proposal_id}": "read",
            "POST " + PREFIX + "/builds": "propose",
            "POST " + PREFIX + "/review/{item_id}/proposals": "propose",
            "POST " + PREFIX + "/policies": "propose",
            "POST " + PREFIX + "/proposals/{proposal_id}/withdraw": "propose",
            "POST " + PREFIX + "/proposals/{proposal_id}/delegated-decision": "decide_delegated",
            "POST " + PREFIX + "/delegated-decisions/reconcile": "owner",
            "POST " + PREFIX + "/builds/{proposal_id}/run": "owner",
            "POST " + PREFIX + "/policies/{proposal_id}/approve": "owner",
            "POST " + PREFIX + "/review/{item_id}/resolve": "owner",
            "POST " + PREFIX + "/resolutions/{proposal_id}/approve": "owner",
            "POST " + PREFIX + "/proposals/{proposal_id}/reject": "owner",
        },
    )
    return router


# What the owner inbox lists and decides, read by core's Trading plugin hooks.
build_router.owner_decision_source = owner_decision_source(build_router, PREFIX)


__all__ = ["CONFLICT_CODES", "CONNECTOR_IDS", "PREFIX", "build_router"]
