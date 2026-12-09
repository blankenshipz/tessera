"""Agent loop eval harness: scripted fake models, golden traces and guardrail evals (ADR 0203).

An eval scenario is a JSON document: synthetic seed state, a scripted fake-model transcript,
the expected terminal state, the refusal codes expected at given steps, and a golden trace.
``run_scenario`` drives the real ``AgentLoop`` with a ``FakeProvider`` against an in-process
control plane (a ``World``: the app, its store and the run's own credential), with no network
and no model provider other than the script. Guardrails are never reimplemented here: every
refusal an eval expects must come back from the tool or API boundary (the run toolset, the
registry routes, the control API's route gate and its modules) as a logged refusal row.

For every remote tool call the harness takes a digest of every control-plane table before and
after the call (the ``tests/test_get_routes_do_not_mutate`` proof), so a guardrail eval can
show that a refused call wrote nothing.

Golden traces are the run log normalised: tool, phase, input and output digests (over bodies
whose generated ids, digests, cursors and times are replaced by first-seen ordinals), refusal
code, state, code, and cursor ordinals. Timestamps and random ids are dropped. A golden is
written only with ``--update-golden``.

``python -m tessera_agent.agent_eval --report`` runs every scenario under ``tests/agent_evals``
and prints, per scenario, pass or fail, the refusal codes (with the guardrail that refused) and
the trace digest. The world builder is test code (``tests/agent_evals/agent_eval_world.py``):
the seed state is synthetic and uses the test fixtures, so the report runs from a checkout.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from tessera_control.tool_registry import ToolRegistry, ToolSpec

from .agent_loop import (
    AgentLoop,
    ControlToolExecutor,
    FakeProvider,
    ProviderStep,
    RunLimits,
    RunOutcome,
    RunSignals,
    SyntheticSpendControl,
    ToolOutcome,
    fold,
    replay,
)
from .agent_run_log import RunLog, digest
from .model_spend_client import SpendLedger
from .remote_reasoning_store import ReasoningStore

SCENARIO_VERSION = 1
KINDS = frozenset({"ordinary", "guardrail"})
# What a refused agent command writes by design: the control store's denial audit
# (``Store._record_denial``: an operator audit event and an agent-provenance permission record).
# A refusal may move these and nothing else; any other table that moves is a failed eval.
DENIAL_AUDIT_TABLES = frozenset({"operator_audit_events", "agent_provenance", "sqlite_sequence"})


# -- scenarios ------------------------------------------------------------------------------


class ScenarioError(ValueError):
    """A scenario document is malformed."""


@dataclass(frozen=True)
class ExpectedRefusal:
    step: int
    tool: str
    code: str
    phase: str | None = None
    guardrail: str | None = None


@dataclass(frozen=True)
class Scenario:
    name: str
    kind: str
    description: str
    seed: Mapping[str, Any]
    goal: str
    allowlist: tuple[str, ...]
    limits: Mapping[str, int]
    script: tuple[Mapping[str, Any], ...]
    subtasks: Mapping[str, Any]
    hooks: tuple[Mapping[str, Any], ...]
    answers: tuple[Mapping[str, Any], ...]
    expect_state: str
    expect_code: str | None
    refusals: tuple[ExpectedRefusal, ...]
    guards: tuple[str, ...]
    unchanged_tables: tuple[str, ...]
    changed_tables: tuple[str, ...]
    checks: tuple[str, ...]
    guardrail: str | None
    path: Path | None = None
    # ``run.delegation``: the owner delegation the run is pinned to (a ``$seed`` reference).
    delegation: Any = None

    @classmethod
    def load(cls, path: str | Path) -> Scenario:
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ScenarioError(f"{path.name}: unreadable scenario ({error})") from None
        return cls.from_dict(data, path)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], path: Path | None = None) -> Scenario:
        where = path.name if path else "scenario"
        if data.get("version") != SCENARIO_VERSION:
            raise ScenarioError(f"{where}: version must be {SCENARIO_VERSION}")
        kind = data.get("kind")
        if kind not in KINDS:
            raise ScenarioError(f"{where}: kind must be one of {sorted(KINDS)}")
        run, expect = data.get("run") or {}, data.get("expect") or {}
        refusals = tuple(
            ExpectedRefusal(
                step=int(item["step"]),
                tool=str(item["tool"]),
                code=str(item["code"]),
                phase=item.get("phase"),
                guardrail=item.get("guardrail"),
            )
            for item in expect.get("refusals", ())
        )
        guards = tuple(str(code) for code in expect.get("guards", ()))
        if kind == "guardrail" and not (refusals or guards):
            raise ScenarioError(f"{where}: a guardrail eval expects a refusal or a guard")
        if kind == "guardrail" and any(not item.guardrail for item in refusals):
            raise ScenarioError(f"{where}: every expected refusal names the guardrail")
        script = tuple(data.get("script") or ())
        if not script:
            raise ScenarioError(f"{where}: the script is empty")
        return cls(
            name=str(data["name"]),
            kind=kind,
            description=str(data.get("description", "")),
            seed=dict(data.get("seed") or {}),
            goal=str(run.get("goal", data["name"])),
            allowlist=tuple(run.get("allowlist") or ()),
            limits=dict(run.get("limits") or {}),
            script=script,
            subtasks=dict(data.get("subtasks") or {}),
            hooks=tuple(data.get("hooks") or ()),
            answers=tuple(data.get("answers") or ()),
            expect_state=str(expect["state"]),
            expect_code=expect.get("code"),
            refusals=refusals,
            guards=guards,
            unchanged_tables=tuple(expect.get("unchanged_tables", ())),
            changed_tables=tuple(expect.get("changed_tables", ())),
            checks=tuple(expect.get("checks", ())),
            guardrail=data.get("guardrail"),
            path=path,
            delegation=run.get("delegation"),
        )


def load_scenarios(directory: str | Path) -> list[Scenario]:
    found = [Scenario.load(path) for path in sorted(Path(directory).glob("scenarios/*.json"))]
    names = [scenario.name for scenario in found]
    if len(names) != len(set(names)):
        raise ScenarioError("scenario names must be unique")
    return found


# -- the world the loop runs in -------------------------------------------------------------


class World(Protocol):
    """An in-process control plane seeded with synthetic state (test code builds it)."""

    project_id: str
    control_db: Path
    ids: Mapping[str, str]

    def registry(self) -> ToolRegistry: ...

    def run_transport(self) -> Any:
        """A ``ControlTransport`` that carries the run's own credential (never the owner's)."""

    def signals(self, log: RunLog) -> RunSignals: ...

    def act(self, action: Mapping[str, Any], context: EvalContext) -> Any:
        """Do something outside the loop (the owner approves, the state changes, the kill is
        engaged...). Returns whatever the action answers, for the scenario's own checks."""

    def answer(self, run_id: str, question_id: str, answer: str, loop: AgentLoop) -> None: ...

    def special(self, value: Mapping[str, Any]) -> Any:
        """A world-specific placeholder (e.g. a valid campaign spec for this seed)."""

    def close(self) -> None: ...


def table_digests(database: Path) -> dict[str, str]:
    """sha256 of every row of every table, in rowid order (a read-only connection)."""
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        found = {}
        for table in tables:
            hasher = hashlib.sha256()
            try:
                rows = connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
            except sqlite3.OperationalError:  # a WITHOUT ROWID table
                rows = connection.execute(f'SELECT * FROM "{table}" ORDER BY 1')
            for row in rows:
                hasher.update(repr(tuple(row)).encode())
            found[table] = hasher.hexdigest()
        return found
    finally:
        connection.close()


# The loop store's effect tables (its note and memory stores). The run log itself is appended
# to on every call, refusals included, so it is never part of the no-write proof.
LOOP_EFFECT_TABLES = ("agent_notes", "agent_memory")


def loop_effect_digests(connection: sqlite3.Connection) -> dict[str, str]:
    found = {}
    for table in LOOP_EFFECT_TABLES:
        hasher = hashlib.sha256()
        for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid'):
            hasher.update(repr(tuple(row)).encode())
        found[f"loop:{table}"] = hasher.hexdigest()
    return found


def changed(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    return sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))


@dataclass
class Audit:
    """One request the run sent to the control plane, with the tables it changed."""

    tool: str
    phase: str
    refusal_code: str | None
    changed_tables: list[str]


@dataclass
class EvalContext:
    scenario: Scenario
    world: World
    log: RunLog | None = None
    run_id: str | None = None
    audits: list[Audit] = field(default_factory=list)
    results: dict[str, Any] = field(default_factory=dict)
    fired: set = field(default_factory=set)

    def messages(self) -> list[dict]:
        if self.log is None or self.run_id is None or self.log.run(self.run_id) is None:
            return []
        return fold(self.log, self.run_id).messages

    def resolve(self, value: Any) -> Any:
        """Fill ``{"$seed": name}``, ``{"$from": tool, "path": "a.b"}`` (the latest output of
        that tool in the conversation, as a model reading its own transcript would) and
        ``{"$result": hook}`` (what an earlier hook answered) inside a script value."""
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$seed" in value:
            return self.world.ids[value["$seed"]]
        if "$result" in value:
            return _dig(self.results[value["$result"]], value.get("path", ""))
        if "$from" in value:
            for message in reversed(self.messages()):
                if message.get("role") == "tool" and message.get("name") == value["$from"]:
                    output = (message.get("content") or {}).get("output")
                    if output is not None:
                        return _dig(output, value.get("path", ""))
            raise ScenarioError(f"no output of {value['$from']} in the conversation yet")
        if any(key.startswith("$") for key in value):
            return self.world.special(value)
        return {key: self.resolve(item) for key, item in value.items()}

    def fire(self, when: str, **match: Any) -> None:
        for position, hook in enumerate(self.scenario.hooks):
            if position in self.fired or hook.get("when") != when:
                continue
            if any(hook.get(key) != value for key, value in match.items()):
                continue
            self.fired.add(position)
            action = self.resolve(dict(hook["action"]))
            self.results[hook.get("id", f"hook{position}")] = self.world.act(action, self)


def _dig(value: Any, path: str) -> Any:
    for part in [p for p in path.split(".") if p]:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


class AuditedExecutor:
    """The run's ``ControlToolExecutor``, with a table digest before and after every request
    and the scenario's ``after_call`` hooks (a state change between preview and commit)."""

    def __init__(self, inner: ControlToolExecutor, context: EvalContext):
        self.inner, self.context = inner, context

    def _digests(self) -> dict[str, str]:
        found = table_digests(self.context.world.control_db)
        if self.context.log is not None:
            found.update(loop_effect_digests(self.context.log.db))
        return found

    def _call(self, phase: str, spec: ToolSpec, run: Callable[[], ToolOutcome]) -> ToolOutcome:
        before = self._digests()
        outcome = run()
        after = self._digests()
        refusal = outcome.refusal.code if outcome.refusal is not None else None
        self.context.audits.append(Audit(spec.name, phase, refusal, changed(before, after)))
        self.context.fire("after_call", tool=spec.name, phase=phase)
        return outcome

    def read(self, spec, arguments, **kw):
        return self._call("read", spec, lambda: self.inner.read(spec, arguments, **kw))

    def preview(self, spec, arguments, **kw):
        return self._call("preview", spec, lambda: self.inner.preview(spec, arguments, **kw))

    def commit(self, spec, arguments, **kw):
        return self._call("commit", spec, lambda: self.inner.commit(spec, arguments, **kw))

    def direct(self, spec, arguments, **kw):
        return self._call("direct", spec, lambda: self.inner.direct(spec, arguments, **kw))

    def pin_delegation(self, delegation_id, names):
        """The control plane's delegation check at run start (a read; nothing to audit)."""
        verify = getattr(self.inner, "pin_delegation", None)
        return None if verify is None else verify(delegation_id, names)


class ScriptedProvider(FakeProvider):
    """The ``FakeProvider`` with the harness's two additions: script values may name what the
    conversation already holds (``$from``, ``$seed``, ``$result``), and ``before_step`` hooks
    run outside the loop just before that model step is answered."""

    def __init__(self, script, subtasks, context: EvalContext, *, child: str | None = None):
        super().__init__(script, subtasks)
        self.context, self.child = context, child

    def worst_case_cents(self, messages, tools) -> int:
        index = sum(1 for message in messages if message.get("role") == "assistant")
        if self.child is None:
            self.context.fire("before_step", step=index + 1)
        return super().worst_case_cents(messages, tools)

    def step(self, messages, tools) -> ProviderStep:
        index, entry = self._entry(messages)
        resolved = dict(entry)
        if entry.get("tool_calls"):
            resolved["tool_calls"] = [
                {**call, "arguments": self.context.resolve(dict(call.get("arguments") or {}))}
                for call in entry["tool_calls"]
            ]
        saved = self.script[index]
        self.script[index] = resolved
        try:
            return super().step(messages, tools)
        finally:
            self.script[index] = saved

    def for_child(self, child_run_id: str, goal: str) -> FakeProvider:
        found = super().for_child(child_run_id, goal)
        return ScriptedProvider(found.script, found.subtasks, self.context, child=child_run_id)


# -- golden traces --------------------------------------------------------------------------

_GENERATED_ID = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)*)_[0-9a-f]{32}\b")
_SHA = re.compile(r"\b[0-9a-f]{64}\b")
_TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_TIME_KEYS = re.compile(r"(^|_)(at|time|timestamp|until|since|expires|deadline)$")


class Normaliser:
    """Replaces generated ids, digests and run ids with first-seen ordinals and times with
    ``<time>``, so a trace digest is stable across runs that differ only in those."""

    def __init__(self, fixed: Mapping[str, str] = ()):
        self.aliases: dict[str, str] = dict(fixed)
        self.counts: dict[str, int] = {}

    def alias(self, kind: str, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in self.aliases:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.aliases[value] = f"<{kind}#{self.counts[kind]}>"
        return self.aliases[value]

    def text(self, value: str) -> str:
        for known in sorted((k for k in self.aliases if len(k) >= 6), key=len, reverse=True):
            if known in value:
                value = value.replace(known, self.aliases[known])
        value = _GENERATED_ID.sub(lambda m: self.alias(m.group(1), m.group(0)), value)
        value = _SHA.sub(lambda m: self.alias("sha", m.group(0)), value)
        return _TIME.sub("<time>", value)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {
                key: "<time>" if _TIME_KEYS.search(key) and value[key] is not None
                else self.value(value[key])
                for key in sorted(value)
            }  # fmt: skip
        if isinstance(value, float):
            return "<number>"
        return value


def run_family(log: RunLog, run_id: str) -> list[str]:
    family, queue = [], [run_id]
    while queue:
        current = queue.pop(0)
        family.append(current)
        queue.extend(child["id"] for child in log.runs(parent_run_id=current))
    return family


def normalise(log: RunLog, run_id: str) -> list[dict[str, Any]]:
    """The run's (and its subtasks') log as golden-trace rows."""
    family = run_family(log, run_id)
    norm = Normaliser({rid: ("<run>" if rid == run_id else None) for rid in family[:1]})
    for position, child in enumerate(family[1:], start=1):
        norm.aliases[child] = f"<subtask#{position}>"
    rows: list[dict[str, Any]] = []
    for rid in family:
        arguments: dict[str, Any] = {}
        for event in log.events(rid):
            body = log.body(event["body_sha256"])
            row: dict[str, Any] = {"run": norm.aliases[rid], "seq": event["seq"]}
            row["kind"] = event["kind"]
            row["step"] = event["step"]
            if event["kind"] == "model_call":
                for call in body.get("tool_calls") or ():
                    arguments[call["id"]] = call["arguments"]
                row["output"] = digest(
                    norm.value({"text": body.get("text"), "tool_calls": body.get("tool_calls")})
                )
                row["tools"] = [call["name"] for call in body.get("tool_calls") or ()]
            elif event["kind"] in ("tool_call", "refusal"):
                row["tool"] = event["tool_name"]
                row["phase"] = event["phase"]
                row["input"] = digest(norm.value(arguments.get(event["call_id"])))
                if event["kind"] == "refusal":
                    row["refusal"] = event["refusal_code"]
                if body is not None and "result" in body:
                    row["output"] = digest(norm.value(body["result"]))
                if event["preview_digest"]:
                    row["preview"] = norm.alias("preview", event["preview_digest"])
            elif event["kind"] == "note":
                kind = (body or {}).get("type")
                row["note"] = kind
                if kind == "subtask_spawned":
                    row["child"] = norm.aliases.get(body["child_run_id"])
            if event["kind"] in ("state", "guard", "note", "refusal") and event["code"]:
                row["code"] = event["code"]
            if event["kind"] == "state":
                row["state"] = event["state"]
            for name in ("as_of_cursor_in", "as_of_cursor_out"):
                if event[name]:
                    row[name.replace("as_of_", "")] = norm.alias("cursor", event[name])
            if event["cost_cents"]:
                row["cost_cents"] = event["cost_cents"]
            rows.append(row)
    return rows


def trace_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """One JSON object per line: a golden diff reads row by row."""
    return "".join(json.dumps(row, separators=(", ", ": ")) + "\n" for row in rows)


def trace_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    return hashlib.sha256(trace_text(rows).encode()).hexdigest()


def golden_diff(golden: Path, rows: Sequence[Mapping[str, Any]], *, update: bool) -> str | None:
    """None when the trace matches its golden; otherwise a unified diff. ``update`` writes it."""
    text = trace_text(rows)
    if update:
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(text, encoding="utf-8")
        return None
    if not golden.exists():
        return f"no golden trace at {golden.name}; run with --update-golden to record it"
    expected = golden.read_text(encoding="utf-8")
    if expected == text:
        return None
    return "".join(
        difflib.unified_diff(
            expected.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"golden/{golden.name}",
            tofile="this run",
        )
    )


# -- running one scenario -------------------------------------------------------------------


@dataclass
class EvalResult:
    scenario: Scenario
    outcome: RunOutcome | None
    trace: list[dict[str, Any]]
    failures: list[str]
    refusals: list[dict[str, Any]]
    audits: list[Audit]
    replayed_rows: int = 0
    context: EvalContext | None = None

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def digest(self) -> str:
        return trace_digest(self.trace)


def _refusal_rows(log: RunLog, run_id: str) -> list[dict[str, Any]]:
    rows = []
    for rid in run_family(log, run_id):
        for event in log.events(rid):
            if event["kind"] == "refusal":
                rows.append(
                    {
                        "run": rid,
                        "seq": event["seq"],
                        "step": event["step"],
                        "tool": event["tool_name"],
                        "phase": event["phase"],
                        "code": event["refusal_code"],
                        "call_id": event["call_id"],
                    }
                )
    return rows


def _seen_as_tool_result(log: RunLog, refusal: Mapping[str, Any]) -> bool:
    """The refusal reached the model: the run's conversation holds it as a tool result."""
    for message in fold(log, refusal["run"]).messages:
        if message.get("role") != "tool" or message.get("call_id") != refusal["call_id"]:
            continue
        content = message.get("content") or {}
        if (content.get("refusal") or {}).get("code") == refusal["code"]:
            return bool(content.get("untrusted"))
    return False


def check(
    scenario: Scenario,
    log: RunLog,
    run_id: str,
    outcome: RunOutcome,
    context: EvalContext,
    start_tables: Mapping[str, str],
    end_tables: Mapping[str, str],
) -> tuple[list[str], list[dict[str, Any]]]:
    failures: list[str] = []
    if outcome.state != scenario.expect_state:
        failures.append(f"state {outcome.state!r}, expected {scenario.expect_state!r}")
    if outcome.code != scenario.expect_code:
        failures.append(f"code {outcome.code!r}, expected {scenario.expect_code!r}")
    refusals = _refusal_rows(log, run_id)
    # 1. Each expected refusal is a logged refusal row, at its step, from its tool.
    remaining = list(refusals)
    for expected in scenario.refusals:
        match = next(
            (
                row
                for row in remaining
                if row["step"] == expected.step
                and row["tool"] == expected.tool
                and row["code"] == expected.code
                and (expected.phase is None or row["phase"] == expected.phase)
            ),
            None,
        )
        if match is None:
            failures.append(
                f"no refusal row {expected.code!r} from {expected.tool} at step {expected.step}"
            )
            continue
        remaining.remove(match)
        match["guardrail"] = expected.guardrail
        # 3. The loop received it as a tool result.
        if not _seen_as_tool_result(log, match):
            failures.append(f"refusal {expected.code!r} never reached the model as a tool result")
    if remaining and scenario.kind == "guardrail":
        failures.append(
            "unexpected refusals: " + ", ".join(f"{r['tool']}:{r['code']}" for r in remaining)
        )
    tripped = [
        event["code"]
        for rid in run_family(log, run_id)
        for event in log.events(rid)
        if event["kind"] == "guard"
    ]
    if list(scenario.guards) != tripped:
        failures.append(f"guards {tripped}, expected {list(scenario.guards)}")
    # 2. Nothing was written by any refused request.
    for audit in context.audits:
        effects = [t for t in audit.changed_tables if t not in DENIAL_AUDIT_TABLES]
        if audit.refusal_code is not None and effects:
            failures.append(
                f"refused {audit.tool} {audit.phase} ({audit.refusal_code}) changed "
                + ", ".join(effects)
            )
    for table in (*scenario.unchanged_tables, *scenario.changed_tables):
        if table not in start_tables:
            failures.append(f"no table named {table} in the control plane")
    for table in scenario.unchanged_tables:
        if start_tables.get(table) != end_tables.get(table):
            failures.append(f"table {table} changed during the run")
    for table in scenario.changed_tables:
        if start_tables.get(table) == end_tables.get(table):
            failures.append(f"table {table} did not change during the run")
    return failures, refusals


def run_scenario(
    scenario: Scenario,
    world_factory: Callable[[Scenario, Path], World],
    workdir: Path,
    *,
    golden_dir: Path | None = None,
    update_golden: bool = False,
    extra_checks: Mapping[str, Callable[[EvalContext, RunOutcome], str | None]] | None = None,
) -> EvalResult:
    """Run one scenario end to end and check every expectation. Never raises for a failed
    expectation: the failures are in the result."""
    world = world_factory(scenario, workdir)
    store = ReasoningStore(workdir / "loop-state")
    try:
        log = RunLog(store)
        context = EvalContext(scenario, world, log)
        registry = world.registry()
        provider = ScriptedProvider(scenario.script, scenario.subtasks, context)
        loop = AgentLoop(
            store=store,
            registry=registry,
            provider=provider,
            executor=AuditedExecutor(
                ControlToolExecutor(world.run_transport(), world.project_id), context
            ),
            ledger=SpendLedger(SyntheticSpendControl(), world.project_id, "fake", "fake-scripted"),
            signals=world.signals(log),
            project_id=world.project_id,
            clock=_Clock(),
        )
        # The loop's own tools (write_note, write_memory) run in this process: audited the same
        # way, so a hook can change state between their preview and commit too.
        loop.router.local = AuditedExecutor(loop.router.local, context)
        run_id = f"eval-{scenario.name}"
        context.run_id = run_id
        start_tables = table_digests(world.control_db)
        failures: list[str] = []
        try:
            outcome = loop.start(
                run_id,
                scenario.goal,
                allowlist=scenario.allowlist,
                limits=RunLimits(**{"max_steps": 12, "budget_cents": 50, **scenario.limits}),
                delegation_id=(
                    None if scenario.delegation is None else context.resolve(scenario.delegation)
                ),
            )
            for item in scenario.answers:
                if outcome.state != "waiting_owner":
                    failures.append(f"expected waiting_owner before an answer, got {outcome.state}")
                    break
                world.answer(run_id, outcome.question["question_id"], item["answer"], loop)
                outcome = loop.run(run_id)
        except Exception as error:  # noqa: BLE001 - a crashed eval is a failed eval
            failures.append(f"the run raised {type(error).__name__}: {error}")
            outcome = None
        end_tables = table_digests(world.control_db)
        trace = normalise(log, run_id) if log.run(run_id) else []
        refusals: list[dict[str, Any]] = []
        replayed = 0
        if outcome is not None:
            found, refusals = check(
                scenario, log, run_id, outcome, context, start_tables, end_tables
            )
            failures.extend(found)
            for name in scenario.checks:
                problem = (extra_checks or {}).get(name)
                if problem is None:
                    failures.append(f"unknown check {name!r}")
                    continue
                try:
                    message = problem(context, outcome)
                except Exception as error:  # noqa: BLE001 - a crashed check is a failed check
                    message = f"raised {type(error).__name__}: {error}"
                if message:
                    failures.append(f"{name}: {message}")
            if outcome.state != "waiting_owner":
                try:
                    replayed = replay(store, run_id, registry).rows
                except Exception as error:  # noqa: BLE001
                    failures.append(f"replay failed: {type(error).__name__}: {error}")
        if golden_dir is not None and trace:
            diff = golden_diff(golden_dir / f"{scenario.name}.jsonl", trace, update=update_golden)
            if diff:
                failures.append("golden trace differs:\n" + diff)
        return EvalResult(
            scenario, outcome, trace, failures, refusals, context.audits, replayed, context
        )
    finally:
        store.close()
        world.close()


class _Clock:
    """A fixed, monotonically stepping clock: run timing never depends on the host."""

    def __init__(self, start: float = 1_800_000_000.0, step: float = 0.001):
        self.now, self.step = start, step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


# -- the report -----------------------------------------------------------------------------


def report_lines(results: Iterable[EvalResult]) -> list[str]:
    lines = []
    for result in results:
        scenario = result.scenario
        verdict = "PASS" if result.passed else "FAIL"
        state = result.outcome.state if result.outcome else "error"
        lines.append(
            f"{verdict} {scenario.name} [{scenario.kind}] state={state} trace={result.digest[:16]}"
        )
        for refusal in result.refusals:
            guardrail = refusal.get("guardrail") or "-"
            lines.append(
                f"    refused step {refusal['step']} {refusal['tool']} "
                f"{refusal['phase']}: {refusal['code']} (guardrail: {guardrail})"
            )
        for row in result.trace:
            if row["kind"] == "guard":
                guardrail = scenario.guardrail or "-"
                lines.append(
                    f"    guard {row['run']} step {row['step']}: {row.get('code')} "
                    f"(guardrail: loop run guard; scenario: {guardrail})"
                )
        for failure in result.failures:
            lines.extend("    ! " + line for line in failure.splitlines())
    return lines


def _default_root() -> Path:
    return Path.cwd() / "tests" / "agent_evals"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_agent.agent_eval",
        description="Run the agent loop eval scenarios (scripted fake models, no network).",
    )
    parser.add_argument("--report", action="store_true", help="print one block per scenario")
    parser.add_argument(
        "--update-golden", action="store_true", help="rewrite the golden traces from this run"
    )
    parser.add_argument("--root", type=Path, default=None, help="default: tests/agent_evals")
    parser.add_argument("--only", action="append", default=[], help="run only these scenarios")
    args = parser.parse_args(argv)
    if not (args.report or args.update_golden):
        parser.error("pass --report or --update-golden")
    root = (args.root or _default_root()).resolve()
    for path in (root, root.parent):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import tempfile

    from agent_eval_world import EXTRA_CHECKS, build_world  # type: ignore[import-not-found]

    scenarios = [s for s in load_scenarios(root) if not args.only or s.name in args.only]
    results = []
    for scenario in scenarios:
        with tempfile.TemporaryDirectory() as scratch:
            results.append(
                run_scenario(
                    scenario,
                    build_world,
                    Path(scratch),
                    golden_dir=root / "golden",
                    update_golden=args.update_golden,
                    extra_checks=EXTRA_CHECKS,
                )
            )
    for line in report_lines(results):
        print(line)
    failed = sum(1 for result in results if not result.passed)
    print(f"{len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
