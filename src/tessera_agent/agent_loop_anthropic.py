"""The agent loop's adapter over ``AnthropicMessagesReasoning`` (ADR 0203, ADR 0256).

This is the only non-fake ``ModelProvider``. It exists so the loop's provider interface is
proven against the real turn machinery, and it is deliberately hard to reach:

* ``build`` refuses before anything else is constructed unless the reasoning admission marker
  (ADR 0163) is present, safe, a *recorded* reference (a bare marker is refused here), unexpired
  and for this project, and unless the model's policy tier is admitted (``model_destinations``).
* The caller must pass the transport; there is no default, so nothing here opens a socket.
* ``step`` refuses ``provider_not_enabled`` unless the provider was built with ``live=True``.
  Only the live-agent supervisor (``agent_supervisor``, ADR 0256) passes it, and only for an
  agent profile that sets ``live_model``, after ``build``'s admission and tier checks; the owner
  CLI (``tessera agent-run``) still runs the fake provider only.

The message translation is pure and testable offline.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_loop import ProviderError, ProviderStep
from .agent_run_log import digest
from .anthropic_messages import AnthropicMessagesReasoning
from .model_destinations import (
    TIER_UNCLASSIFIED,
    DestinationRefused,
    model_tier,
    require_tier_admitted,
)
from .reasoning_admission import MarkerMalformed, parse_marker, read_marker, startup_refusal


class ProviderNotAdmitted(Exception):
    """The adapter may not be constructed; ``code`` says why. Nothing was built or sent."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def check_admission(marker_path: Path, project_id: str, *, now: datetime | None = None) -> dict:
    """The recorded admission reference behind the marker, or ``ProviderNotAdmitted``."""
    status, content = read_marker(Path(marker_path))
    if status == "absent":
        raise ProviderNotAdmitted("not_admitted")
    if status != "read" or content is None:
        raise ProviderNotAdmitted(f"marker_{status}")
    refusal = startup_refusal(content, now=now)
    if refusal is not None:
        raise ProviderNotAdmitted(refusal)
    try:
        marker = parse_marker(content)
    except MarkerMalformed:
        raise ProviderNotAdmitted("admission_marker_malformed") from None
    if marker is None:
        raise ProviderNotAdmitted("admission_unrecorded")
    if marker["project_id"] != project_id:
        raise ProviderNotAdmitted("admission_scope_mismatch")
    return marker


def check_tier(profile: Mapping[str, Any]) -> str:
    model = profile.get("model") if isinstance(profile, Mapping) else None
    model_id = model.get("id") if isinstance(model, Mapping) else None
    if not isinstance(model_id, str):
        raise ProviderNotAdmitted("anthropic_model_invalid")
    tier = model_tier("anthropic", model_id)
    if tier == TIER_UNCLASSIFIED:
        raise ProviderNotAdmitted("unclassified_model_tier")
    try:
        require_tier_admitted(tier, profile.get("fable_approval_id"))
    except DestinationRefused as refused:
        raise ProviderNotAdmitted(str(refused)) from None
    return tier


def to_anthropic_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict]:
    """The loop's neutral conversation as Messages API turns. Tool results (and the run's
    structured context and owner answers) are JSON text: data, never instructions."""
    turns: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            blocks: list[dict] = []
            if message.get("text"):
                blocks.append({"type": "text", "text": message["text"]})
            for call in message.get("tool_calls") or ():
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": dict(call["arguments"]),
                    }
                )
            turns.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            content = message.get("content") or {}
            block = {
                "type": "tool_result",
                "tool_use_id": message["call_id"],
                "content": json.dumps(content, sort_keys=True),
                "is_error": "refusal" in content,
            }
            if turns and turns[-1]["role"] == "user" and turns[-1].get("_tool_results"):
                turns[-1]["content"].append(block)
            else:
                turns.append({"role": "user", "content": [block], "_tool_results": True})
        else:
            content = message.get("content")
            text = content if isinstance(content, str) else json.dumps(content, sort_keys=True)
            turns.append({"role": "user", "content": [{"type": "text", "text": text}]})
    for turn in turns:
        turn.pop("_tool_results", None)
    return turns


def from_anthropic_content(content: Sequence[Mapping[str, Any]]) -> tuple[str | None, tuple]:
    texts, calls = [], []
    for block in content:
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block.get("type") == "tool_use":
            calls.append(
                {"id": block["id"], "name": block["name"], "arguments": dict(block["input"])}
            )
    return ("\n".join(texts) or None), tuple(calls)


class AnthropicLoopProvider:
    synthetic = False
    provider_id = "anthropic"

    def __init__(self, reasoning: AnthropicMessagesReasoning, *, marker: dict, live: bool):
        self.reasoning, self.marker, self.live = reasoning, marker, live
        self.model = reasoning.model_id

    @classmethod
    def build(
        cls,
        profile: dict,
        *,
        admission_marker: Path,
        project_id: str,
        credentials_dir: Path,
        transport: Any,
        live: bool = False,
        now: datetime | None = None,
    ) -> AnthropicLoopProvider:
        marker = check_admission(admission_marker, project_id, now=now)
        check_tier(profile)
        if transport is None:
            raise ProviderNotAdmitted("transport_required")
        reasoning = AnthropicMessagesReasoning(
            profile, credentials_dir=credentials_dir, transport=transport
        )
        return cls(reasoning, marker=marker, live=live)

    def worst_case_cents(self, messages, tools) -> int:
        return int(self.reasoning.limits["max_cost_cents_per_call"])

    def step(self, messages, tools) -> ProviderStep:
        if not self.live:
            raise ProviderError("provider_not_enabled")
        turn = sum(1 for message in messages if message.get("role") == "assistant") + 1
        state = {
            "messages": to_anthropic_messages(messages),
            "tools": [dict(tool) for tool in tools],
            "turn": turn,
        }
        row = {"id": digest(["agent-loop", turn, state["messages"]])[:32]}
        try:
            body, _, _ = self.reasoning._turn(row, state)
        except Exception as error:  # noqa: BLE001 - codes only
            code = getattr(error, "code", None) or "model_call_failed"
            sent = getattr(error, "request_sent", None) is not False
            raise ProviderError(str(code), sent=sent) from None
        usage = self.reasoning._usage(body) or {}
        text, calls = from_anthropic_content(body.get("content") or [])
        return ProviderStep(
            text=text,
            tool_calls=calls,
            usage=usage,
            cost_cents=int(-(-self.reasoning._cents(usage) // 1)) if usage else 0,
            model_call_receipt_id=body.get("id") if isinstance(body.get("id"), str) else None,
        )

    def for_child(self, child_run_id: str, goal: str) -> AnthropicLoopProvider:
        return self
