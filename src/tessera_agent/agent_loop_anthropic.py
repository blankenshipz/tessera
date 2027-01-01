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

When that is not enough the request is cut further, in stages: old tool results become digests
that name the logged output, then only the start-up brief, the latest handoff and recent turns are
kept. A request the provider's own token count still refuses ends as ``context_exhausted``.

A run that opens with a start-up brief is sent with prompt cache markers after its tools, its
system text and its opening message, which stay the same for the whole run.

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

from tessera_control.tool_refusals import refusal_payload

from .agent_loop import (
    CONTEXT_EXHAUSTED,
    SYSTEM_PROMPT_VERSION,
    SYSTEM_PROMPTS,
    ProviderError,
    ProviderStep,
)
from .agent_run_log import digest, output_id
from .anthropic_messages import API_URL, COUNT_URL, AnthropicMessagesReasoning
from .model_destinations import (
    TIER_UNCLASSIFIED,
    DestinationRefused,
    model_tier,
    require_tier_admitted,
)
from .reasoning_admission import MarkerMalformed, parse_marker, read_marker, startup_refusal
from .run_handoff import HANDOFF_BODY_BYTES, NOTE_TOOL, latest_handoff_text

# One tool result, as the model is sent it, is at most this many bytes of JSON.
TOOL_RESULT_BYTES = 16_384
MIN_TOOL_RESULT_BYTES = 1_024
REFUSAL_CODE_CHARS = 64
# The turn records in a summary of older turns, and each free-text field of a record.
SUMMARY_BYTES = 12_288
SUMMARY_FIELD_CHARS = 240
# The one text sent with every refusal; its ``next_step`` says what to do.
REFUSED_DETAIL = "The call was refused."
# The owner answers in a summary; beyond it each is cut to an equal share.
SUMMARY_ANSWERS_BYTES = 12_288
# Older turns are summarised above this share of ``max_input_tokens_per_call``.
COMPACT_AT_PERCENT = 75
# The model is asked once to save its findings above this share: below the one above, so that it
# is asked before anything is shortened.
REMIND_AT_PERCENT = 65
# Room kept for new content once a call was counted, as a share of the input limit.
RESERVE_PERCENT = 5
# The tool that pages through a logged output, and how much of one its digest shows.
OUTPUT_TOOL = "read_run_output"
DIGEST_EXCERPT_CHARS = 120
# How a conversation is fitted: summarised; old results as digests as well; brief, handoff and
# recent turns only.
STAGE_SUMMARY, STAGE_DIGESTS, STAGE_BRIEF = range(3)
CACHE_CONTROL = {"type": "ephemeral"}
# What the opening message keeps in the last stage.
_OPENING_KEPT = ("goal", "startup_brief", "startup_brief_unavailable")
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


def _advised(content: Mapping[str, Any]) -> dict:
    """A tool result as the model is sent it: a refusal is only its code and fixed words.

    The logged ``detail`` may be the control plane's text, which could hold private data or
    instructions, and the row does not say who wrote it: no logged detail is sent. The run log
    itself is not changed (its rows are hashed and replayed). It keeps no HTTP status, so
    ``status`` is null."""
    if "refusal" not in content:
        return dict(content)
    refusal = content["refusal"]
    code = refusal.get("code") if isinstance(refusal, Mapping) else None
    return {**content, "refusal": {"detail": REFUSED_DETAIL, **refusal_payload(code)}}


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
            content = clip_tool_content(_advised(message.get("content") or {}), max_result_bytes)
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
            given = _advised(found)["refusal"]
            shown = {"code": given["code"], "next_step": given["next_step"]}
            row |= {"outcome": "refused", "refusal": _excerpt(shown)}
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


def _owner_answers(turns: Sequence[Sequence[Mapping[str, Any]]]) -> list[Mapping[str, Any]]:
    """The owner's answers in ``turns``. The loop's own reminders are user messages as well."""
    found = [m.get("content") for turn in turns for m in turn if m.get("role") == "user"]
    return [each for each in found if isinstance(each, Mapping) and "owner_answer" in each]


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
    answers = _owner_answers(turns)
    if answers:
        summary["owner_answers"] = _bounded_answers(answers)
    return {"role": "user", "content": {"earlier_turns": summary, "untrusted": True}}


def _split(messages: Sequence[Mapping[str, Any]]) -> tuple[list, list[list]]:
    """The opening messages, and the turns: an assistant message with what followed it."""
    starts = [i for i, message in enumerate(messages) if message.get("role") == "assistant"]
    if not starts:
        return list(messages), []
    ends = [*starts[1:], len(messages)]
    turns = [list(messages[a:b]) for a, b in zip(starts, ends, strict=True)]
    return list(messages[: starts[0]]), turns


def digest_tool_result(content: Mapping[str, Any], *, readable: bool = True) -> dict:
    """A tool result with its output replaced by a digest that names the logged output; as it is
    when that would not be shorter, or for a refusal. ``readable``: whether the run has the tool
    that reads the output again; without it the digest does not send the model to it."""
    if "output" not in content:
        return dict(content)
    output = content["output"]
    sha = digest(output)
    text = output if isinstance(output, str) else json.dumps(output, sort_keys=True)
    marker = {
        "_replaced_by_digest": True,
        "output_id": output_id(sha),
        "sha256": sha,
        "bytes": len(json.dumps(output, ensure_ascii=False).encode("utf-8", "replace")),
        "excerpt": text[:DIGEST_EXCERPT_CHARS],
        "note": (
            f"Left out to save room. Read it in pages with {OUTPUT_TOOL} and this output_id."
            if readable
            else "Left out to save room. Ask for a narrower result if you need it again."
        ),
    }
    found = {**content, "output": marker}
    return found if _json_size(found) < _json_size(content) else dict(content)


def digest_old_results(
    messages: Sequence[Mapping[str, Any]], *, keep_turns: int = 1, readable: bool = True
) -> list[dict]:
    """The conversation with the tool results before its last ``keep_turns`` turns as digests."""
    head, turns = _split(messages)
    old = len(turns) - keep_turns
    found = [dict(message) for message in head]
    for number, turn in enumerate(turns):
        for message in turn:
            message = dict(message)
            if number < old and message.get("role") == "tool":
                content = message.get("content") or {}
                message["content"] = digest_tool_result(content, readable=readable)
            found.append(message)
    return found


def _latest_handoff(messages: Sequence[Mapping[str, Any]]) -> str | None:
    """The newest handoff the brief does not hold: one this run wrote as a note; without a brief,
    one among the notes it opened with."""
    texts = [
        call["arguments"].get("text")
        for message in messages
        for call in message.get("tool_calls") or ()
        if call["name"] == NOTE_TOOL
    ]
    opening = messages[0].get("content") if messages else None
    if isinstance(opening, Mapping) and "startup_brief" not in opening:
        notes = [n.get("text") for n in opening.get("notes") or () if isinstance(n, Mapping)]
        texts = [*notes, *texts]
    found = latest_handoff_text(reversed(texts))
    return None if found is None else found[:HANDOFF_BODY_BYTES]


def brief_and_recent(
    messages: Sequence[Mapping[str, Any]], max_tokens: int, *, readable: bool = True
) -> list[dict]:
    """The goal and start-up brief, the latest handoff and as many recent turns as fit, as
    Messages API turns. Older turns are gone but for the owner's answers, which are instructions
    and are read nowhere else. Tool results before the latest turn are digests; the latest turn's
    become digests too when it does not fit otherwise."""
    head, turns = _split(messages)
    opening = head[0].get("content") if head else None
    if isinstance(opening, Mapping):
        kept = {name: opening[name] for name in _OPENING_KEPT if name in opening}
        left_out = sorted(set(opening) - set(kept))
        if left_out:
            kept["left_out_to_save_room"] = left_out
        head = [{**head[0], "content": kept}, *head[1:]]
    if not turns:
        return to_anthropic_messages(head)
    handoff = _latest_handoff(messages)
    built: list[dict] = []
    for keep_whole in (1, 0):
        recent = digest_old_results(messages, keep_turns=keep_whole, readable=readable)
        _, shortened = _split(recent)
        for first in range(len(turns)):
            note: dict[str, Any] = {
                "note": "Older turns were left out to save room. The run log keeps them.",
                "older_turns_left_out": first,
            }
            if handoff is not None:
                note["latest_handoff"] = handoff
            answers = _owner_answers(turns[:first])
            if answers:
                note["owner_answers"] = _bounded_answers(answers)
            recovery = {"role": "user", "content": {"context_recovery": note, "untrusted": True}}
            tail = [message for turn in shortened[first:] for message in turn]
            built = to_anthropic_messages([*head, recovery, *tail])
            if estimate_tokens(built) <= max_tokens:
                return built
    return to_anthropic_messages([*head, recovery, *tail], max_result_bytes=MIN_TOOL_RESULT_BYTES)


def fit_in_stages(
    messages: Sequence[Mapping[str, Any]],
    max_tokens: int,
    *,
    first: int = STAGE_SUMMARY,
    readable: bool = True,
) -> tuple[list[dict], int]:
    """The conversation as turns within ``max_tokens`` (estimated), and the stage that gave them:
    the first from ``first`` on that fits, else the last."""
    if first <= STAGE_SUMMARY:
        turns = fit_messages(messages, max_tokens)
        if estimate_tokens(turns) <= max_tokens:
            return turns, STAGE_SUMMARY
    if first <= STAGE_DIGESTS:
        for keep_turns in (1, 0):
            shorter = digest_old_results(messages, keep_turns=keep_turns, readable=readable)
            turns = fit_messages(shorter, max_tokens)
            if estimate_tokens(turns) <= max_tokens:
                return turns, STAGE_DIGESTS
    return brief_and_recent(messages, max_tokens, readable=readable), STAGE_BRIEF


def fit_messages(messages: Sequence[Mapping[str, Any]], max_tokens: int) -> list[dict]:
    """The conversation as Messages API turns, within ``max_tokens`` (estimated) if possible.

    Whole when it fits. Otherwise the opening context, a summary of the older turns and as many
    recent whole turns as fit. The latest turn is always kept with every ``tool_use`` answered;
    if it alone is too large its results are clipped further. Turns are only ever dropped
    whole, so a ``tool_use`` never loses its ``tool_result``. Pure and deterministic."""
    whole = to_anthropic_messages(messages)
    if estimate_tokens(whole) <= max_tokens:
        return whole
    head, turns = _split(messages)
    if not turns:
        return whole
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
    return whole  # Still too large: ``fit_in_stages`` goes on from here.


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
        # The input tokens the provider counted for the last request it was asked to count.
        self.last_counted: int | None = None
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
        if url == COUNT_URL:
            counted = found[2].get("input_tokens") if isinstance(found[2], Mapping) else None
            self.last_counted = counted if type(counted) is int and found[0] == 200 else None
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

    @staticmethod
    def _caches(messages) -> bool:
        """Whether the run's requests carry cache markers: it opened with a start-up brief, so a
        host runs it for several calls. A single short call would only pay the write price."""
        opening = messages[0].get("content") if messages else None
        return isinstance(opening, Mapping) and bool({*_OPENING_KEPT[1:]} & set(opening))

    def _write_surcharge(self) -> float:
        prices = self.reasoning.prices
        return max(prices["cache_write"] - prices["input"], 0)

    def _cached_tokens(self, messages, tools) -> int:
        """The estimated tokens the cache markers cover: tools, system text, opening message."""
        if not self._caches(messages):
            return 0
        return self._fixed_tokens(tools) + estimate_tokens(to_anthropic_messages(messages[:1]))

    def _marked(self, messages, turns, tools) -> dict[str, Any]:
        """``system``, ``messages`` and ``tools`` of the request. The markers sit at the ends of
        the parts that never change during the run, in the order the provider reads them, so each
        call reads what the first one wrote. Nothing given is changed."""
        tools, system = [dict(tool) for tool in tools], self.system
        if not self._caches(messages):
            return {"system": system, "messages": turns, "tools": tools}
        if tools:
            tools[-1]["cache_control"] = dict(CACHE_CONTROL)
        if system:
            system = [{"type": "text", "text": system, "cache_control": dict(CACHE_CONTROL)}]
        blocks = list(turns[0]["content"])
        blocks[0] = {**blocks[0], "cache_control": dict(CACHE_CONTROL)}
        turns = [{**turns[0], "content": blocks}, *turns[1:]]
        return {"system": system, "messages": turns, "tools": tools}

    def near_input_limit(self, messages, tools) -> bool:
        """Whether the whole conversation takes ``REMIND_AT_PERCENT`` of ``_input_limit``: in the
        provider's own tokens once a call of it was counted, else as estimated. Compaction starts
        at a larger share of the same size, so this is always reached first."""
        used = self._fixed_tokens(tools) + estimate_tokens(to_anthropic_messages(messages))
        found = self._measured.get(self._conversation(messages))
        if found is not None:
            used = used * found[0] + self._density_margin(messages, found)
        return used * 100 >= self._input_limit(messages, tools) * REMIND_AT_PERCENT

    def _input_limit(self, messages, tools) -> int:
        """The input tokens one call may use: the configured limit, or fewer when the per-call
        cost ceiling leaves less after a full answer."""
        limits, prices = self.reasoning.limits, self.reasoning.prices
        limit = limits["max_input_tokens_per_call"]
        if prices["input"] <= 0:
            return limit
        cache_write = self._cached_tokens(messages, tools) * self._write_surcharge()
        answer = limits["max_output_tokens_per_call"] * prices["output"]
        left = limits["max_cost_cents_per_call"] * 1_000_000 - answer - cache_write
        return min(limit, int(left / prices["input"]))

    @staticmethod
    def _density_margin(messages, found: tuple[float, int]) -> int:
        """What the messages added since the count ``found`` may take beyond its ratio: they were
        not counted, so they are taken at their full estimate."""
        ratio, covered = found
        if ratio >= 1:
            return 0
        added = estimate_tokens(to_anthropic_messages(messages[covered:]))
        return math.ceil(added * (1 - ratio))

    def _allowed_tokens(self, messages, tools=()) -> int:
        """The input tokens one call may use before older turns are shortened, in
        ``estimate_tokens``' unit: the compaction share of the input limit, and at most what the
        per-call cost ceiling leaves after a full answer.

        Once a call of this conversation was counted, the bound is on measured tokens instead.
        Messages added since are taken at their full estimate, and ``RESERVE_PERCENT`` of the
        limit is kept at the least. The cost ceiling has no slack of its own, so the compaction
        share applies to it too. A conversation that measures fewer tokens than estimated is
        never compacted earlier than the estimate would; one that measures more is."""
        limit = self._input_limit(messages, tools)
        share = self.reasoning.limits["max_input_tokens_per_call"] * COMPACT_AT_PERCENT // 100
        allowed = min(share, limit)
        found = self._measured.get(self._conversation(messages)) if self._measured else None
        if found is None:
            return allowed
        ratio, measurable = found[0], limit * COMPACT_AT_PERCENT // 100
        if ratio >= 1:
            return min(allowed, int(measurable / ratio))
        reserve = max(self._density_margin(messages, found), limit * RESERVE_PERCENT // 100)
        return max(allowed, int((measurable - reserve) / ratio))

    def _turns(self, messages, tools) -> list[dict]:
        """The conversation within ``_allowed_tokens``, beside the system prompt and tools."""
        return self._fitted(messages, tools)[0]

    def _fitted(self, messages, tools, first: int = STAGE_SUMMARY) -> tuple[list[dict], int]:
        room = self._allowed_tokens(messages, tools) - self._fixed_tokens(tools)
        readable = any(tool.get("name") == OUTPUT_TOOL for tool in tools)
        return fit_in_stages(messages, room, first=first, readable=readable)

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
            surcharge = min(self._cached_tokens(messages, tools), tokens) * self._write_surcharge()
            cents = math.ceil(self.reasoning._cents(usage) + surcharge / 1e6)
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return ceiling
        return min(ceiling, cents)

    def step(self, messages, tools) -> ProviderStep:
        if not self.live:
            raise ProviderError("provider_not_enabled")
        turn = sum(1 for message in messages if message.get("role") == "assistant") + 1
        requests = getattr(self.reasoning, "transport", None)
        requests = requests if isinstance(requests, _SentRequests) else None
        stage = STAGE_SUMMARY
        while True:
            turns, stage = self._fitted(messages, tools, stage)
            state = {
                **self._marked(messages, turns, tools),
                "turn": turn,
                "cached_tokens": self._cached_tokens(messages, tools),
            }
            row = {"id": digest(["agent-loop", turn, state["messages"]])[:32]}
            estimated = self._fixed_tokens(tools) + estimate_tokens(turns)
            if requests is not None:  # never an earlier call's
                requests.last_sha256 = requests.last_url = requests.last_counted = None
            try:
                body, _, counted = self.reasoning._turn(row, state)
                break
            except Exception as error:  # noqa: BLE001 - codes only
                found = provider_error(error, requests)
                if not self._too_large(found, requests, state["cached_tokens"]):
                    raise found from None
                if stage >= STAGE_BRIEF:
                    raise ProviderError(CONTEXT_EXHAUSTED, sent=False) from None
            # Nothing was billed: the count is free. It also says how far off the estimate was.
            self._measure(messages, estimated, requests.last_counted)
            stage += 1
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

    def _too_large(self, error: ProviderError, requests: _SentRequests | None, cached: int) -> bool:
        """Whether the preflight refused the request for its own size: too many input tokens, or
        too dear with them. Another cap has the same code, and no shorter request would pass it."""
        counted = None if requests is None else requests.last_counted
        if error.code != "model_call_cap_exceeded" or error.sent or counted is None:
            return False
        limits, prices = self.reasoning.limits, self.reasoning.prices
        cost = (
            counted * prices["input"]
            + min(cached, counted) * self._write_surcharge()
            + limits["max_output_tokens_per_call"] * prices["output"]
        ) / 1e6
        return (
            counted > limits["max_input_tokens_per_call"]
            or cost > limits["max_cost_cents_per_call"]
        )

    def for_child(self, child_run_id: str, goal: str) -> AnthropicLoopProvider:
        return self
