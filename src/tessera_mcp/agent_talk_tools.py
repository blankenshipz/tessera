"""The owner's talk surface for live agents as MCP tools (``--agent-talk-tools``; ADR 0256).

Thin clients of the owner-only control routes (``tessera_control.agent_talk``). The control API
decides: an agent, worker or loop credential is refused ``owner_route_denied`` before any
handler, so run this as a separate operator server with a person's own credential file. A
message is data for the agent, never a grant; approving an agent's campaign stays the ordinary
approval (``tessera_approve_campaign`` on an approval server, or ``tessera agent approve``).
"""

from __future__ import annotations

import uuid
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .client import ControlClient, ControlError, query_value, segment

TOOLS = (
    "tessera_agents",
    "tessera_agent_status",
    "tessera_agent_say",
    "tessera_agent_answer",
    "tessera_agent_log",
    "tessera_agent_proposals",
    "tessera_agent_proposal",
    "tessera_agent_questions",
    "tessera_agent_pause",
    "tessera_agent_resume",
    "tessera_agent_stop",
)


def _key(prefix: str, given: str | None) -> str:
    return given or f"{prefix}-{uuid.uuid4().hex}"


def register_agent_talk_tools(server: FastMCP, client: ControlClient) -> None:
    read = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
    write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
    )

    def base() -> str:
        return f"/projects/{segment(client.config.project_id)}"

    async def tessera_agents() -> dict[str, Any]:
        """List the project's live agents: state, current run, spend today, open proposals,
        waiting questions and messages not yet read (owner only)."""
        return await client._request("GET", f"{base()}/agents")

    async def tessera_agent_status(agent: str) -> dict[str, Any]:
        """One agent's latest reported status, its pause flag and the project kill flag."""
        return await client._request("GET", f"{base()}/agents/{segment(agent)}")

    async def tessera_agent_say(
        agent: str, text: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Send the agent a message (data, never a grant); it wakes the agent. Its reply is a
        note in tessera_agent_log and the last_reply of tessera_agent_status."""
        return await client._request(
            "POST",
            f"{base()}/agents/{segment(agent)}/messages",
            body={"text": text},
            key=_key("agent-say", idempotency_key),
        )

    async def tessera_agent_answer(
        run_id: str, question_id: str, answer: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Answer an agent's open question (see tessera_agent_questions). Data, never a grant."""
        return await client._request(
            "POST",
            f"{base()}/agent-runs/{segment(run_id)}/questions/{segment(question_id)}/answer",
            body={"answer": answer},
            key=_key("agent-answer", idempotency_key),
        )

    async def tessera_agent_log(
        agent: str, after: int = 0, run_id: str | None = None
    ) -> dict[str, Any]:
        """The agent's reasoning summary per step (model text, tool calls, refusals, guard
        trips, costs) after a cursor; pass next_after back to follow it."""
        if type(after) is not int or after < 0:
            raise ControlError("after must be a non-negative integer")
        query = f"?after={after}" + (f"&run_id={query_value(run_id)}" if run_id else "")
        return await client._request("GET", f"{base()}/agents/{segment(agent)}/log{query}")

    async def tessera_agent_proposals(
        agent: str | None = None, state: str | None = None
    ) -> dict[str, Any]:
        """The agents' experiment proposals as last reported (optionally one agent / state)."""
        query = "&".join(
            f"{name}={query_value(value)}"
            for name, value in (("agent", agent), ("state", state))
            if value
        )
        return await client._request(
            "GET", f"{base()}/agent-experiment-proposals" + (f"?{query}" if query else "")
        )

    async def tessera_agent_proposal(proposal_id: str) -> dict[str, Any]:
        """One proposal: hypothesis, stages, digests, estimated cost and GPU hours, data
        scopes, state, campaign id and approval route."""
        return await client._request(
            "GET", f"{base()}/agent-experiment-proposals/{segment(proposal_id)}"
        )

    async def tessera_agent_questions() -> dict[str, Any]:
        """Open questions the agents asked the owner (run id, question id, text, options)."""
        return await client._request("GET", f"{base()}/agent-questions")

    def control(verb: str):
        async def tool(agent: str, reason: str, idempotency_key: str | None = None):
            return await client._request(
                "POST",
                f"{base()}/agents/{segment(agent)}/{verb}",
                body={"reason": reason},
                key=_key(f"agent-{verb}", idempotency_key),
            )

        return tool

    async def tessera_agent_pause(
        agent: str, reason: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Pause the agent: no new run and no resume until tessera_agent_resume."""
        return await control("pause")(agent, reason, idempotency_key)

    async def tessera_agent_resume(
        agent: str, reason: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Lift the agent's pause."""
        return await control("resume")(agent, reason, idempotency_key)

    async def tessera_agent_stop(
        agent: str, reason: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Stop the agent's open runs (each observes it at its next guard check)."""
        return await control("stop")(agent, reason, idempotency_key)

    for tool in (
        tessera_agents,
        tessera_agent_status,
        tessera_agent_log,
        tessera_agent_proposals,
        tessera_agent_proposal,
        tessera_agent_questions,
    ):
        server.tool(annotations=read)(tool)
    for tool in (
        tessera_agent_say,
        tessera_agent_answer,
        tessera_agent_pause,
        tessera_agent_resume,
        tessera_agent_stop,
    ):
        server.tool(annotations=write)(tool)
