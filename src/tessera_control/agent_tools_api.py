"""Registry-wrapped agent tool routes (ADR 0201).

* ``POST /agent-tools/toolset``: the run toolset for an allowlist and its ``catalog_digest``;
  with ``pinned_digest`` it refuses a catalog that changed (``catalog_digest_mismatch``).
* ``POST /projects/{project_id}/agent-tools/{name}/read``: a cursor-served read; the answer
  echoes the cursor it was served at, or refuses ``cursor_unavailable``. A module read mounted
  as a registry handler is served here too: one that does not serve cursors is admitted with a
  ``cursor_unsupported`` warning, and one that echoes its cursor only in the
  ``X-Tessera-Cursor`` response header counts the same as a body echo.
* ``POST /projects/{project_id}/agent-tools/{name}/preview`` and ``.../commit``: the
  preview/commit contract for mutating tools (``agent_tool_preview``).

Every refusal body is ``{detail, code}`` (plus ``escalation: true`` for an escalation code such
as ``self_approval``). Answers carry the entry's ``data_class_out`` and any ``warnings``. The
routes call the same store functions as the ordinary routes, with the authenticated principal;
they add checks and never remove one.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .agent_tool_cursor import campaign_resources, read_at_cursor, research_resources
from .agent_tool_preview import (
    CallContext,
    PreviewAdapter,
    SubmitCampaignAdapter,
    WriteNoteAdapter,
    commit,
    preview,
)
from .approval_delegations import delegation_state, parse_terms
from .external_agent_api import Actor
from .route_access import declare_routes
from .self_approval import RUN_ID_PATTERN, RUN_ROOT_HEADER
from .store import StoreError, _connect
from .tool_registry import (
    CURSOR_UNSUPPORTED,
    DelegationPin,
    ReadReply,
    ReadRequest,
    Refusal,
    RunToolset,
    ToolRefused,
    ToolRegistry,
    echoed_cursor,
    platform_registry,
)

router = APIRouter()

_NAME = r"^[a-z][a-z0-9_.]{2,127}$"
_RUN_ID = re.compile(RUN_ID_PATTERN)


class ToolsetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: list[Annotated[str, Field(pattern=_NAME)]] = Field(max_length=256)
    pinned_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Pin the run to an owner delegation: decide_delegated entries are offered only when the
    # delegation is verified here (visible to the caller, active, unexpired, in the project).
    delegation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    project_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


class ToolRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = Field(default_factory=dict)
    as_of_cursor: str | None = Field(default=None, max_length=64)


class ToolPreview(ToolRead):
    run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


class ToolCommit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = Field(default_factory=dict)
    preview_digest: str | None = Field(default=None, max_length=64)
    run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


def registry(request: Request) -> ToolRegistry:
    """The served registry, built once per app from its own routes."""
    state = request.app.state
    found = getattr(state, "tool_registry", None)
    if found is None:
        found = platform_registry(request.app)
        if getattr(state, "agent_note_sink", None) is not None:
            found.register_handler(WriteNoteAdapter.name, state.agent_note_sink)
        state.tool_registry = found
    return found


def mount_note_sink(app: Any, sink: Any) -> None:
    """Mount the loop runtime's note store: ``write_note`` becomes available and previewable."""
    app.state.agent_note_sink = sink
    found = getattr(app.state, "tool_registry", None)
    if found is not None:
        found.register_handler(WriteNoteAdapter.name, sink)


Registry = Annotated[ToolRegistry, Depends(registry)]


def _database(request: Request) -> Any:
    return request.app.state.store.database_path


def _guarded(registry: ToolRegistry, name: str, *, read: bool = False, mutating: bool = False):
    spec = registry.spec(name)
    if spec.entry.permission == "owner" or not spec.entry.loop_callable:
        raise ToolRefused("tool_not_allowed", "That tool is not an agent tool.")
    if not spec.entry.available:
        raise ToolRefused("tool_unavailable", "That tool has no mounted handler.")
    if read and (spec.entry.permission != "read" or spec.entry.mutates):
        raise ToolRefused("invalid_request", "That tool is not a read.")
    if mutating and not spec.entry.preview_commit:
        raise ToolRefused("invalid_request", "That tool does not follow preview/commit.")
    return spec


def _relay(error: StoreError) -> StoreError:
    """The underlying refusal itself (same status, same detail) with a stable ``code`` added."""
    from .agent_tool_preview import refusal_from_error

    if not getattr(error, "code", None):
        error.code = refusal_from_error(error).code
    error.registry_refusal = True
    return error


def _delegation_pin(
    request: Request, actor: dict[str, Any], delegation_id: str, project_id: str | None
) -> DelegationPin | None:
    """The delegation as a run pin when the control plane can vouch for it now: visible to the
    caller (its organization and project scope), active, unexpired, with readable terms and in
    the run's project. Anything else is no pin (the decide_delegated entries stay absent)."""
    commands = request.app.state.approval_delegations
    connection = _connect(_database(request))
    try:
        live = commands._reader(connection, actor)
        try:
            row = commands._visible(connection, live, delegation_id)
            if delegation_state(row, datetime.now(UTC)) != "active":
                return None
            parse_terms(row)
        except (StoreError, ValueError, TypeError):
            return None
        if project_id is not None and row["project_id"] != project_id:
            return None
        return DelegationPin(row["id"], row["project_id"], row["expires_at"])
    finally:
        connection.close()


@router.post("/agent-tools/toolset")
def toolset(
    body: ToolsetRequest, request: Request, actor: Actor, registry: Registry
) -> dict[str, Any]:
    pin = None
    if body.delegation_id is not None:
        pin = _delegation_pin(request, actor, body.delegation_id, body.project_id)
    built = RunToolset.build(registry, body.names, pinned_digest=body.pinned_digest, delegation=pin)
    pinned = {} if body.delegation_id is None else {"delegation": pin and pin.as_dict()}
    return {
        **pinned,
        "catalog_digest": built.catalog_digest,
        "names": sorted(built.names),
        "tools": [built.specs[name].entry.model_dump(mode="json") for name in sorted(built.names)],
        "warnings": {
            name: [warning.as_dict() for warning in found] for name, found in built.warnings.items()
        },
    }


# Reads the control plane serves from its own store, with clock-covered resources.
_STORE_READS = frozenset(
    {"tessera_get_campaign", "tessera_experiment_results", "tessera_program_results"}
)


def _reader(request: Request, actor: dict[str, Any], project_id: str, name: str, args: dict):
    """The store read and the resources its content depends on, for each cursor-served tool."""
    state = request.app.state
    try:
        if name == "tessera_get_campaign":
            campaign_id = str(args["campaign_id"])

            def read_campaign() -> Any:
                found = state.campaigns.get_campaign(actor, campaign_id)
                if found.get("project_id") != project_id:
                    raise ToolRefused("not_found", "Campaign was not found.")
                return found

            return campaign_resources(campaign_id, project_id), read_campaign
        if name == "tessera_experiment_results":
            experiment_id = str(args["experiment_id"])
            return research_resources(project_id), lambda: state.agent_results.experiment_summary(
                actor, project_id, experiment_id
            )
        if name == "tessera_program_results":
            study_id = str(args["study_id"])
            return research_resources(project_id), lambda: state.agent_results.program_summary(
                actor, project_id, study_id
            )
    except KeyError as missing:
        raise ToolRefused("invalid_request", f"Missing argument: {missing.args[0]}.") from None
    # Declared as a cursor read but served by a module whose routes are not mounted here.
    raise ToolRefused("tool_unavailable", "That cursor read is not served by this control plane.")


@router.post("/projects/{project_id}/agent-tools/{name}/read")
def read_tool(
    project_id: str,
    name: str,
    body: ToolRead,
    request: Request,
    actor: Actor,
    registry: Registry,
) -> dict[str, Any]:
    spec = _guarded(registry, name, read=True)
    handler = registry.handler(name)
    if name not in _STORE_READS and handler is not None:
        return _module_read(spec, handler, actor, project_id, body)
    if spec.entry.as_of_cursor == "none":
        raise ToolRefused("invalid_request", "That tool does not serve as_of_cursor reads.")
    resources, read = _reader(request, actor, project_id, name, body.arguments)
    database = _database(request)
    try:
        answer = read_at_cursor(
            lambda: _connect(database),
            resources,
            read,
            body.as_of_cursor,
            org_id=actor["org_id"],
        )
    except ToolRefused:
        raise
    except StoreError as error:
        raise _relay(error) from None
    return {**answer, "warnings": [], "data_class_out": spec.entry.data_class_out}


def _module_read(spec: Any, handler: Any, actor: dict[str, Any], project_id: str, body: ToolRead):
    """A read a module mounted on the registry. The handler gets the authenticated principal
    and returns a body (or a ``ReadReply`` with headers); the body is passed on unchanged."""
    entry = spec.entry
    supports = entry.as_of_cursor != "none"
    if not isinstance(body.arguments, dict):
        raise ToolRefused("invalid_request", "Tool arguments must be a JSON object.")
    call = ReadRequest(
        actor, project_id, dict(body.arguments), body.as_of_cursor if supports else None
    )
    try:
        reply = handler(call)
    except ToolRefused:
        raise
    except StoreError as error:
        raise _relay(error) from None
    if not isinstance(reply, ReadReply):
        reply = ReadReply(reply)
    warnings: list[Refusal] = []
    echo: str | None = None
    if not supports:
        detail = f"{entry.name} does not serve as_of_cursor reads; the answer is current."
        if body.as_of_cursor is not None:
            detail += " The requested cursor was not applied."
        warnings.append(Refusal(CURSOR_UNSUPPORTED, detail))
    else:
        echo = echoed_cursor(reply)
        if body.as_of_cursor is not None and echo is None and entry.as_of_cursor == "accepts":
            echo = body.as_of_cursor  # the entry declares it applies a cursor it does not echo
        if body.as_of_cursor is not None and echo != body.as_of_cursor:
            raise ToolRefused(
                "cursor_unavailable", "The read was not served at the requested cursor."
            )
        if echo is None:
            warnings.append(
                Refusal(
                    CURSOR_UNSUPPORTED, f"{entry.name} echoed no cursor; the answer is current."
                )
            )
    return {
        "output": reply.body,
        "as_of_cursor": echo,
        "warnings": [warning.as_dict() for warning in warnings],
        "data_class_out": entry.data_class_out,
    }


def _is_adapter(found: Any) -> bool:
    return all(callable(getattr(found, part, None)) for part in ("evaluate", "commit"))


def _adapter(request: Request, name: str, registry: ToolRegistry | None = None) -> PreviewAdapter:
    state = request.app.state
    mounted = None if registry is None else registry.handler(name)
    if name not in (SubmitCampaignAdapter.name, WriteNoteAdapter.name) and _is_adapter(mounted):
        # A module's preview/commit adapter for an entry it declares ``preview_commit: true``.
        if callable(getattr(mounted, "already_committed", None)):
            return mounted
    if name == SubmitCampaignAdapter.name:
        return SubmitCampaignAdapter(state.campaigns)
    if name == WriteNoteAdapter.name:
        sink = getattr(state, "agent_note_sink", None)
        if sink is not None:
            return WriteNoteAdapter(sink)
    raise ToolRefused("tool_unavailable", "That tool's preview/commit handler is not mounted.")


def _context(
    request: Request,
    actor: dict[str, Any],
    project_id: str,
    run_id: str | None,
    root_run_id: str | None = None,
):
    if root_run_id is not None and (run_id is None or not _RUN_ID.fullmatch(root_run_id)):
        raise ToolRefused("invalid_request", "A run root needs a run id and a valid run root.")
    return CallContext(actor, project_id, _database(request), run_id, root_run_id=root_run_id)


@router.post("/projects/{project_id}/agent-tools/{name}/preview")
def preview_tool(
    project_id: str,
    name: str,
    body: ToolPreview,
    request: Request,
    actor: Actor,
    registry: Registry,
    root_run_id: Annotated[str | None, Header(alias=RUN_ROOT_HEADER)] = None,
) -> dict[str, Any]:
    spec = _guarded(registry, name, mutating=True)
    adapter = _adapter(request, name, registry)
    try:
        answer = preview(
            adapter,
            # A preview without a run id never needed a root, so a lone header is not an error.
            _context(request, actor, project_id, body.run_id, root_run_id if body.run_id else None),
            body.arguments,
            body.as_of_cursor,
        )
    except ToolRefused:
        raise
    except StoreError as error:
        raise _relay(error) from None
    return {**answer, "data_class_out": spec.entry.data_class_out}


@router.post("/projects/{project_id}/agent-tools/{name}/commit")
def commit_tool(
    project_id: str,
    name: str,
    body: ToolCommit,
    request: Request,
    actor: Actor,
    registry: Registry,
    key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    root_run_id: Annotated[str | None, Header(alias=RUN_ROOT_HEADER)] = None,
) -> JSONResponse:
    spec = _guarded(registry, name, mutating=True)
    adapter = _adapter(request, name, registry)
    try:
        done = commit(
            adapter,
            # The loop's run-tree root is recorded on what the commit creates (self_approval).
            _context(request, actor, project_id, body.run_id, root_run_id),
            body.arguments,
            body.preview_digest,
            key,
        )
    except ToolRefused:
        raise
    except StoreError as error:
        raise _relay(error) from None
    return JSONResponse(
        status_code=done["status"], content={**done, "data_class_out": spec.entry.data_class_out}
    )


# Route access (ADR 0202). The registry routes are for agents: each one checks the tool entry
# itself (``_guarded`` refuses owner-only and non-loop-callable tools), so none is owner-only.
declare_routes(
    router,
    {
        # Builds the toolset view for an allowlist; writes nothing.
        "POST /agent-tools/toolset": "read",
        # A cursor-served read of a read-permission tool; writes nothing.
        "POST /projects/{project_id}/agent-tools/{name}/read": "read",
        # Preview and commit of a preview/commit tool; the tool entry's own permission
        # (propose at most, never owner) and the store's checks decide what is admitted.
        "POST /projects/{project_id}/agent-tools/{name}/preview": "propose",
        "POST /projects/{project_id}/agent-tools/{name}/commit": "propose",
    },
)
