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

The message translation is pure and testable offline. It also bounds what one call sends: a
large tool result is clipped with a marker, and older turns become a short summary before the
request nears the profile's input limit. The run log keeps every result and turn in full.

When that summary starts depends on this process too: once a call of a conversation has been
counted by the provider, its measured tokens calibrate the offline estimate for the next call.
After a restart the plain estimate is used until a call is counted again. Each step reports the
digest of the request body it sent, so the log shows what a call held without rebuilding it.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_loop import (
    SYSTEM_PROMPT_VERSION,
    SYSTEM_PROMPTS,
    ProviderError,
    ProviderStep,
)
from .agent_run_log import digest
from .anthropic_messages import API_URL, AnthropicMessagesReasoning
from .model_destinations import (
    TIER_UNCLASSIFIED,
    DestinationRefused,
    model_tier,
    require_tier_admitted,
)
from .reasoning_admission import MarkerMalformed, parse_marker, read_marker, startup_refusal

# One tool result, as the model is sent it, is at most this many bytes of JSON.
TOOL_RESULT_BYTES = 16_384
MIN_TOOL_RESULT_BYTES = 1_024
REFUSAL_CODE_CHARS = 64
# The turn records in a summary of older turns, and each free-text field of a record.
SUMMARY_BYTES = 12_288
SUMMARY_FIELD_CHARS = 240
# The owner answers in a summary; beyond it each is cut to an equal share.
SUMMARY_ANSWERS_BYTES = 12_288
# Older turns are summarised above this share of ``max_input_tokens_per_call``.
COMPACT_AT_PERCENT = 75
# Tokens the API adds to a request with tools that are not in its JSON.
REQUEST_OVERHEAD_TOKENS = 1_024
MIN_CALLS_PER_RUN = 2
# Measured tokens per estimated token, as used: at least this (five bytes per token), so that an
# odd count never makes a request look nearly free, and at most this.
MIN_TOKEN_RATIO = 0.3
MAX_TOKEN_RATIO = 4.0
# Conversations whose last measurement is kept; the oldest is dropped (back to the estimate).
MAX_CALIBRATIONS = 64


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


def check_run_budget_ratio(budget_cents_per_run: int, max_cost_cents_per_call: int) -> None:
    """Refuse (``ValueError``) a run budget below two calls at the per-call ceiling: such a run
    could stop after its first model call."""
    for value in (budget_cents_per_run, max_cost_cents_per_call):
        if type(value) is not int or value < 1:
            raise ValueError("run_budget_invalid")
    if budget_cents_per_run < MIN_CALLS_PER_RUN * max_cost_cents_per_call:
        raise ValueError("run_budget_below_two_calls")


def check_answer_affordable(reasoning: AnthropicMessagesReasoning) -> None:
    """Refuse a per-call ceiling that cannot pay for one input token and a full
    ``max_output_tokens_per_call`` answer at the pinned prices: the counted preflight would
    refuse every call. Passing does not show that the prompt and tools fit as well."""
    limits = reasoning.limits
    usage = {
        "input": 1,
        "output": limits["max_output_tokens_per_call"],
        "cache_read": 0,
        "cache_write": 0,
    }
    if reasoning._cents(usage) > limits["max_cost_cents_per_call"]:
        raise ProviderNotAdmitted("call_ceiling_below_full_answer")


# -- the conversation as the model is sent it -------------------------------------------------


def estimate_tokens(value: Any) -> int:
    """An offline token estimate of ``value`` as request JSON. A heuristic meant to err high for
    ordinary JSON, not a guarantee: dense symbols or digits can take more tokens. The counted
    preflight is what enforces the per-call limits."""
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace")
    return -(-len(raw) * 2 // 3)  # 1.5 bytes per token


def _json_size(value: Any) -> int:
    return len(json.dumps(value, sort_keys=True))  # ASCII: one byte per character


def _longest(text: str, build: Callable[[str], dict], limit: int) -> dict:
    """``build`` of the longest start of ``text`` whose JSON is at most ``limit`` bytes (of the
    empty string if none is). Escaping makes the size uneven, so it is searched for."""
    low, high = 0, min(len(text), limit)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_size(build(text[:middle])) <= limit:
            low = middle
        else:
            high = middle - 1
    return build(text[:low])


def clip_tool_content(content: Mapping[str, Any], limit: int = TOOL_RESULT_BYTES) -> dict:
    """A tool result of at most ``limit`` bytes of JSON: whole, or with its output (or refusal)
    replaced by a marker and the start of its JSON text. A clipped refusal keeps its code. The
    marker itself takes a few hundred bytes, so a content smaller than that stays whole. The run
    log keeps the whole result."""
    content = dict(content)
    field = "output" if "output" in content else "refusal"
    if field not in content or _json_size(content) <= limit:
        return content
    text = json.dumps(content[field], sort_keys=True)
    marker = {
        "_truncated": True,
        "_original_bytes": len(text),
        "_note": "truncated; ask for a narrower filter or next page",
    }
    if field == "refusal":
        marker["_note"] = "truncated; the refusal stands"
        if isinstance(content[field], Mapping) and "code" in content[field]:
            marker["code"] = str(content[field]["code"])[:REFUSAL_CODE_CHARS]

    def clipped(shown: str) -> dict:
        return {**content, field: {**marker, "_shown_bytes": len(shown), "excerpt": shown}}

    found = _longest(text, clipped, limit)
    return found if _json_size(found) < _json_size(content) else content


def to_anthropic_messages(
    messages: Sequence[Mapping[str, Any]], *, max_result_bytes: int = TOOL_RESULT_BYTES
) -> list[dict]:
    """The loop's neutral conversation as Messages API turns, strictly alternating. Tool results
    (each clipped to ``max_result_bytes``), the run's structured context and owner answers are
    JSON text: data, never instructions."""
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
            if blocks:  # an answer cut off before any text has no turn of its own
                turns.append({"role": "assistant", "content": blocks})
            continue
        if role == "tool":
            content = clip_tool_content(message.get("content") or {}, max_result_bytes)
            block = {
                "type": "tool_result",
                "tool_use_id": message["call_id"],
                "content": json.dumps(content, sort_keys=True),
                "is_error": "refusal" in content,
            }
        else:
            content = message.get("content")
            text = content if isinstance(content, str) else json.dumps(content, sort_keys=True)
            block = {"type": "text", "text": text}
        if turns and turns[-1]["role"] == "user":
            turns[-1]["content"].append(block)
        else:
            turns.append({"role": "user", "content": [block]})
    return turns


def _excerpt(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return text if len(text) <= SUMMARY_FIELD_CHARS else text[:SUMMARY_FIELD_CHARS] + "..."


def _turn_record(number: int, turn: Sequence[Mapping[str, Any]]) -> dict:
    """One finished turn (an assistant message and its tool results) in a few short fields."""
    record: dict[str, Any] = {"turn": number}
    if turn[0].get("text"):
        record["said"] = _excerpt(turn[0]["text"])
    results = {m["call_id"]: m.get("content") or {} for m in turn if m.get("role") == "tool"}
    calls = []
    for call in turn[0].get("tool_calls") or ():
        found = results.get(call["id"], {})
        row = {"tool": call["name"], "arguments": _excerpt(call["arguments"])}
        if "refusal" in found:
            row |= {"outcome": "refused", "refusal": _excerpt(found["refusal"])}
        else:
            row |= {"outcome": "ok", "result": _excerpt(found.get("output"))}
        calls.append(row)
    if calls:
        record["calls"] = calls
    return record


def _clip_answer(content: Mapping[str, Any], limit: int) -> dict:
    """An owner answer's message of at most ``limit`` bytes of JSON: whole, or cut and marked."""
    answer = content["owner_answer"]
    text = answer["answer"]
    text = text if isinstance(text, str) else json.dumps(text, sort_keys=True)
    marker = {"_truncated": True, "_original_chars": len(text)}

    def cut(shown: str) -> dict:
        return {**content, "owner_answer": {**answer, "answer": shown, **marker}}

    found = _longest(text, cut, limit)
    return found if _json_size(found) < _json_size(content) else dict(content)


def _bounded_answers(answers: Sequence[Mapping[str, Any]]) -> list[dict]:
    """Every owner answer, whole when together they fit ``SUMMARY_ANSWERS_BYTES``; otherwise
    each longer than an equal share is cut and marked ``_truncated``."""
    if sum(map(_json_size, answers)) <= SUMMARY_ANSWERS_BYTES:
        return list(answers)
    share = SUMMARY_ANSWERS_BYTES // len(answers)
    return [a if _json_size(a) <= share else _clip_answer(a, share) for a in answers]


def _summary(turns: Sequence[Sequence[Mapping[str, Any]]]) -> dict:
    """One user message standing for ``turns``: a record per turn, the oldest dropped (and
    counted) beyond ``SUMMARY_BYTES``, and every owner answer (``_bounded_answers``)."""
    records: list[dict] = []
    used = 0
    for number in range(len(turns), 0, -1):
        record = _turn_record(number, turns[number - 1])
        used += len(json.dumps(record))
        if used > SUMMARY_BYTES:
            break
        records.append(record)
    summary: dict[str, Any] = {
        "note": "Older turns, shortened to fit. Read again whatever you need in full.",
        "turns": records[::-1],
    }
    if len(records) < len(turns):
        summary["older_turns_omitted"] = len(turns) - len(records)
    answers = [m["content"] for turn in turns for m in turn if m.get("role") == "user"]
    if answers:
        summary["owner_answers"] = _bounded_answers(answers)
    return {"role": "user", "content": {"earlier_turns": summary, "untrusted": True}}


def fit_messages(messages: Sequence[Mapping[str, Any]], max_tokens: int) -> list[dict]:
    """The conversation as Messages API turns, within ``max_tokens`` (estimated) if possible.

    Whole when it fits. Otherwise the opening context, a summary of the older turns and as many
    recent whole turns as fit. The latest turn is always kept with every ``tool_use`` answered;
    if it alone is too large its results are clipped further. Turns are only ever dropped
    whole, so a ``tool_use`` never loses its ``tool_result``. Pure and deterministic."""
    whole = to_anthropic_messages(messages)
    if estimate_tokens(whole) <= max_tokens:
        return whole
    starts = [i for i, message in enumerate(messages) if message.get("role") == "assistant"]
    if not starts:
        return whole
    head = list(messages[: starts[0]])
    turns = [
        list(messages[start:end])
        for start, end in zip(starts, [*starts[1:], len(messages)], strict=True)
    ]
    sizes = [estimate_tokens(to_anthropic_messages(turn)) for turn in turns]
    head_size = estimate_tokens(to_anthropic_messages(head))
    kept: list[dict] = []
    for first in range(1, len(turns)):
        older = _summary(turns[:first])
        size = head_size + estimate_tokens(to_anthropic_messages([older])) + sum(sizes[first:])
        kept = [*head, older, *(message for turn in turns[first:] for message in turn)]
        if size <= max_tokens:
            return to_anthropic_messages(kept)
    kept = kept or list(messages)
    limit = TOOL_RESULT_BYTES
    while limit > MIN_TOOL_RESULT_BYTES:
        limit //= 2
        whole = to_anthropic_messages(kept, max_result_bytes=limit)
        if estimate_tokens(whole) <= max_tokens:
            break
    return whole  # Still too large: the counted preflight refuses the call.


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


class _SentRequests:
    """The provider's transport, noting the digest of each model request's body as it is sent.
    It offers ``post_stream`` only when the transport does; token counts are not noted."""

    def __init__(self, transport: Any):
        self.transport = transport
        self.last_sha256: str | None = None
        # The last request made, and its HTTP status; None while it has no whole answer.
        self.last_url: str | None = None
        self.last_status: int | None = None
        if callable(getattr(transport, "post_stream", None)):
            self.post_stream = self._post_stream

    def _note(self, url: str, body: Any) -> None:
        self.last_url, self.last_status = url, None
        if url != API_URL:
            return
        try:
            self.last_sha256 = digest(body)
        except (TypeError, ValueError):  # never the reason a request is not sent
            self.last_sha256 = None

    def post_json(self, url, headers, body, **options):
        self._note(url, body)
        found = self.transport.post_json(url, headers, body, **options)
        self.last_status = found[0]
        return found

    def _post_stream(self, url, headers, body, **options):
        self._note(url, body)
        found = self.transport.post_stream(url, headers, body, **options)
        self.last_status = found[0]
        return found


# Refused before a request left: repeating the call changes nothing.
_FINAL_CODES = frozenset({"model_egress_refused", "model_quota_exhausted"})


def provider_error(error: Exception, requests: _SentRequests | None) -> ProviderError:
    """What a failed call means for the run. A rate limit, an overload, a 5xx and a request
    without an answer may be repeated; every other 4xx (bad credentials, an invalid request) is
    final. ``sent`` stays True unless the call is known to be unbilled: refused before sending, a
    4xx, or failed at the free token count."""
    from .remote_reasoning_runtime import RuntimeBlocked

    # A blocked call carries its fixed code as its text; any other exception's text is not shown.
    blocked = str(error) if isinstance(error, RuntimeBlocked) else None
    code = str(getattr(error, "code", None) or blocked or "model_call_failed")
    sent = getattr(error, "request_sent", None) is not False
    url = None if requests is None else requests.last_url
    status = None if requests is None else requests.last_status
    if code == "model_rate_limited":
        retryable = True
    elif url is None or code in _FINAL_CODES:
        retryable = False
    else:
        retryable = status is None or status >= 500
        if url != API_URL or (status is not None and 400 <= status < 500):
            sent = False
    return ProviderError(
        code, sent=sent, retryable=retryable, retry_after=getattr(error, "retry_after", None)
    )


class AnthropicLoopProvider:
    synthetic = False
    provider_id = "anthropic"

    def __init__(
        self,
        reasoning: AnthropicMessagesReasoning,
        *,
        marker: dict,
        live: bool,
        system: str = SYSTEM_PROMPTS[SYSTEM_PROMPT_VERSION],
    ):
        self.reasoning, self.marker, self.live = reasoning, marker, live
        self.model, self.system = reasoning.model_id, system
        # Shared by the copies ``with_system_prompt`` makes: conversation -> (measured tokens
        # per estimated token, messages it covered).
        self._measured: dict[str, tuple[float, int]] = {}
        transport = getattr(reasoning, "transport", None)
        if transport is not None and not isinstance(transport, _SentRequests):
            reasoning.transport = _SentRequests(transport)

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
        budget_cents_per_run: int | None = None,
    ) -> AnthropicLoopProvider:
        """Refuses what ``check_answer_affordable`` does and, given ``budget_cents_per_run``,
        a run budget ``check_run_budget_ratio`` does."""
        marker = check_admission(admission_marker, project_id, now=now)
        check_tier(profile)
        if transport is None:
            raise ProviderNotAdmitted("transport_required")
        reasoning = AnthropicMessagesReasoning(
            profile, credentials_dir=credentials_dir, transport=transport
        )
        check_answer_affordable(reasoning)
        if budget_cents_per_run is not None:
            try:
                check_run_budget_ratio(
                    budget_cents_per_run, reasoning.limits["max_cost_cents_per_call"]
                )
            except ValueError as refused:
                raise ProviderNotAdmitted(str(refused)) from None
        return cls(reasoning, marker=marker, live=live)

    def with_system_prompt(self, system: str) -> AnthropicLoopProvider:
        """This provider sending ``system`` (nothing when empty). The loop picks the text from
        the version the run recorded, so a resumed run keeps its instructions."""
        if system == self.system:
            return self
        found = copy.copy(self)
        found.system = system
        return found

    def _fixed_tokens(self, tools) -> int:
        return REQUEST_OVERHEAD_TOKENS + estimate_tokens([self.system, list(tools)])

    @staticmethod
    def _conversation(messages) -> str:
        """A conversation's identity across its calls: its opening message, which never changes."""
        return digest(list(messages[:1]))

    def _measure(self, messages, estimated: int, counted: Any) -> None:
        """Keep what the provider counted for a request estimated at ``estimated`` tokens."""
        if type(counted) is not int or counted < 1 or estimated < 1:
            return
        ratio = min(max(counted / estimated, MIN_TOKEN_RATIO), MAX_TOKEN_RATIO)
        key = self._conversation(messages)
        self._measured.pop(key, None)
        self._measured[key] = (ratio, len(messages))
        while len(self._measured) > MAX_CALIBRATIONS:
            del self._measured[next(iter(self._measured))]

    def _allowed_tokens(self, messages) -> int:
        """The input tokens one call may use, in ``estimate_tokens``' unit: the compaction share
        of the input limit, and what the per-call cost ceiling leaves after a full answer.

        Once a call of this conversation was counted, the bound is on measured tokens instead.
        Messages added since are taken at their full estimate, and never as less than one whole
        tool result, so new content denser than the counted part still fits. The cost ceiling
        has no slack of its own, so the compaction share applies to it too. A conversation that
        measures fewer tokens than estimated is never compacted earlier than the estimate
        would; one that measures more is."""
        limits, prices = self.reasoning.limits, self.reasoning.prices
        allowed = measurable = limits["max_input_tokens_per_call"] * COMPACT_AT_PERCENT // 100
        if prices["input"] > 0:
            answer = limits["max_output_tokens_per_call"] * prices["output"]
            left = limits["max_cost_cents_per_call"] * 1_000_000 - answer
            affordable = int(left / prices["input"])
            allowed = min(allowed, affordable)
            measurable = min(measurable, affordable * COMPACT_AT_PERCENT // 100)
        if not self._measured:
            return allowed
        found = self._measured.get(self._conversation(messages))
        if found is None:
            return allowed
        ratio, covered = found
        if ratio >= 1:
            return min(allowed, int(measurable / ratio))
        added = estimate_tokens(to_anthropic_messages(messages[covered:]))
        reserve = max(added, -(-TOOL_RESULT_BYTES * 2 // 3))
        return max(allowed, int((measurable - reserve) / ratio))

    def _turns(self, messages, tools) -> list[dict]:
        """The conversation within ``_allowed_tokens``, beside the system prompt and tools."""
        return fit_messages(messages, self._allowed_tokens(messages) - self._fixed_tokens(tools))

    def worst_case_cents(self, messages, tools) -> int:
        """What this call may cost: the request's estimated input tokens and a full answer at
        the pinned prices, at most the per-call ceiling (which the counted preflight enforces
        before anything billable is sent). Offline and deterministic. The ceiling itself when
        no estimate can be made."""
        limits = self.reasoning.limits
        ceiling = int(limits["max_cost_cents_per_call"])
        try:
            tokens = self._fixed_tokens(tools) + estimate_tokens(self._turns(messages, tools))
            usage = {
                "input": tokens,
                "output": limits["max_output_tokens_per_call"],
                "cache_read": 0,
                "cache_write": 0,
            }
            cents = math.ceil(self.reasoning._cents(usage))
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return ceiling
        return min(ceiling, cents)

    def step(self, messages, tools) -> ProviderStep:
        if not self.live:
            raise ProviderError("provider_not_enabled")
        turn = sum(1 for message in messages if message.get("role") == "assistant") + 1
        state = {
            "system": self.system,
            "messages": self._turns(messages, tools),
            "tools": [dict(tool) for tool in tools],
            "turn": turn,
        }
        row = {"id": digest(["agent-loop", turn, state["messages"]])[:32]}
        estimated = self._fixed_tokens(tools) + estimate_tokens(state["messages"])
        requests = getattr(self.reasoning, "transport", None)
        requests = requests if isinstance(requests, _SentRequests) else None
        if requests is not None:
            requests.last_sha256 = requests.last_url = None  # never an earlier call's
        try:
            body, _, counted = self.reasoning._turn(row, state)
        except Exception as error:  # noqa: BLE001 - codes only
            raise provider_error(error, requests) from None
        self._measure(messages, estimated, counted)
        usage = self.reasoning._usage(body) or {}
        text, calls = from_anthropic_content(body.get("content") or [])
        return ProviderStep(
            text=text,
            tool_calls=calls,
            usage=usage,
            cost_cents=int(-(-self.reasoning._cents(usage) // 1)) if usage else 0,
            model_call_receipt_id=body.get("id") if isinstance(body.get("id"), str) else None,
            sent_request_sha256=None if requests is None else requests.last_sha256,
            stop_reason=self.reasoning._stop_reason(body),
        )

    def for_child(self, child_run_id: str, goal: str) -> AnthropicLoopProvider:
        return self
