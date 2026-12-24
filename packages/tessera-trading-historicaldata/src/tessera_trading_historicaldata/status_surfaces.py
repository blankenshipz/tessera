"""Read-only surfaces for the vendor archive status (``status.py``), Trading-scoped.

Exposed only through the Trading plugin entry points core reads in
``tessera_control.trading_plugins`` (core never imports this package):

* ``tessera.trading.routers`` -> :func:`build_router`:
  ``GET /trading/data/historicaldata/archive-status``. ``data:read`` (or a human of the
  instance); credentials are checked first (401/403 whether or not trading is on), then it
  refuses with ``trading_module_disabled`` until the module is enabled.
* ``tessera.trading.mcp_tools`` -> :func:`register_status_tools`: the
  ``tessera_trading_historicaldata_archive_status`` tool (``data:read``); registers nothing
  outside the trading scope.
* ``tessera.trading.cli`` -> :func:`add_parser`: ``tessera trading historicaldata-status
  <archive-path> [--state-dir DIR]``, run locally by the operator on their own path. Like the
  securitymaster CLI it loads the instance's enabled modules from ``--state-dir`` (default
  ``$TESSERA_STATE_DIR`` or ``.``) and refuses with ``trading_module_disabled`` unless the
  trading module is enabled there. Unlike the control service it records no
  ``research_module.activation_skipped`` audit row for a module that cannot activate
  (``audit_skips=False``), so the verb writes nothing to the state database.

The route and tool take **no path**: they read only the ``local_root`` the operator set for
the ``trading.historicaldata.archive`` connector in ``research-data.json``, so a caller cannot
point them at another directory, and the answer never echoes that root. Only one status read
runs at a time per process (hashing a whole library is slow); a second gets
``archive_status_busy``. Nothing here writes: no idempotency key, event or state.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute, RefusalOut
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.tool_registry_mcp_table import McpToolDecl

from ._common import trading_scope_problem
from .archive import HistoricalDataArchiveConnector
from .status import ArchiveStatusError, archive_status, render_json

PREFIX = "/trading/data/historicaldata"
STATUS_PATH = "/archive-status"
ARCHIVE_CONNECTOR_ID = HistoricalDataArchiveConnector.connector_id
STATUS_TOOL_SCOPES = {"tessera_trading_historicaldata_archive_status": "data:read"}
CONFLICT_CODES = {
    "trading_module_disabled": "the trading module is not enabled on this instance",
    "data_not_configured": "the operator has not configured research data",
    "data_config_invalid": "research-data.json is unsafe or invalid",
    "archive_not_configured": "the operator config sets no local_root for " + ARCHIVE_CONNECTOR_ID,
    "archive_missing": "the configured archive root is not an existing directory",
    "archive_unreadable": "a folder in the configured archive cannot be listed",
    "manifest_missing": "no manifest.json under the configured archive root",
    "archive_status_busy": "another archive status read is running; retry later",
}
_BUSY = threading.Lock()


def _configured_root(config: Any) -> str:
    entry = config.connectors.get(ARCHIVE_CONNECTOR_ID)
    root = None if entry is None else entry.settings.get("local_root")
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise ArchiveStatusError("archive_not_configured", CONFLICT_CODES["archive_not_configured"])
    return root


def operator_archive_status(config: Any) -> dict[str, Any]:
    """The status of the operator-configured archive (``ArchiveStatusError`` otherwise)."""
    root = _configured_root(config)
    if not _BUSY.acquire(blocking=False):
        raise ArchiveStatusError("archive_status_busy", CONFLICT_CODES["archive_status_busy"])
    try:
        return archive_status(root)
    finally:
        _BUSY.release()


# -- HTTP ----------------------------------------------------------------------------------


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ManifestOut(_Out):
    path: str
    sha256: str | None
    bytes: int | None
    state: Literal["ok", "invalid"]
    problem: str | None
    entries: int


class FileOut(_Out):
    path: str
    status: Literal[
        "ok",
        "missing",
        "digest_mismatch",
        "outside_root",
        "extra",
        "invalid_name",
        "invalid_entry",
        "unreadable",
        "special_file",
    ]
    expected_sha256: str | None
    actual_sha256: str | None
    expected_bytes: int | None
    actual_bytes: int | None


class DatasetOut(_Out):
    files: int
    unverified_files: int
    rows: int
    symbols: int
    first_date: str | None
    last_date: str | None


class SymbolsCsvOut(_Out):
    present: bool
    status: Literal[
        "ok",
        "missing",
        "digest_mismatch",
        "outside_root",
        "extra",
        "invalid_entry",
        "unreadable",
        "special_file",
    ]


class YearOut(_Out):
    """Counts are null when ``state`` is ``calendar_out_of_range``; lifecycle counts are also
    null for ``day_by_date``."""

    state: Literal["ok", "calendar_out_of_range"]
    lifecycles: int | None
    listed_lifecycles: int | None
    delisted_lifecycles: int | None
    priced_rows: int | None
    missing_sessions: int | None
    missing_days: int | None
    event_only_sessions: int | None
    non_session_rows: int | None
    non_session_priced_rows: int | None
    declared_missing_days: int | None
    declared_and_missing: int | None
    declared_not_missing: int | None
    declared_not_observable: int | None
    declared_event_only_days: int | None
    event_only_and_missing: int | None
    missing_not_declared: int | None


class YearlyDatasetOut(_Out):
    files: int
    unverified_files: int
    unusable_files: int
    undated_rows: int
    years: dict[str, YearOut]


class YearlyDatasetsOut(_Out):
    day_by_symbol: YearlyDatasetOut
    day_by_date: YearlyDatasetOut


class DeclaredDayProblemOut(_Out):
    manifest: str
    problem: str


class CoverageByYearOut(_Out):
    state: Literal["ok", "calendar_out_of_range"]
    calendar_start: str
    calendar_end: str
    declared_day_problems: list[DeclaredDayProblemOut]
    datasets: YearlyDatasetsOut


class ConflictListingOut(_Out):
    manifest: str
    sha256: str
    bytes: int


class ManifestConflictOut(_Out):
    path: str
    listings: list[ConflictListingOut]


class ArchiveStatusOut(_Out):
    state: Literal["ok", "mismatch"]
    manifests: list[ManifestOut]
    counts: dict[str, int]
    files: list[FileOut]
    files_truncated: bool
    coverage: dict[str, DatasetOut]
    coverage_by_year: CoverageByYearOut
    manifest_conflicts: list[ManifestConflictOut]
    manifest_conflicts_truncated: bool
    symbols_csv: SymbolsCsvOut


def _gate() -> None:
    problem = trading_scope_problem()
    if problem is not None:
        raise Conflict(f"trading_module_disabled: {problem}")


def _store(request: Request):
    return request.app.state.research_data


Store = Annotated[Any, Depends(_store)]
_RESPONSES: dict[int | str, dict[str, Any]] = {
    409: {
        "model": RefusalOut,
        "description": "Conflict. Codes: "
        + "; ".join(f"`{code}`: {text}" for code, text in CONFLICT_CODES.items()),
    }
}


def build_router() -> APIRouter:
    router = APIRouter(
        prefix=PREFIX,
        route_class=CodedErrorRoute,
        tags=["trading-historicaldata", "experimental"],
    )

    @router.get(STATUS_PATH, response_model=ArchiveStatusOut, responses=_RESPONSES)
    def archive_status_route(actor: Actor, store: Store) -> dict[str, Any]:
        """Manifest verification and coverage counts for the operator-configured vendor
        archive: hashes and counts only, never row content. Takes no path. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        _gate()
        config = store.data_config()
        try:
            return operator_archive_status(config)
        except ArchiveStatusError as error:
            raise Conflict(f"{error.code}: {error.detail}") from None

    # Route access (ADR 0202): the handler authorizes ``read`` (data:read agents and people).
    declare_routes(router, {"GET " + PREFIX + STATUS_PATH: "read"})
    return router


# -- MCP -----------------------------------------------------------------------------------


def register_status_tools(server, client, actions: frozenset[str] | None = None) -> list[str]:
    """Register the status tool when ``data:read`` is held; nothing outside trading scope."""
    if trading_scope_problem() is not None:
        return []
    from mcp.types import ToolAnnotations

    held = actions if actions is not None else frozenset(STATUS_TOOL_SCOPES.values())
    name = "tessera_trading_historicaldata_archive_status"
    if STATUS_TOOL_SCOPES[name] not in held:
        return []
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(annotations=read)
    async def tessera_trading_historicaldata_archive_status() -> dict[str, Any]:
        """Verify the operator's HistoricalData archive against its manifests and count its
        coverage. ``files`` lists (up to 1000, then ``files_truncated``) every file that is
        ``missing``, ``digest_mismatch``, ``outside_root`` (reached through a symlink, never
        read), ``extra`` (on disk, in no manifest), ``invalid_name`` (name not echoed),
        ``invalid_entry`` (no bytes or sha256), ``unreadable`` or ``special_file``, with
        expected and actual SHA-256; ``coverage`` gives per dataset files, rows, symbols and
        first/last date; ``coverage_by_year`` audits the daily files per year against the
        U.S. exchange calendar (lifecycles, delisted lifecycles, priced rows, missing
        sessions, non-session rows, and the missing days the manifests declare; a year the
        calendar does not cover is ``calendar_out_of_range`` with null counts);
        ``manifest_conflicts`` lists files that manifests list with different digests, which
        makes ``state`` ``mismatch``; ``symbols_csv`` says whether the vendor's lifecycle
        table is there (``present`` false: a partial sample, even when ``state`` is ``ok``).
        Hashes and counts only; reads only the operator-configured archive; changes nothing.
        """
        return await client.research_get(PREFIX + STATUS_PATH, None, {})

    return [name]


# Tool registry declarations (ADR 0201) for core's fail-closed MCP registry check.
register_status_tools.mcp_tool_declarations = {
    "tessera_trading_historicaldata_archive_status": McpToolDecl(
        "trading_data_tools", "data:read", "GET", PREFIX + STATUS_PATH, "read"
    ),
}


# -- CLI -----------------------------------------------------------------------------------


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "historicaldata-status",
        help="verify a local HistoricalData archive against its manifests (read-only)",
    )
    command.add_argument("archive_path", type=Path, help="the local archive root")
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    command.add_argument(
        "--max-listed", type=int, default=1000, help="list at most this many problem files"
    )
    command.set_defaults(handler=run)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Local and read-only: the operator names their own archive path. Exit 0 when every
    file verifies, 1 on any mismatch, 2 when the trading module is not enabled for the
    instance at ``--state-dir`` or the archive or its manifest is missing."""
    from tessera_control.trading_plugins import configure_for_state

    state_dir = getattr(arguments, "state_dir", None)
    state = Path(state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
    configure_for_state(state, audit_skips=False)  # read-only: no activation-skip audit row
    problem = trading_scope_problem()
    if problem is not None:
        print(f"trading_module_disabled: {problem}", file=sys.stderr)
        return 2
    try:
        status = archive_status(arguments.archive_path, max_listed=arguments.max_listed)
    except ArchiveStatusError as error:
        print(f"{error.code}: {error.detail}", file=sys.stderr)
        return 2
    sys.stdout.write(render_json(status))
    return 0 if status["state"] == "ok" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
