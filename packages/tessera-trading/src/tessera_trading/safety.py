"""Paper and dry-run safety rules shared by the Trading API routes, MCP tools and commands.

No Trading surface can place an order: there is no broker connection in any Trading package.
Every answer says so (``mode`` and ``live_execution``), and a request that asks for live
execution is refused with ``live_execution_refused`` instead of being quietly answered as paper.

:func:`custody_tier` classifies a data source by its declared licence label before anything
looks at the source. A source whose tier is unknown is handled as licensed, and a licensed source
configured with another data class is refused (``custody_tier_mismatch``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_control.licensed_labels import is_experimental_label, is_licensed_label
from tessera_control.store import Conflict

Mode = Literal["paper", "dry_run"]
CustodyTier = Literal["public", "experimental", "licensed", "unknown"]
MODES: tuple[str, ...] = ("paper", "dry_run")
# An MCP tool argument that exists only to be refused, like the routes' query parameters.
LiveFlag = bool | str | int | float | None
LIVE_EXECUTION_REFUSED = "live_execution_refused"
MODE_INVALID = "mode_invalid"
LIVE_REASON = (
    "Trading is research only: no Trading package has a broker connection or order code, so "
    "only paper and dry_run modes exist."
)
# Arguments that ask for live execution unless they are explicitly false.
LIVE_FLAGS = frozenset(
    {
        "allow_live",
        "execute",
        "live",
        "live_execution",
        "live_trading",
        "place_order",
        "place_orders",
        "submit_order",
        "submit_orders",
    }
)
_FALSE = frozenset({"", "0", "false", "no", "off", "none", "null", "disabled"})
LICENSED_DATA_CLASS = "private_derived"


class LiveExecutionOut(BaseModel):
    """The fixed statement every Trading answer carries."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["disabled"] = "disabled"
    reason: str = LIVE_REASON


class ExecutionRefused(Conflict):
    """A refused mode or execution argument. ``str()`` is ``code: detail``; HTTP status 409."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        """The structured refusal that the MCP tools and the commands return."""
        return {
            "code": self.code,
            "detail": str(self),
            "allowed_modes": list(MODES),
            "live_execution": LiveExecutionOut().model_dump(),
        }


def _name(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_")


def require_paper(arguments: Mapping[str, Any] | Iterable[tuple[str, Any]]) -> None:
    """Refuse any argument that asks for live execution, and any mode that does not exist.

    Takes a mapping or ``(name, value)`` pairs; every pair counts, so a repeated query parameter
    cannot hide one. The caller's value is never echoed."""
    pairs = arguments.items() if isinstance(arguments, Mapping) else arguments
    unknown_mode = False
    for key, value in pairs:
        name, text = _name(key), _name("" if value is None else value)
        if name in LIVE_FLAGS and text not in _FALSE:
            raise ExecutionRefused(LIVE_EXECUTION_REFUSED, f"{name} was requested. {LIVE_REASON}")
        if name == "mode" and text == "live":
            raise ExecutionRefused(
                LIVE_EXECUTION_REFUSED, f"mode live was requested. {LIVE_REASON}"
            )
        if name == "mode" and value is not None and text not in MODES:
            unknown_mode = True
    if unknown_mode:
        raise ExecutionRefused(MODE_INVALID, "mode must be paper or dry_run")


def custody_tier(licence_label: Any) -> CustodyTier:
    """The tier of a declared licence label. Only a declared public label is ``public``."""
    if not isinstance(licence_label, str) or licence_label in {"", "unlabelled"}:
        return "unknown"
    if is_experimental_label(licence_label):
        return "experimental"
    return "licensed" if is_licensed_label(licence_label) else "public"


def custody_problem(tier: CustodyTier, settings: Mapping[str, Any]) -> str | None:
    """Why a source may not be looked at under its configured data class, or None."""
    declared = settings.get("data_class", LICENSED_DATA_CLASS)
    if tier != "public" and declared != LICENSED_DATA_CLASS:
        return "custody_tier_mismatch"
    return None


_GUARDED_MANAGERS = "_trading_guarded_tools"


def guard_tool_arguments(server: Any, names: Iterable[str]) -> None:
    """Check every raw MCP argument of the named tools with :func:`require_paper` before the
    tool runs.

    An MCP server built on the SDK's ``FastMCP`` drops argument names a tool does not declare,
    so ``{"submit-order": true}`` or another undeclared live-execution key would otherwise be
    answered as paper. This check sees the arguments as sent, as a route sees every query
    parameter. Names already declared are checked again by the tool itself.
    """
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        return
    guarded = getattr(manager, _GUARDED_MANAGERS, None)
    if guarded is None:
        guarded = set()
        original = manager.call_tool

        async def call_tool(
            name: str,
            arguments: dict[str, Any],
            context: Any = None,
            convert_result: bool = False,
        ) -> Any:
            if name in guarded and isinstance(arguments, dict):
                try:
                    require_paper(arguments)
                except ExecutionRefused as refusal:
                    from mcp.types import CallToolResult, TextContent

                    payload = refusal.payload()
                    result = CallToolResult(
                        isError=True,
                        content=[TextContent(type="text", text=json.dumps(payload))],
                        structuredContent=payload,
                    )
                    tool = manager.get_tool(name)
                    if convert_result and tool is not None:
                        return tool.fn_metadata.convert_result(result)
                    return result
            return await original(name, arguments, context=context, convert_result=convert_result)

        manager.call_tool = call_tool
        setattr(manager, _GUARDED_MANAGERS, guarded)
    guarded.update(names)
