"""Third-party MCP connector tools for an agent host that has only the control plane's address.

``RemoteExternalMcpTools`` has the interface of ``external_mcp_tools.ExternalMcpTools``, over the
agent routes of ``tessera_control.agent_external_mcp_api``. Nothing is decided here: the control
plane checks the grant, the approval, the taint and the guards of every preview and every commit.

* A preview that gets no readable answer is a definite refusal: a preview sends nothing.
* A commit that gets no readable answer is unknown. It is never sent again from here; the loop may
  ask again under the same key, which the control plane answers from its ledger.
* Text of a transport error is never shown, because it could hold a credential.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

from tessera_control.agent_tool_preview import Evaluation
from tessera_control.involvement import HANDS_ON, LEVELS
from tessera_control.mcp_broker_adapter import ApprovalRefusal, mount_connector
from tessera_control.mcp_idempotency import TOOL_CALL_UNCERTAIN
from tessera_control.mcp_taint_rules import MALFORMED_LABEL, normalize_labels
from tessera_control.tool_registry import Refusal, ToolRegistry
from tessera_control.tool_registry_loader import ManifestRefused

from .agent_loop import ToolOutcome, _answer_certainty, _refusal_body
from .agent_policy import DEFINITELY_NOT_SENT, DEFINITELY_REFUSED, UNKNOWN
from .external_mcp_tools import UNAVAILABLE, LiveRun, LiveRunReader, is_external, plain_text

LISTING_FAILED = "external_tools_unlisted"
LISTING_MALFORMED = "external_tools_malformed"
_GUARDS = ("killed", "stopped", "paused", "over_budget")


class _DecidedElsewhere:
    """The handler of a mounted tool. The registry needs one; it refuses whatever it is asked."""

    def for_tool(self, _name: str) -> _DecidedElsewhere:
        return self

    def evaluate(self, _ctx: Any, _arguments: Mapping[str, Any]) -> Evaluation:
        refusal = Refusal(UNAVAILABLE, "The control plane decides external calls, not this host.")
        return Evaluation(None, "Nothing was sent.", refusal)


def _not_sent(detail: str, code: str = UNAVAILABLE) -> ToolOutcome:
    return ToolOutcome(refusal=Refusal(code, detail), certainty=DEFINITELY_NOT_SENT)


def _uncertain(labels: Any = None) -> ToolOutcome:
    """The call may have been made, so the run may hold its content: the worst label is added."""
    known = frozenset() if labels is None else normalize_labels(labels)
    return ToolOutcome(
        refusal=Refusal(TOOL_CALL_UNCERTAIN, "Nothing says whether the external call took effect."),
        certainty=UNKNOWN,
        taint_labels=tuple(sorted(known | {MALFORMED_LABEL})),
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _refusal(status: int, answer: Any) -> Refusal:
    """The refusal of an error answer, with the approval that it names, if any."""
    found = _refusal_body(status, answer)
    approval = _text(answer.get("approval_id")) if isinstance(answer, dict) else None
    if approval is None:
        return found
    return ApprovalRefusal(
        found.code,
        found.detail,
        approval,
        _text(answer.get("owner_decision_request_id")),
        _text(answer.get("expires_at")),
    )


class RemoteExternalMcpTools:
    """The external tools of one hosted agent in one project, as a ``ToolExecutor``.

    ``transport`` is the host's own (``HttpControlTransport``), with the agent's credential.
    ``commit_transport`` makes the commits, and has to wait longer than the control plane waits for
    its broker; without it they use ``transport``. ``warn`` is told a code when the tools cannot be
    listed; the agent then has none."""

    def __init__(
        self,
        transport: Any,
        project_id: str,
        agent: str,
        *,
        commit_transport: Any = None,
        warn: Callable[[str], None] = lambda _code: None,
    ) -> None:
        self._transport, self.project_id, self._agent = transport, project_id, agent
        self._commit_transport = transport if commit_transport is None else commit_transport
        self._warn = warn
        self._base = f"/projects/{quote(project_id, safe='')}/agent-external-tools"
        self.descriptions: dict[str, str] = {}
        self.refused: dict[str, str] = {}

    # -- mounting
    def mount(self, registry: ToolRegistry) -> tuple[str, ...]:
        """Offer the granted tools in the agent's own ``registry``, in place of those mounted
        before. A listing that fails or cannot be read mounts nothing at all."""
        self._withdraw(registry)
        try:
            status, _, body = self._transport.request("GET", self._base, None, None)
        except Exception:  # noqa: BLE001 - its text could hold a credential
            status, body = None, None
        if status != 200:
            self._warn(LISTING_FAILED)
            return ()
        try:
            if body["project_id"] != self.project_id:
                raise ValueError("another project")
            refused = {str(slug): str(code) for slug, code in body["refused"].items()}
            for offered in body["offered"]:
                try:
                    document = mount_connector(registry, _DecidedElsewhere(), offered)
                except ManifestRefused as error:
                    refused[offered["connector"]["slug"]] = error.code
                    continue
                told = document.meta["descriptions"]
                self.descriptions |= {e.name: plain_text(told[e.name]) for e in document.tools}
            self.refused = refused
        except Exception:  # noqa: BLE001 - fail closed: part of a bad listing is not used
            self._withdraw(registry)
            self._warn(LISTING_MALFORMED)
            return ()
        return tuple(sorted(self.descriptions))

    def _withdraw(self, registry: ToolRegistry) -> None:
        for module in {s.module for s in registry.specs().values() if is_external(s.entry)}:
            registry.withdraw_module(module)
        self.descriptions, self.refused = {}, {}

    # -- the call
    def _facts(self, run_id: str, root: str, live: LiveRun | None, labels: Any) -> dict[str, Any]:
        """The live facts on the wire. Whatever is not plainly clear is sent as the strictest."""
        level = None if live is None else live.involvement_level
        return {
            "run_id": run_id,
            "root_run_id": root,
            "agent": self._agent,
            "guards": {
                name: live is None or getattr(live.guards, name) is not False for name in _GUARDS
            },
            "involvement_level": level if level is None or level in LEVELS else HANDS_ON,
            "taint_labels": sorted(normalize_labels(frozenset(labels))),
        }

    def _body(self, spec, arguments, run_id, root_run_id, found, labels) -> dict[str, Any] | None:
        """The part both requests share; ``None`` when ``found`` is not this run of this agent."""
        root = root_run_id or run_id
        if found is not None and (
            (found.run_id, found.root_run_id) != (run_id, root)
            or found.agent not in ("", self._agent)
        ):
            return None
        return {
            "arguments": dict(arguments),
            "tool_sha256": spec.entry.path.rsplit("/", 1)[-1],
            "run": self._facts(run_id, root, found, labels),
        }

    def _path(self, spec: Any, phase: str) -> str:
        return f"{self._base}/{quote(spec.name, safe='')}/{phase}"

    def preview(
        self, spec, arguments, *, run_id, as_of_cursor=None, root_run_id=None,
        live: LiveRunReader | None = None, taint_labels=(),
    ) -> ToolOutcome:  # fmt: skip
        try:
            found = None if live is None else live()
            body = self._body(spec, arguments, run_id, root_run_id, found, taint_labels)
        except Exception:  # noqa: BLE001 - facts that cannot be read vouch for nothing
            found = body = None
        if found is None or body is None:
            return _not_sent("External tools run only inside a live agent run.")
        if as_of_cursor is not None:
            body["as_of_cursor"] = as_of_cursor
        try:
            status, _, answer = self._transport.request(
                "POST", self._path(spec, "preview"), body, None
            )
        except Exception:  # noqa: BLE001 - its text could hold a credential
            status, answer = None, None
        told = answer if isinstance(answer, dict) else {}
        labels = told.get("taint_labels")
        labels = None if labels is None else tuple(sorted(normalize_labels(labels)))
        if type(status) is int and 400 <= status < 500:
            return ToolOutcome(
                refusal=_refusal(status, answer),
                http_status=status,
                certainty=DEFINITELY_REFUSED,
                effect_summary=_text(told.get("effect_summary")),
                as_of_cursor_out=_text(told.get("as_of_cursor")),
                taint_labels=labels,
            )
        digest = _text(told.get("preview_digest"))
        if status != 200 or digest is None:
            return _not_sent("The control plane did not check the external call; nothing was sent.")
        return ToolOutcome(
            preview_digest=digest,
            effect_summary=_text(told.get("effect_summary")),
            as_of_cursor_out=_text(told.get("as_of_cursor")),
            expires_at=_text(told.get("expires_at")),
            taint_labels=labels,
        )

    def commit(
        self, spec, arguments, *, preview_digest, idempotency_key, run_id, root_run_id=None,
        live: LiveRunReader | None = None, taint_labels=(),
    ) -> ToolOutcome:  # fmt: skip
        """Without ``live`` the run has ended, and the call is only looked up: every guard is sent
        as tripped, so the control plane can answer from its ledger but never make the call."""
        try:
            found = None if live is None else live()
            body = self._body(spec, arguments, run_id, root_run_id, found, taint_labels)
        except Exception:  # noqa: BLE001 - facts that cannot be read vouch for nothing
            body = None
        if body is None or (live is not None and found is None):
            return _not_sent("External tools run only inside a live agent run.")
        body["preview_digest"] = preview_digest
        try:
            status, _, answer = self._commit_transport.request(
                "POST", self._path(spec, "commit"), body, idempotency_key
            )
        except Exception:  # noqa: BLE001 - it may have been sent, and its text is not shown
            return _uncertain()
        told = answer if isinstance(answer, dict) else {}
        labels = told.get("taint_labels")
        if status == 200 and "result" in told:
            # An answer without its labels is content of unknown origin.
            return ToolOutcome(
                output=told["result"],
                preview_digest=preview_digest,
                taint_labels=tuple(sorted(normalize_labels(labels))),
            )
        if type(status) is not int:
            return _uncertain()
        certainty = _answer_certainty(status, answer)
        if certainty == UNKNOWN or told.get("certainty") == UNKNOWN:
            return _uncertain(labels)
        refusal = _refusal(status, answer)
        if live is None and refusal.code != TOOL_CALL_UNCERTAIN:
            # The tripped guards may be the only reason, so this does not settle the earlier send.
            return _not_sent("No live run vouches for this call, and its outcome is not recorded.")
        if labels is None and refusal.code == TOOL_CALL_UNCERTAIN:
            labels = (MALFORMED_LABEL,)
        return ToolOutcome(
            refusal=refusal,
            http_status=status,
            certainty=certainty,
            taint_labels=None if labels is None else tuple(sorted(normalize_labels(labels))),
        )

    def read(self, spec, arguments, **_kw) -> ToolOutcome:
        return self.direct(spec, arguments)

    def direct(self, spec, arguments, **_kw) -> ToolOutcome:
        text = f"{spec.name} must be previewed and committed, never called."
        return ToolOutcome(refusal=Refusal("preview_required", text))


__all__ = ["LISTING_FAILED", "LISTING_MALFORMED", "RemoteExternalMcpTools"]
