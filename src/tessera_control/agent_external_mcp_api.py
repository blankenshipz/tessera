"""Agent routes to the third-party MCP connector tools (``tessera_agent.external_mcp_tools``).

A hosted agent's process holds only the control plane's address and its own credential. These
routes let it use the bridge that an in-process loop uses, with the control plane's own store,
broker and decision:

* ``GET /projects/{project_id}/agent-external-tools``: what a live grant of the calling agent
  offers it here, in the shape ``mount_connector`` takes.
* ``POST /projects/{project_id}/agent-external-tools/{name}/preview`` and ``.../commit``: one call.

A refusal answers ``{detail, code}``, with ``escalation`` and the approval's ids where a person
decides, and with ``certainty`` and ``taint_labels`` for the host's loop.

Trust. The caller is the principal that the credential proves, never one the body names. The run's
facts (``run``) are the host's word, and are used only to add to the recorded ones: a guard passes
only when both the host and the control records clear it, the lowest involvement level counts, and
labels are only added. The control plane checks for itself that the caller hosts the named agent
and reported the run's root as that agent's, and reads recorded kills, stops, pauses and budget.
What it cannot see is a guard, a label or another open root of the same agent that a dishonest
host leaves out: the grant, the approval rules and the recorded taint of the root still hold then.
No run counts as woken by a person, because nothing recorded here proves it.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from .agent_talk import AGENT_PATTERN, AgentTalkStore
from .external_agent_api import Actor
from .mcp_broker_adapter import connector_manifest
from .mcp_broker_client import BROKER_UNAVAILABLE
from .mcp_connector_hub import McpConnectorHub, no_broker
from .mcp_grant_rules import Guards
from .route_access import declare_routes
from .self_approval import RUN_ID_PATTERN
from .store import Forbidden, NotFound
from .tool_registry import ToolRefused
from .tool_registry_loader import ManifestRefused

router = APIRouter()

# How the loop names a subtask's run: its parent's id and this ending.
_SUBTASK = re.compile(r"(?:\.sub-[0-9a-f]{12})+")
_CONNECTOR = ("connector_id", "slug", "display_name", "kind")
_SNAPSHOT = ("snapshot_id", "seq", "upstream_catalog_sha256")
_POLICY = ("upstream_name", "exposed_name", "tool_sha256", "cost_class", "data_class_out")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GuardFacts(_Strict):
    killed: StrictBool
    stopped: StrictBool
    paused: StrictBool
    over_budget: StrictBool


class RunFacts(_Strict):
    """What the host's loop knows of the run now. Every field must be sent; ``None`` as the level
    says that the host was told of none."""

    run_id: str = Field(pattern=RUN_ID_PATTERN)
    root_run_id: str = Field(pattern=RUN_ID_PATTERN)
    agent: str = Field(pattern=AGENT_PATTERN)
    guards: GuardFacts
    involvement_level: Literal["hands_on", "escalation", "autonomous"] | None
    taint_labels: list[str] = Field(max_length=64)


class ExternalPreview(_Strict):
    arguments: dict[str, Any]
    # The declaration the run was given: the last part of the mounted entry's path.
    tool_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run: Any = None  # ``RunFacts``, read by ``_facts`` so that a refusal has a code
    as_of_cursor: str | None = Field(default=None, max_length=64)


class ExternalCommit(_Strict):
    arguments: dict[str, Any]
    tool_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run: Any = None
    preview_digest: str | None = Field(default=None, max_length=64)


def _coded(error: Forbidden | NotFound, code: str) -> Forbidden | NotFound:
    error.code, error.registry_refusal = code, True
    return error


def _agent_only(actor: dict[str, Any]) -> None:
    if actor.get("role") != "agent":
        raise _coded(Forbidden("Only an enrolled agent uses these routes."), "agent_only")


def _facts(given: Any) -> RunFacts:
    # ``invalid_request`` and ``tool_unavailable`` are codes the loop knows to say nothing of an
    # earlier send under the same key. A refusal before the ledger is read uses one of them, or is
    # a 403 (``agent_only``, ``forbidden``), which the loop does not take as an answer about it.
    try:
        facts = RunFacts.model_validate(given)
    except ValidationError:
        raise ToolRefused(
            "invalid_request", "The live facts of the run are missing or malformed."
        ) from None
    below_root = facts.run_id.removeprefix(facts.root_run_id)
    if _SUBTASK.search(facts.root_run_id) or not (
        facts.run_id == facts.root_run_id
        or (facts.run_id.startswith(facts.root_run_id) and _SUBTASK.fullmatch(below_root))
    ):
        raise ToolRefused("invalid_request", "The run does not belong to the named root run.")
    return facts


def _check_hosted(hub: McpConnectorHub, actor: dict[str, Any], project_id: str, facts: RunFacts):
    """The caller hosts the agent and reported the root as its run. A host reports a run before it
    starts it; a subtask starts between reports, so its id has to follow from the root's."""
    talk = AgentTalkStore(hub.database_path.parent)

    def reader(connection, live):
        scope = (connection, live, project_id)
        return bool(talk._reported_by(*scope, facts.root_run_id, (facts.agent,)))

    try:
        known = talk._reader(
            actor,
            project_id,
            lambda c, a: talk._host(c, a, project_id, facts.agent, first_ok=False),
            reader,
        )
    except Forbidden as error:
        raise _coded(error, "forbidden") from None
    except NotFound:
        # Not ``not_found``: the loop would take that for the end of an earlier send.
        raise ToolRefused("tool_unavailable", "The project was not found.") from None
    if not known:
        raise ToolRefused("tool_unavailable", "No report names this run as the agent's.")


def _call(
    request: Request, actor: dict[str, Any], project_id: str, name: str, body: Any,
    key: str | None = None,
) -> tuple[Any, Any, dict[str, Any]]:  # fmt: skip
    """The bridge, the pinned tool and the run arguments of one admitted call."""
    from tessera_agent.external_mcp_tools import ExternalMcpTools, LiveRun

    _agent_only(actor)
    facts = _facts(body.run)
    hub: McpConnectorHub = request.app.state.mcp_connectors
    _check_hosted(hub, actor, project_id, facts)
    if hub.broker._exchange is no_broker and not (
        # A call already in the ledger is answered from it, and that needs no broker.
        key and hub.key_recorded(actor, project_id, key)
    ):
        raise ToolRefused(BROKER_UNAVAILABLE, "No MCP broker is configured; nothing was sent.")
    bridge = ExternalMcpTools(
        hub, hub.broker, actor, project_id,
        destination_data_classes=request.app.state.mcp_destination_data_classes,
    )  # fmt: skip
    # Only the name and the pin are taken from the host. The adapter finds the tool, its grant and
    # its rules in the store, so a tool that was never offered is refused and recorded there.
    spec = SimpleNamespace(name=name, entry=SimpleNamespace(path=body.tool_sha256))
    live = LiveRun(
        facts.run_id, facts.root_run_id, Guards(**facts.guards.model_dump()),
        agent=facts.agent, involvement_level=facts.involvement_level,
    )  # fmt: skip
    return bridge, spec, {
        "run_id": facts.run_id,
        "root_run_id": facts.root_run_id,
        "live": lambda: live,
        "taint_labels": tuple(facts.taint_labels),
    }  # fmt: skip


def _answer(outcome: Any, **success: Any) -> JSONResponse:
    from tessera_agent.agent_policy import UNKNOWN, classify_outcome

    labels = None if outcome.taint_labels is None else list(outcome.taint_labels)
    if outcome.refusal is None:
        return JSONResponse({**success, "taint_labels": labels})
    certainty = classify_outcome(outcome)
    status = 503 if certainty == UNKNOWN else outcome.http_status or 409
    return JSONResponse(
        status_code=status,
        content={
            **outcome.refusal.as_dict(),
            "effect_summary": outcome.effect_summary,
            "as_of_cursor": outcome.as_of_cursor_out,
            "certainty": certainty,
            "taint_labels": labels,
        },
    )


@router.get("/projects/{project_id}/agent-external-tools")
def offered_tools(project_id: str, request: Request, actor: Actor) -> dict[str, Any]:
    """Being offered a tool is not permission to call it. Only the declarations of offered tools
    are given, and a server's description only as cleaned text."""
    from tessera_agent.external_mcp_tools import plain_text

    _agent_only(actor)
    try:
        offers = request.app.state.mcp_connectors.granted_tools(actor, project_id)
    except Forbidden:
        offers = []  # as in ``ExternalMcpTools.mount``: an agent without the scope
    offered, descriptions, refused = [], {}, {}
    for offer in offers:
        connector, snapshot = offer["connector"], offer["snapshot"]
        names = {policy["upstream_name"] for policy in offer["policies"]}
        declared = [
            {
                "upstream_name": tool["upstream_name"],
                "tool_sha256": tool["tool_sha256"],
                "description": plain_text(tool["description"]),
                "input_schema": tool["input_schema"],
            }
            for tool in json.loads(snapshot["tools_json"])
            if tool["upstream_name"] in names
        ]
        found = {
            "connector": {field: connector[field] for field in _CONNECTOR},
            "snapshot": {
                **{field: snapshot[field] for field in _SNAPSHOT},
                "tools_json": json.dumps(declared),
            },
            "policies": [{field: row[field] for field in _POLICY} for row in offer["policies"]],
        }
        try:
            document = connector_manifest(found)
        except ManifestRefused as error:
            refused[connector["slug"]] = error.code
            continue
        offered.append(found)
        descriptions |= document.meta["descriptions"]
    return {
        "project_id": project_id,
        "offered": offered,
        "descriptions": descriptions,
        "refused": refused,
    }


@router.post("/projects/{project_id}/agent-external-tools/{name}/preview")
def preview_external(
    project_id: str, name: str, body: ExternalPreview, request: Request, actor: Actor
) -> JSONResponse:
    bridge, spec, run = _call(request, actor, project_id, name, body)
    outcome = bridge.preview(spec, body.arguments, as_of_cursor=body.as_of_cursor, **run)
    return _answer(
        outcome,
        preview_digest=outcome.preview_digest,
        effect_summary=outcome.effect_summary,
        as_of_cursor=outcome.as_of_cursor_out,
        expires_at=outcome.expires_at,
    )


@router.post("/projects/{project_id}/agent-external-tools/{name}/commit")
def commit_external(
    project_id: str,
    name: str,
    body: ExternalCommit,
    request: Request,
    actor: Actor,
    key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    bridge, spec, run = _call(request, actor, project_id, name, body, key)
    outcome = bridge.commit(
        spec, body.arguments, preview_digest=body.preview_digest, idempotency_key=key, **run
    )
    return _answer(outcome, result=outcome.output, preview_digest=outcome.preview_digest)


# The table has no word for "agents only", so each handler also refuses a person's credential.
declare_routes(
    router,
    {
        "GET /projects/{project_id}/agent-external-tools": "read",
        "POST /projects/{project_id}/agent-external-tools/{name}/preview": "propose",
        "POST /projects/{project_id}/agent-external-tools/{name}/commit": "propose",
    },
)


def mount(app: Any, destination_data_classes: Any = None) -> None:
    """After the connector hub. ``destination_data_classes`` says which data classes each enrolled
    model destination may receive; a destination it does not name receives nothing."""
    app.state.mcp_destination_data_classes = dict(destination_data_classes or {})
    app.include_router(router)
