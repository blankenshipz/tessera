"""What a run leaves for the next one: its ``run_summary`` and, when the agent wrote one, its
``handoff``, as memory records of the control plane (``agent_memory_records``).

* **No model call.** ``build_run_summary`` reads the run log and nothing else: no clock, no host
  table, no network. The same log always gives the same record.
* **Ids, not output.** Of a tool result only the ids are copied. Memory records are searchable, and
  raw tool output must never be. Notes and the final message are the agent's own words.
* **Bounded.** A body is cut to fit the start-up brief, which shows a record whole or not at all
  (``startup_brief``). A cut is marked; the run log keeps the whole text.
* **A failed write never fails the run.** ``persist_run_summary`` and ``persist_agent_handoff``
  return what happened. Their idempotency key depends on the run and the record alone, so writing
  the same record again never makes a second one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

from tessera_control.campaign_models import TERMINAL_CAMPAIGN

from .agent_run_log import HANDOFF_NOTE, RunLog, digest, output_id

RUN_SUMMARY = "run_summary"
HANDOFF = "handoff"

# JSON bytes of a body. A handoff of this size fits the brief's "last run" section whatever the
# sections before it use; the summary fits beside it when they leave some room.
SUMMARY_BODY_BYTES = 2000
HANDOFF_BODY_BYTES = 3000
MAX_SUBJECT_REFS = 32
_LISTED = (8, 4, 2, 1)
_MIN_EXCERPT = 60
_CUT = " [cut; the run log has the whole text]"

NOTE_TOOL = "write_note"
# The reads and waits whose answer is the state of one campaign; a mutating call's may be, too.
_CAMPAIGN_VIEWS = frozenset({"tessera_get_campaign", "wait_for_campaign"})
_CAMPAIGN_STARTS = frozenset({"tessera_submit_campaign", "tessera_rerun_campaign"})
_COMMITTED_PHASES = frozenset({"commit", "direct", "local"})
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_CODE = re.compile(r"[a-z][a-z0-9_]{1,63}\Z")

_LABEL = re.compile(
    r"^[\s#*_>\-]*(?:\d+[.)]\s*)?[*_]*"
    r"(?P<name>(?:what\s+(?:i|we)\s+)?learned|(?:what\s+is\s+)?next(?:\s+steps?)?|"
    r"(?:what\s+to\s+)?avoid)"
    r"[*_]*\s*(?::[*_]*\s*(?P<rest>.*))?$",
    re.I,
)


# -- text -----------------------------------------------------------------------------------------
# On the records of a run that read external content: whoever reads one inherits its labels, also
# where the record does not name the run or the run's log is on another host.
EXTERNAL_TAINT_TAG = "external_taint"


def _clean(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    return text.encode("utf-8", "replace").decode().replace("\x00", "").strip()


def _json_size(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode())


def _cut(text: str, chars: int) -> str:
    return text if len(text) <= chars else text[:chars].rstrip() + _CUT


def _fitted(render: Callable[[int], str], longest: int, limit: int) -> tuple[str, int]:
    """``render`` with the largest share of characters, up to ``longest``, that fits ``limit``."""
    low, high = 0, longest
    while low < high:
        middle = (low + high + 1) // 2
        if _json_size(render(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    return render(low), low


# -- the log --------------------------------------------------------------------------------------
def _ids(output: Any) -> dict[str, str]:
    """The ids a call's result names at its top level."""
    if not isinstance(output, Mapping):
        return {}
    return {
        name: value
        for name, value in sorted(output.items())
        if (name in ("id", "key") or name.endswith("_id"))
        and isinstance(value, str)
        and _ID.match(value)
    }


def _campaign(tool: str, output: Any) -> tuple[str | None, str | None]:
    """The campaign a result is about and the status it gives, when it gives one."""
    if not isinstance(output, Mapping):
        return None, None
    view = output.get("campaign")
    view = view if isinstance(view, Mapping) else output
    found = output.get("campaign_id") or view.get("campaign_id")
    if found is None and tool in _CAMPAIGN_VIEWS | _CAMPAIGN_STARTS:
        found = view.get("id")
    status = view.get("campaign_status") or view.get("status")
    return (
        found if isinstance(found, str) and _ID.match(found) else None,
        status if isinstance(status, str) and _CODE.match(status) else None,
    )


class _Facts:
    """What the logs of a run and its subtasks record, in the order it happened in each."""

    def __init__(self, log: RunLog, run_id: str):
        self.steps = self.cents = 0
        self.commits: list[str] = []
        self.unknown: list[str] = []
        self.notes: list[tuple[str, str]] = []  # (scope, text)
        self.campaigns: dict[str, str | None] = {}  # id -> the last status seen
        self.outputs: list[tuple[int, str, str]] = []  # (bytes, tool, output digest)
        self.said: list[str] = []  # the root run's own words, in order
        self.asked_for_handoff = False
        self.last_state: dict[str, Any] = {}
        family = [run_id, *(child["id"] for child in log.runs(parent_run_id=run_id))]
        for member in family:
            self._read(log, member, root=member == run_id)

    def _read(self, log: RunLog, run_id: str, *, root: bool) -> None:
        arguments: dict[str, Mapping] = {}
        waits: dict[str, str] = {}
        for event in log.events(run_id):
            body = log.body(event["body_sha256"]) or {}
            kind, tool = event["kind"], event["tool_name"]
            if root:  # a subtask's cost and steps are its own; its spawn call carries the cost
                self.cents += event["cost_cents"]
                self.steps += kind == "model_call"
            if kind == "model_call":
                if root and _clean(body.get("text")):
                    self.said.append(_clean(body["text"]))
                for call in body.get("tool_calls") or ():
                    arguments[call["id"]] = call["arguments"]
            elif kind == "state" and root:
                self.last_state = {**body, "state": event["state"], "code": event["code"]}
            elif kind == "note":
                self._note(event, body, waits, root)
            elif kind == "tool_call" and event["phase"] not in ("preview", "commit_intent"):
                output = (body.get("result") or {}).get("output")
                if event["phase"] == "commit" and isinstance(output, Mapping):
                    output = output.get("result", output)
                self._call(event, tool, output, arguments.get(event["call_id"]) or {})
        self.unknown += [str(intent["tool_name"]) for intent in log.open_intents(run_id)]

    def _note(self, event, body, waits, root) -> None:
        kind = body.get("type")
        if kind == HANDOFF_NOTE and root:
            self.asked_for_handoff = True
        elif kind in ("campaign_wait", "campaign_wait_read"):
            if kind == "campaign_wait":
                waits[event["call_id"]] = body["campaign_id"]
            campaign_id = waits.get(event["call_id"])
            if campaign_id and body.get("campaign_status"):
                self.campaigns[campaign_id] = body["campaign_status"]

    def _call(self, event, tool: str, output: Any, arguments: Mapping) -> None:
        size = len(json.dumps(output, ensure_ascii=False).encode("utf-8", "replace"))
        self.outputs.append((size, tool, event["output_sha256"]))
        committed = event["idempotency_key"] is not None and event["phase"] in _COMMITTED_PHASES
        if committed or tool in _CAMPAIGN_VIEWS:
            campaign_id, status = _campaign(tool, output)
            if campaign_id and (status or tool in _CAMPAIGN_STARTS):
                self.campaigns[campaign_id] = status or "submitted"
        if tool == NOTE_TOOL and committed:
            self.notes.append((str(arguments.get("scope") or "run"), _clean(arguments.get("text"))))
        elif committed:
            ids = ", ".join(f"{name}={value}" for name, value in _ids(output).items())
            self.commits.append(f"{tool}: {ids}" if ids else str(tool))

    @property
    def open_campaigns(self) -> list[tuple[str, str]]:
        return [
            (campaign_id, str(status))
            for campaign_id, status in self.campaigns.items()
            if status not in TERMINAL_CAMPAIGN
        ]


def subject_names(refs: Iterable[Any]) -> tuple[str, ...]:
    """A wake's subject references as the names memory records use (``campaign:<id>``). A
    reference to a message or an answer names nothing that can be looked up, and is left out."""
    found = []
    for ref in refs or ():
        if isinstance(ref, str):
            found.append(ref.strip())
        elif isinstance(ref, Mapping):
            found += [
                f"{k}:{ref[f'{k}_id']}" for k in ("campaign", "proposal") if ref.get(f"{k}_id")
            ]
    return tuple(dict.fromkeys(name for name in found if 0 < len(name) <= 200))


# -- the records ----------------------------------------------------------------------------------
def _record(kind, title, body, *, run_id, author_agent, subject_refs, tags) -> dict[str, Any]:
    return {
        "kind": kind,
        "title": title[:200],
        "body": body,
        "tags": list(dict.fromkeys(tag for tag in tags if tag)),
        "subject_refs": list(dict.fromkeys(subject_refs))[:MAX_SUBJECT_REFS],
        "run_id": run_id,
        **({"author_agent": author_agent} if author_agent else {}),
    }


def _sections(text: str) -> dict[str, str]:
    """``text`` split at its Learned, Next and Avoid headings; what comes before is ``text``."""
    found: dict[str, list[str]] = {"text": []}
    current = "text"
    for line in _clean(text).splitlines():
        label = _LABEL.match(line)
        if label:
            name = label["name"].lower()
            current = next(key for key in ("learned", "next", "avoid") if key in name)
            line = label["rest"] or ""
        found.setdefault(current, []).append(line)
    return {name: "\n".join(lines).strip() for name, lines in found.items()}


def _handoff_sections(facts: _Facts, final_text: str | None) -> dict[str, str] | None:
    """The agent's handoff: its answer to the reserved step, whatever its form; else its final
    message, or its newest note, when that has a Next heading and one of the other two."""
    if facts.asked_for_handoff and _clean(final_text):
        return _sections(final_text)
    for text in (final_text, *(text for _, text in reversed(facts.notes))):
        found = _sections(text or "")
        if found.get("next") and (found.get("learned") or found.get("avoid")):
            return found
    return None


def latest_handoff_text(texts: Iterable[Any]) -> str | None:
    """The first of ``texts`` (newest first) that has a Next heading and one of the other two."""
    for text in texts:
        found = _sections(text if isinstance(text, str) else "")
        if found.get("next") and (found.get("learned") or found.get("avoid")):
            return _clean(text)
    return None


def build_agent_handoff(
    *,
    run_id: str,
    author_agent: str | None = None,
    learned: str = "",
    next_steps: str = "",
    avoid: str = "",
    text: str = "",
    subject_refs: Sequence[str] = (),
    tags: Sequence[str] = (),
) -> dict[str, Any]:
    """A ``handoff`` record: what the agent learned, what is next and what to avoid. ``text`` is
    what it wrote under none of these. When it is too long, each part keeps an equal share."""
    parts = [
        (label, _clean(value))
        for label, value in (
            ("", text), ("Learned: ", learned), ("Next: ", next_steps), ("Avoid: ", avoid),
        )
    ]  # fmt: skip
    parts = [(label, value) for label, value in parts if value]
    if not parts:
        raise ValueError("a handoff needs some text")

    def render(share: int) -> str:
        return "\n\n".join(label + _cut(value, share) for label, value in parts)

    body, _ = _fitted(render, max(len(value) for _, value in parts), HANDOFF_BODY_BYTES)
    return _record(
        HANDOFF, f"Handoff from run {run_id}", body, run_id=run_id, author_agent=author_agent,
        subject_refs=subject_refs, tags=tags,
    )  # fmt: skip


def build_exhausted_handoff(
    log: RunLog, run_id: str, *, author_agent: str | None = None
) -> dict[str, Any]:
    """The ``handoff`` of a run whose context no longer fits a model call, so the agent could not
    be asked for one. The loop writes it from the log and says so: the newest notes and words of
    the agent, what is still open, and the outputs that took the most room."""
    facts = _Facts(log, run_id)
    learned = [text for _, text in facts.notes[-4:]] or facts.said[-1:]
    open_work = [f"campaign:{name} ({status})" for name, status in facts.open_campaigns[-4:]]
    open_work += [f"{tool} was sent, its outcome is not known" for tool in facts.unknown[-4:]]
    largest = sorted(facts.outputs, key=lambda item: item[0], reverse=True)[:3]
    following = "Go on with the goal from the program notes and memory, in smaller steps."
    return build_agent_handoff(
        run_id=run_id,
        author_agent=author_agent,
        text="Written by the loop from the run log: the run's context no longer fitted a model "
        "call, so the agent could not write this itself.",
        learned="\n".join(learned),
        next_steps="\n".join([following, *(f"- Open: {line}" for line in open_work)]),
        avoid="\n".join(
            [
                "Reading large results whole.",
                *(f"- {tool} gave {size} bytes ({output_id(sha)})" for size, tool, sha in largest),
            ]
        ),
        subject_refs=[f"campaign:{campaign_id}" for campaign_id in facts.campaigns],
        tags=["context_exhausted", EXTERNAL_TAINT_TAG if log.run_taint(run_id) else ""],
    )


def _listed(title: str, lines: Sequence[str], count: int) -> list[str]:
    """The newest ``count`` lines under a heading that says how many there are."""
    if not lines:
        return [f"{title}: none."]
    left = len(lines) - count
    more = [f"- {left} earlier not listed"] if left > 0 else []
    return [f"{title} ({len(lines)}):", *more, *(f"- {line}" for line in lines[-count:])]


def _summary_body(facts: _Facts, state: str, code: str | None, message: str) -> str:
    reason = code or ("the agent gave its final answer" if state == "completed" else "not recorded")
    campaigns = [f"campaign:{name} ({status})" for name, status in facts.open_campaigns]

    def render(share: int, count: int) -> str:
        notes = [f"[{scope}] {_cut(' '.join(text.split()), share)}" for scope, text in facts.notes]
        lines = [
            f"Outcome: {state}. Model steps: {facts.steps}. Cost: {facts.cents} cents.",
            f"Stop reason: {reason}.",
            *_listed("Commits", facts.commits, count),
        ]
        if facts.unknown:
            lines += _listed("Sent, outcome not known", facts.unknown, count)
        lines += _listed("Open campaigns, as this run last saw them", campaigns, count)
        lines += _listed("Notes", notes, count)
        if message:
            lines.append(f"Final message: {_cut(message, share)}")
        return "\n".join(lines)

    longest = max([len(message), *(len(text) for _, text in facts.notes)])
    for count in _LISTED:
        body, share = _fitted(lambda n, c=count: render(n, c), longest, SUMMARY_BODY_BYTES)
        if share >= min(longest, _MIN_EXCERPT) and _json_size(body) <= SUMMARY_BODY_BYTES:
            break
    return body


def build_run_records(
    log: RunLog, run_id: str, *, author_agent: str | None = None, outcome: Any = None
) -> dict[str, dict[str, Any]]:
    """The ``run_summary`` of a run and, when its agent wrote one, its ``handoff``. ``outcome``
    (``state``, ``code``, ``final_text``) is how the run ends when the log does not say yet."""
    run = log.run(run_id)
    if run is None:
        raise ValueError("agent_run_unknown")
    facts = _Facts(log, run_id)
    if outcome is None:
        state, code = facts.last_state.get("state") or "new", facts.last_state.get("code")
        final_text = facts.last_state.get("final_text")
    else:
        state, code, final_text = outcome.state, outcome.code, outcome.final_text
    common = {
        "run_id": run_id,
        "author_agent": author_agent,
        "subject_refs": [
            *subject_names((run["spec"].get("wake") or {}).get("subject_refs") or ()),
            *(f"campaign:{campaign_id}" for campaign_id in facts.campaigns),
        ],
        "tags": [
            state,
            code,
            "synthetic" if run["synthetic"] else None,
            EXTERNAL_TAINT_TAG if log.run_taint(run_id) else None,
        ],
    }
    written = _handoff_sections(facts, final_text)
    # The handoff is its own record, so the summary does not repeat it.
    message = "" if written else _clean(final_text)
    records = {
        RUN_SUMMARY: _record(
            RUN_SUMMARY,
            f"Run {run_id} ended {state}",
            _summary_body(facts, state, code, message),
            **common,
        )
    }
    if written:
        records[HANDOFF] = build_agent_handoff(
            learned=written.get("learned", ""), next_steps=written.get("next", ""),
            avoid=written.get("avoid", ""), text=written["text"], **common,
        )  # fmt: skip
    return records


def build_run_summary(
    log: RunLog, run_id: str, *, author_agent: str | None = None, outcome: Any = None
) -> dict[str, Any]:
    """The run's ``run_summary`` record: outcome, commits, open campaigns, notes and stop reason,
    from the run log alone (see ``build_run_records``)."""
    return build_run_records(log, run_id, author_agent=author_agent, outcome=outcome)[RUN_SUMMARY]


# -- writing to the control plane -----------------------------------------------------------------
def _persist(transport: Any, project_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """POST a record. ``{"ok": True, "memory_id", "revision"}``, or ``{"ok": False, "code",
    "http_status"}``; never raises for a control plane that refuses or does not answer."""
    path = f"/projects/{quote(project_id, safe='')}/memory-records"
    key = f"agent-run-{record['kind']}:{digest([project_id, dict(record)])[:48]}"
    try:
        status, _, body = transport.request("POST", path, dict(record), key)
    except Exception:  # noqa: BLE001 - whether it was written is not known; the key makes it safe
        return {"ok": False, "code": "transport_failed", "http_status": None}
    body = body if isinstance(body, Mapping) else {}
    if status in (200, 201):
        if isinstance(body.get("memory_id"), str) and type(body.get("revision")) is int:
            return {"ok": True, "memory_id": body["memory_id"], "revision": body["revision"]}
        return {"ok": False, "code": "unreadable_answer", "http_status": status}
    code = body.get("code")
    code = code if isinstance(code, str) and _CODE.match(code) else "refused"
    return {"ok": False, "code": code, "http_status": status if type(status) is int else None}


def persist_run_summary(
    transport: Any, project_id: str, record: Mapping[str, Any]
) -> dict[str, Any]:
    """Write a ``build_run_summary`` record to the control plane; see ``_persist``."""
    if record.get("kind") != RUN_SUMMARY:
        raise ValueError("not a run summary")
    return _persist(transport, project_id, record)


def persist_agent_handoff(
    transport: Any, project_id: str, record: Mapping[str, Any]
) -> dict[str, Any]:
    """Write a ``build_agent_handoff`` record to the control plane; see ``_persist``."""
    if record.get("kind") != HANDOFF:
        raise ValueError("not a handoff")
    return _persist(transport, project_id, record)


__all__ = [
    "HANDOFF",
    "HANDOFF_BODY_BYTES",
    "RUN_SUMMARY",
    "SUMMARY_BODY_BYTES",
    "build_agent_handoff",
    "build_exhausted_handoff",
    "build_run_records",
    "build_run_summary",
    "latest_handoff_text",
    "persist_agent_handoff",
    "persist_run_summary",
    "subject_names",
]
