"""Third-party MCP connector tools for a hosted agent run.

``ExternalMcpTools`` is the only way a hosted run reaches ``McpBrokerAdapter``. It belongs to one
enrolled agent principal and one project:

* ``mount`` offers a registry the tools that a live grant of that principal selects there, and no
  others. Mounting grants nothing: the adapter decides every preview and every commit again.
* ``preview`` and ``commit`` follow the preview/commit protocol of the control plane. The broker
  is never called from here, and what it is told about secrets never leaves the adapter.
* The adapter reads the run's guards and involvement when it decides, from the control records and
  from the live run together. The stricter of the two counts.
* Every outcome carries the taint labels of the run tree, which the loop records with the run.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from tessera_control.agent_tool_preview import CallContext, Evaluation
from tessera_control.agent_tool_preview import commit as commit_call
from tessera_control.agent_tool_preview import preview as preview_call
from tessera_control.involvement import HANDS_ON, LEVELS, resolve_involvement
from tessera_control.mcp_broker_adapter import (
    ApprovalRefusal,
    CallInProgress,
    McpBrokerAdapter,
    RecordedRunContext,
    RunContext,
    RunContextReader,
    mount_connector,
)
from tessera_control.mcp_broker_client import McpBrokerWire
from tessera_control.mcp_connector_store import DIGEST_MISMATCH, McpConnectorStore, McpRefused
from tessera_control.mcp_grant_rules import APPROVAL_REQUIRED, Guards, Outcome, WakeSource
from tessera_control.mcp_idempotency import APPROVAL_DENIED, TOOL_CALL_UNCERTAIN
from tessera_control.mcp_taint_rules import (
    MALFORMED_LABEL,
    TAINTED_RUN,
    delegated_tool_refusal,
    memory_write_refusal,
    normalize_labels,
)
from tessera_control.store import Forbidden, NotFound
from tessera_control.tool_registry import Refusal, ToolRefused, ToolRegistry, ToolSpec
from tessera_control.tool_registry_loader import ManifestRefused
from tessera_control.tool_registry_models import canonical_json_bytes, sha256_hex

from .agent_policy import UNKNOWN

if TYPE_CHECKING:
    from .agent_loop import ToolOutcome

# Both are reserved: the manifest loader refuses them to every other module.
EXTERNAL_MODULE = "mcp."
EXTERNAL_NAME = "mcp_"
UNAVAILABLE = "tool_unavailable"
MEMORY_WRITES = frozenset({"write_memory", "memory_write"})
# The only writes of the platform's own a labelled run may make. Each stays in the run log, whose
# readers inherit the labels, or goes to the owner. Any other write is a record that later runs
# read without knowing which run wrote it, so a tool that is new here is refused until listed.
LABELLED_WRITES = frozenset({"write_note", "spawn_subtask", "ask_owner", "stop"})
# Declared ``propose`` only because its MCP form can also record a detection (``scan=true``).
STUCK_LISTING = "tessera_list_stuck_campaigns"
_DESCRIPTION_CHARS = 400
# Refusals that say only that a person has not approved the call.
_APPROVAL_CODES = frozenset({APPROVAL_REQUIRED, APPROVAL_DENIED})


def is_external(entry: Any) -> bool:
    """Whether a manifest entry (or its spec) is a mounted connector's tool."""
    module = getattr(entry, "module", None) or ""
    return module.startswith(EXTERNAL_MODULE) and entry.method == "LOCAL"


def external_name(name: str) -> bool:
    return name.startswith(EXTERNAL_NAME)


def plain_text(text: Any, limit: int = _DESCRIPTION_CHARS) -> str:
    """Text a third party wrote, on one line, without control or invisible characters, cut."""
    if not isinstance(text, str):
        return ""
    shown = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    return re.sub(r" +", " ", shown).strip()[:limit]


def refusal_of(found: Mapping[str, Any]) -> Refusal:
    """A refusal from its ``as_dict`` form, with the approval it names, if any."""
    if "approval_id" not in found:
        return Refusal(found["code"], found["detail"])
    return ApprovalRefusal(
        found["code"],
        found["detail"],
        found["approval_id"],
        found.get("owner_decision_request_id"),
        found.get("expires_at"),
    )


def _only_lists_stuck(entry: Any, arguments: Mapping[str, Any] | None) -> bool:
    """Whether the call only lists recorded findings. A scan, an argument that is not known here,
    or arguments that are not given make it something else."""
    return (
        entry.name == STUCK_LISTING
        and entry.method == "GET"
        and not entry.mutates
        and arguments is not None
        and set(arguments) <= {"status", "limit", "scan"}
        and arguments.get("scan", False) is False
    )


def taint_refusal(
    entry: Any, labels: Iterable[str], arguments: Mapping[str, Any] | None = None
) -> Refusal | None:
    """Why a run with these labels may not call one of the platform's own tools (T3, T4,
    T6). A connector's tools have their own rules, applied where the call is decided. Without
    ``arguments`` a tool that is allowed only for some of them is refused."""
    labels = frozenset(labels)
    if not labels:
        return None
    code = delegated_tool_refusal(entry.permission, labels)
    if code is None and entry.name in MEMORY_WRITES:
        code = memory_write_refusal(labels)
    if code is None and not is_external(entry):
        listed = entry.method == "LOCAL" and entry.name in LABELLED_WRITES
        listed = listed or _only_lists_stuck(entry, arguments)
        if not listed and (entry.mutates or entry.permission != "read"):
            code = TAINTED_RUN
    if code is None:
        return None
    return Refusal(
        code, f"This run has read untrusted external content, so it may not use {entry.name}."
    )


@dataclass(frozen=True)
class LiveRun:
    """What the agent host knows of a run at this moment."""

    run_id: str
    root_run_id: str
    guards: Guards
    agent: str = ""
    involvement_level: str | None = None


LiveRunReader = Callable[[], LiveRun]


class _PinnedAdapter(McpBrokerAdapter):
    """The adapter of one call. It refuses a tool that was approved again in another form since it
    was mounted, before anyone is asked about it. It keeps the last refusal whole, as a commit
    raises only its code and text, and whether the call may have reached the server."""

    tool_sha256: str | None = None  # what the run was given; ``None`` only for mounting
    refusal: Refusal | None = None
    maybe_sent = False

    def for_spec(self, spec: ToolSpec) -> _PinnedAdapter:
        found = self.for_tool(spec.name)
        found.tool_sha256 = spec.entry.path.rsplit("/", 1)[-1]
        return found

    def evaluate(self, ctx: CallContext, arguments: Mapping[str, Any]) -> Evaluation:
        found = super().evaluate(ctx, arguments)
        self.refusal = found.refusal
        return found

    def _rule(self, call):
        """The grant rules come first, so the pin tells nothing about a tool they refuse."""
        ruling = super()._rule(call)
        allowed = ruling.refusal is None or ruling.refusal.code in _APPROVAL_CODES
        if ruling.candidate is None or ruling.decision.outcome is Outcome.REFUSE or not allowed:
            return ruling
        if ruling.records["tool"]["tool_sha256"] == self.tool_sha256:
            return ruling
        refusal = Refusal(DIGEST_MISMATCH, "The tool changed since this run was given it.")
        return replace(ruling, refusal=refusal, approval=None, must_ask=False)

    def _send(self, *args):
        self.maybe_sent = True
        return super()._send(*args)

    def _failed(self, call, records, call_id, failure, host):
        self.maybe_sent = bool(failure.request_sent)
        return super()._failed(call, records, call_id, failure, host)

    def _replay(self, call, row):
        self.maybe_sent = row["outcome"] in {"intent", "outcome_unknown"}
        return super()._replay(call, row)

    def whole(self, error: ToolRefused) -> Refusal:
        held = self.refusal
        return held if held is not None and held.code == error.code else error.refusal


class ExternalMcpTools:
    """The external tools of one agent principal in one project, as a ``ToolExecutor``.

    ``principal`` is the enrolled agent as the control plane authenticated it, with the destination
    it presented; the store checks the credential again on every read and write.
    ``on_behalf_of`` names the person a root run was woken by, and only from what the control plane
    verified. Without it every run counts as unattended."""

    def __init__(
        self,
        store: McpConnectorStore,
        broker: McpBrokerWire,
        principal: Mapping[str, Any],
        project_id: str,
        *,
        destination_data_classes: Mapping[str, frozenset[str]] | None = None,
        on_behalf_of: Callable[[str], str | None] | None = None,
        recorded: RunContextReader | None = None,
        inbox_stores: Mapping[str, Any] | None = None,
    ) -> None:
        self.store, self.project_id = store, project_id
        self._broker, self._principal = broker, dict(principal)
        self._destinations, self._inbox_stores = destination_data_classes, inbox_stores
        self._on_behalf_of = on_behalf_of
        self._recorded = recorded or RecordedRunContext(store.database_path.parent)
        # The servers' own words about the mounted tools, for the model's tool list.
        self.descriptions: dict[str, str] = {}
        # Connectors that could not be mounted, with the code that says why.
        self.refused: dict[str, str] = {}

    # -- mounting
    def mount(self, registry: ToolRegistry) -> tuple[str, ...]:
        """Offer this agent's granted tools in its own ``registry``, in place of those mounted
        before. A connector whose manifest is refused is left out and named in ``refused``."""
        try:
            offers = self.store.granted_tools(self._principal, self.project_id)
        except Forbidden:
            offers = []  # not an agent that may use MCP tools here: nothing to offer
        for module in {s.module for s in registry.specs().values() if is_external(s.entry)}:
            registry.withdraw_module(module)
        self.descriptions, self.refused = {}, {}
        for offered in offers:
            try:
                document = mount_connector(registry, self._adapter(None), offered)
            except ManifestRefused as error:
                self.refused[offered["connector"]["slug"]] = error.code
                continue
            told = document.meta["descriptions"]
            self.descriptions |= {e.name: plain_text(told[e.name]) for e in document.tools}
        return tuple(sorted(self.descriptions))

    # -- the run
    def _adapter(self, live: LiveRunReader | None) -> _PinnedAdapter:
        """An adapter that decides for one live run; without one it decides nothing."""

        def context(connection, actor, project_id, run_id, run_root_id) -> RunContext:
            found = None if live is None else live()
            if found is None or (found.run_id, found.root_run_id) != (run_id, run_root_id):
                raise ToolRefused(UNAVAILABLE, "External tools run only inside a live agent run.")
            return self._context(connection, actor, project_id, found)

        return _PinnedAdapter(
            "", self.store, self._broker, destination_data_classes=self._destinations,
            run_context=context, inbox_stores=self._inbox_stores,
        )  # fmt: skip

    def _context(self, connection, actor, project_id: str, live: LiveRun) -> RunContext:
        found = self._recorded(connection, actor, project_id, live.run_id, live.root_run_id)
        levels = [found.agent_involvement]
        if live.agent:
            levels.append(
                resolve_involvement(connection, actor["org_id"], project_id, agent=live.agent)[
                    "effective_level"
                ]
            )
        if live.involvement_level is not None:
            levels.append(live.involvement_level)
        known = [level if level in LEVELS else HANDS_ON for level in levels]
        ours, theirs = live.guards, found.guards
        person = None if self._on_behalf_of is None else self._on_behalf_of(live.root_run_id)
        if person is not None:
            found = replace(found, wake_source=WakeSource.HUMAN.value, on_behalf_of=person)
        return replace(
            found,
            agent_involvement=min(known, key=LEVELS.__getitem__),
            # A guard passes only when both sides say exactly ``False``.
            guards=Guards(
                killed=not (ours.killed is False and theirs.killed is False),
                stopped=not (ours.stopped is False and theirs.stopped is False),
                paused=not (ours.paused is False and theirs.paused is False),
                over_budget=not (ours.over_budget is False and theirs.over_budget is False),
            ),
        )

    def _call(
        self, spec: ToolSpec, run_id, root_run_id, live
    ) -> tuple[_PinnedAdapter, CallContext]:
        ctx = CallContext(
            self._principal, self.project_id, self.store.database_path, run_id,
            root_run_id=root_run_id or run_id,
        )  # fmt: skip
        return self._adapter(live).for_spec(spec), ctx

    # -- taint
    def _labels(self, ctx: CallContext) -> frozenset[str]:
        return self.store.run_taint(ctx.principal, ctx.project_id, ctx.root_run_id)

    def _carry_taint(self, ctx: CallContext, labels: Iterable[str]) -> frozenset[str]:
        """Record labels that only the run knows of, before anything is decided about it."""
        held, wanted = self._labels(ctx), normalize_labels(frozenset(labels))
        if wanted <= held:
            return held
        missing = sorted(wanted - held)
        key = "run-taint-" + sha256_hex(canonical_json_bytes([ctx.root_run_id, missing]))
        self.store.add_run_taint(ctx.principal, ctx.project_id, ctx.root_run_id, key, missing)
        return held | wanted

    def _carry_for_commit(self, adapter, ctx, key, labels) -> ToolOutcome | None:
        """Record the run's labels before a commit is decided. A new call whose labels cannot be
        recorded is refused; one already in the ledger is only answered from it."""
        from .agent_loop import ToolOutcome

        try:
            self._carry_taint(ctx, labels)
        except Exception as error:  # noqa: BLE001 - fail closed: nothing was sent
            try:
                if adapter.already_committed(ctx, key):
                    return None
            except Exception:  # noqa: BLE001 - a key that cannot be looked up is a new call
                pass
            if isinstance(error, Forbidden):
                refusal, status = _refusal_for(error)
                return ToolOutcome(refusal=refusal, http_status=status)
            text = "The run's taint labels could not be recorded; nothing was sent."
            return ToolOutcome(refusal=Refusal(UNAVAILABLE, text))
        return None

    # -- the tool executor
    def preview(
        self, spec, arguments, *, run_id, as_of_cursor=None, root_run_id=None, live=None,
        taint_labels=(),
    ) -> ToolOutcome:  # fmt: skip
        from .agent_loop import ToolOutcome

        adapter, ctx = self._call(spec, run_id, root_run_id, live)
        labels = None
        try:
            if taint_labels:
                self._carry_taint(ctx, taint_labels)
            shown = preview_call(adapter, ctx, arguments, as_of_cursor)
            if shown["refusal"] is not None:
                return ToolOutcome(
                    refusal=refusal_of(shown["refusal"]),
                    effect_summary=shown["effect_summary"],
                    as_of_cursor_out=shown["as_of_cursor"],
                )
            labels = tuple(sorted(self._labels(ctx)))
        except Exception as error:  # noqa: BLE001 - fail closed: a preview sends nothing
            refusal, status = _refusal_for(error)
            refusal = refusal or Refusal(UNAVAILABLE, "The external tool could not be checked.")
            return ToolOutcome(refusal=refusal, http_status=status)
        return ToolOutcome(
            preview_digest=shown["preview_digest"],
            effect_summary=shown["effect_summary"],
            as_of_cursor_out=shown["as_of_cursor"],
            expires_at=shown["expires_at"],
            taint_labels=labels,
        )

    def commit(
        self, spec, arguments, *, preview_digest, idempotency_key, run_id, root_run_id=None,
        live=None, taint_labels=(),
    ) -> ToolOutcome:  # fmt: skip
        """A refusal is definite except where the outcome says ``unknown``, as it does while the
        first request under the key is still at work. Asking again under the same key is then
        safe: the adapter answers from the ledger and never sends twice."""
        from .agent_loop import ToolOutcome

        adapter, ctx = self._call(spec, run_id, root_run_id, live)
        if taint_labels:
            refused = self._carry_for_commit(adapter, ctx, idempotency_key, taint_labels)
            if refused is not None:
                return refused
        maybe_sent, worst = True, frozenset()
        try:
            done = commit_call(adapter, ctx, arguments, preview_digest, idempotency_key)
        except CallInProgress as error:  # not settled: the first request may yet succeed
            outcome = ToolOutcome(refusal=error.refusal, http_status=503, certainty=UNKNOWN)
        except Exception as error:  # noqa: BLE001 - fail closed, and never the error's own text
            refusal, status = _refusal_for(error)
            if adapter.maybe_sent and (refusal is None or refusal.code != TOOL_CALL_UNCERTAIN):
                # The ledger failed after the send: neither the outcome nor its taint is certain,
                # whatever the ledger's own refusal says.
                refusal, worst = None, frozenset({MALFORMED_LABEL})
            if refusal is None:
                text = "Nothing says whether the external call took effect."
                refusal = Refusal(TOOL_CALL_UNCERTAIN, text)
                outcome = ToolOutcome(refusal=refusal, certainty=UNKNOWN)
            else:
                maybe_sent = refusal.code == TOOL_CALL_UNCERTAIN
                if isinstance(error, ToolRefused):
                    refusal = adapter.whole(error)
                outcome = ToolOutcome(refusal=refusal, http_status=status)
        else:
            if "result" in done:
                outcome = ToolOutcome(output=done["result"], preview_digest=preview_digest)
            else:  # the first request under this key is still at work
                refusal = Refusal(done["code"], done["detail"])
                outcome = ToolOutcome(refusal=refusal, http_status=503, certainty=UNKNOWN)
        try:
            labels = self._labels(ctx)
        except Exception:  # noqa: BLE001 - labels that cannot be read are the worst ones
            labels = frozenset({MALFORMED_LABEL} if maybe_sent else ())
        return replace(outcome, taint_labels=tuple(sorted(labels | worst)))

    def read(self, spec, arguments, **_kw) -> ToolOutcome:
        return self.direct(spec, arguments)

    def direct(self, spec, arguments, **_kw) -> ToolOutcome:
        from .agent_loop import ToolOutcome

        text = f"{spec.name} must be previewed and committed, never called."
        return ToolOutcome(refusal=Refusal("preview_required", text))


def _refusal_for(error: Exception) -> tuple[Refusal | None, int | None]:
    """The refusal a known error stands for, with its HTTP status; ``None`` for any other."""
    if isinstance(error, ToolRefused):
        return error.refusal, 409
    if isinstance(error, McpRefused):
        return Refusal(error.code, str(error)), 409
    if isinstance(error, Forbidden):
        return Refusal("forbidden", "This agent may not use external tools here."), 403
    if isinstance(error, NotFound):
        return Refusal("not_found", "The project or tool was not found."), 404
    return None, None


__all__ = [
    "ExternalMcpTools",
    "LiveRun",
    "external_name",
    "is_external",
    "plain_text",
    "refusal_of",
    "taint_refusal",
]
