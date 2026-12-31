"""Public plugin hooks for the Trading research module (ADR 0192).

Trading code ships as separate distributions (``tessera-trading``, the vendor-data
wrappers, the security master) and registers under four entry-point groups that core reads
only here:

* ``tessera.trading.connectors``: connector classes for the data API (ADR 0199);
* ``tessera.trading.routers``: a zero-argument callable returning a FastAPI ``APIRouter``;
* ``tessera.trading.mcp_tools``: ``register(server, client, actions) -> list[str]``;
* ``tessera.trading.cli``: ``add_parser(subcommands)``, adding one command under
  ``tessera trading`` whose parser sets a ``handler`` default.

Connectors are listed only while the ``trading`` research module is registered on the instance
(the registry is read from the instance's own database on every call), so installing a
distribution never makes a connector runnable by itself. Routers, MCP tools and commands are
mounted when installed, because a server cannot add them after enabling a module without a
restart; each route and command refuses at use with ``trading_module_disabled`` until the module
is enabled, and a tool set registers nothing while it is not (the plugins do this themselves,
and the tests here pin it). A plugin that fails to load is skipped and listed in
:func:`trading_plugin_report`, never fatal. Plugins use only public interfaces: on the control
side ``ResearchDataStore`` (``authorize``, ``data_config``, ``storage``, ``database_path``,
``state_dir``), the ``trading_data_delegation`` module, :func:`configure_for_state`,
:func:`open_research_data`, :func:`control_state_held` and :func:`locked_plan_extension` here,
and ``sealed_windows.read_ceiling`` (required of any plugin read that opens a connector log
directly, ADR 0345); on the MCP side ``ControlClient.research_get`` and ``research_post``.
``tests/test_plugin_public_surface.py`` pins the modules a Trading package may import and
refuses any underscore name.

Trading is optional at three levels. (1) Not installed: no entry point exists, so nothing is
mounted, listed or added, and core never imports a Trading package. (2) Installed but not
enabled on the instance (the default): connectors are not listed and every route, tool and
command refuses with ``trading_module_disabled``. (3) A deployment-wide off switch: with
``TESSERA_TRADING_PLUGINS=off`` (also ``0``, ``false``, ``no``, ``disabled``) no plugin is
loaded at all, even when installed and enabled; restart the process to change it.

An editable install runs the checkout's current code but keeps the entry points recorded when it
was installed, so a plugin the checkout added since would be missing. For an installed
``tessera-trading*`` distribution that is editable, the plugins are therefore the ones its
checkout's ``pyproject.toml`` declares (:func:`_checkout_declarations`). A checkout that is not
installed still registers nothing.
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import re
import sys
import tomllib
import weakref
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

TRADING_MODULE_ID = "tessera.trading"
CONNECTORS_GROUP = "tessera.trading.connectors"
ROUTERS_GROUP = "tessera.trading.routers"
MCP_TOOLS_GROUP = "tessera.trading.mcp_tools"
CLI_GROUP = "tessera.trading.cli"
GROUPS = (CONNECTORS_GROUP, ROUTERS_GROUP, MCP_TOOLS_GROUP, CLI_GROUP)
DISABLE_ENV = "TESSERA_TRADING_PLUGINS"
_OFF = frozenset({"off", "0", "false", "no", "disabled"})
_LOG = logging.getLogger(__name__)
# Router plugins that loaded but failed to mount, by name -> exception class (never the message).
_MOUNT_FAILURES: dict[str, str] = {}
# What the control API answered, while a process that has no module registry of its own (a
# separate ``tessera-mcp``) registers tool sets. None: this process's registry decides.
_CONTROL_ANSWER: ContextVar[bool | None] = ContextVar("tessera_trading_enabled", default=None)


@dataclass(frozen=True)
class LoadedPlugin:
    group: str
    name: str
    value: str
    plugin: Any | None
    error: str | None = None


def plugins_disabled() -> bool:
    """True when the deployment switched every Trading plugin off (``TESSERA_TRADING_PLUGINS``)."""
    return os.environ.get(DISABLE_ENV, "").strip().lower() in _OFF


def trading_enabled() -> bool:
    """True when the trading module is registered on this instance.

    While :func:`register_trading_mcp_tools` runs with ``enabled`` given, that answer (the
    control API's) is used instead of this process's registry."""
    answered = _CONTROL_ANSWER.get()
    if answered is not None:
        return answered
    try:
        from .research_modules import module_ids
    except Exception:  # noqa: BLE001 - a broken registry means out of scope
        return False
    return TRADING_MODULE_ID in module_ids()


@contextmanager
def _control_answered(enabled: bool | None) -> Iterator[None]:
    token = _CONTROL_ANSWER.set(enabled)
    try:
        yield
    finally:
        _CONTROL_ANSWER.reset(token)


def _normalized(name: Any) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "")).lower()


def _checkout_directory(dist: Any) -> Path | None:
    """The project directory an editable install runs from, or None for any other install."""
    recorded = json.loads(dist.read_text("direct_url.json") or "{}")
    if recorded.get("dir_info", {}).get("editable") is True:
        url = urlsplit(recorded["url"])
        return Path(url2pathname(url.path)) if url.scheme == "file" else None
    # A source tree on the path with its own egg-info: ``<project>/src/<name>.egg-info``.
    source = Path(dist.locate_file(""))
    return source.parent if source.name == "src" else None


@lru_cache(maxsize=8)
def _checkout_declarations(path: tuple[str, ...]) -> Mapping[str, Mapping[str, Mapping[str, str]]]:
    """``{distribution: {group: {name: value}}}`` from the ``pyproject.toml`` of each editable
    ``tessera-trading*`` install on ``path`` (``sys.path``).

    Read once per process, like the code it names: a later change needs a restart. A
    distribution whose checkout cannot be read, or names another project, is left out and keeps
    its installed metadata."""
    found: dict[str, Mapping[str, Mapping[str, str]]] = {}
    seen: set[str] = set()
    for dist in importlib.metadata.distributions(path=list(path)):
        name = ""
        try:
            name = _normalized(dist.metadata["Name"])
            if name in seen or not (name + "-").startswith("tessera-trading-"):
                continue
            seen.add(name)  # the first on the path is the installed one, as importlib has it
            directory = _checkout_directory(dist)
            if directory is None:
                continue
            text = (directory / "pyproject.toml").read_text(encoding="utf-8")
            project = tomllib.loads(text)["project"]
            if _normalized(project["name"]) != name:
                continue
            declared = project.get("entry-points", {})
            found[name] = {group: dict(declared.get(group, {})) for group in GROUPS}
        except Exception as failure:  # noqa: BLE001 - unreadable metadata must not stop the host
            _LOG.warning(
                "checkout of %r not read, using its installed entry points (%s)",
                name,
                type(failure).__name__,
            )
    return found


def _entry_points(group: str) -> Any:
    """Entry points of one group (a seam tests patch): the installed ones, except that an
    editable Trading install answers with what its checkout declares now."""
    installed = importlib.metadata.entry_points(group=group)
    checkouts = _checkout_declarations(tuple(sys.path))
    if not checkouts:
        return installed
    entries = [
        entry
        for entry in installed
        if entry.dist is None or _normalized(entry.dist.name) not in checkouts
    ]
    for declared in checkouts.values():
        entries += [
            importlib.metadata.EntryPoint(name, value, group)
            for name, value in declared[group].items()
        ]
    return entries


def load_plugins(group: str) -> tuple[LoadedPlugin, ...]:
    """The loaded plugins of one trading group. Connectors need the module enabled."""
    if group not in GROUPS:
        raise ValueError(f"not a trading plugin group: {group!r}")
    if plugins_disabled():
        return ()
    if group == CONNECTORS_GROUP and not trading_enabled():
        return ()
    found: list[LoadedPlugin] = []
    for entry in sorted(_entry_points(group), key=lambda item: item.name):
        try:
            found.append(LoadedPlugin(group, entry.name, entry.value, entry.load()))
        except Exception as failure:  # noqa: BLE001 - a broken plugin must not break the host
            found.append(LoadedPlugin(group, entry.name, entry.value, None, type(failure).__name__))
    return tuple(found)


def trading_plugin_report() -> list[dict[str, Any]]:
    """Name, group and load error of every trading plugin (secret-free; for status reads)."""
    return [
        {
            "group": item.group,
            "name": item.name,
            "error": item.error
            or (_MOUNT_FAILURES.get(item.name) if item.group == ROUTERS_GROUP else None),
        }
        for group in GROUPS
        for item in load_plugins(group)
    ]


def trading_connectors() -> list[tuple[str, type | None, str | None]]:
    """(id, class or None, error) for trading connectors, like ``available_connectors``."""
    from .connector_kit import Connector

    found: list[tuple[str, type | None, str | None]] = []
    for item in load_plugins(CONNECTORS_GROUP):
        loaded = item.plugin
        if loaded is None:
            found.append((item.name, None, item.error))
        elif isinstance(loaded, type) and issubclass(loaded, Connector):
            found.append((getattr(loaded, "connector_id", item.name), loaded, None))
        else:
            found.append((item.name, None, "TypeError"))
    return found


def mount_trading_routers(app: Any) -> list[str]:
    """Include each installed trading router on ``app``; returns the names mounted."""
    mounted: list[str] = []
    for item in load_plugins(ROUTERS_GROUP):
        if item.plugin is None:
            continue
        try:
            router = item.plugin()
            app.include_router(router)
        except Exception as failure:  # noqa: BLE001 - one bad plugin must not stop the server
            _MOUNT_FAILURES[item.name] = f"mount:{type(failure).__name__}"
            _LOG.warning("trading router %r not mounted (%s)", item.name, type(failure).__name__)
            continue
        _MOUNT_FAILURES.pop(item.name, None)
        mounted.append(item.name)
    return mounted


# Tool registry declarations (ADR 0201) of the trading tools registered on each server, from
# each tool set's ``mcp_tool_declarations`` attribute (``{name: McpToolDecl}``). Keyed by the
# server, so one server's declarations never satisfy another server's registry check.
_MCP_DECLARATIONS: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()


def _server_tool_names(server: Any) -> set[str]:
    manager = getattr(server, "_tool_manager", None)
    if manager is None:
        return set()
    return {tool.name for tool in manager.list_tools()}


def _remove_tools(server: Any, names: set[str]) -> None:
    for name in sorted(names):
        try:
            server.remove_tool(name)
        except Exception:  # noqa: BLE001 - the registry check still fails closed on a leftover
            pass


def trading_mcp_tools_installed() -> bool:
    """True when a loadable trading tool set is installed and not switched off."""
    return any(item.plugin is not None for item in load_plugins(MCP_TOOLS_GROUP))


def register_trading_mcp_tools(
    server: Any, client: Any, actions: frozenset[str], *, enabled: bool | None = None
) -> list[str]:
    """Register each installed trading tool set for the scopes the credential holds.

    ``enabled`` is whether the control API reports the module active. A separate ``tessera-mcp``
    process must pass it: its own registry is always empty. None asks this process's registry.
    It only decides what is listed; each route still refuses ``trading_module_disabled`` at use.

    A tool set that raises is skipped and any tools it registered before failing are removed,
    so the server starts without that plugin. A registered tool whose tool set does not declare
    it stays undeclared, so the MCP server's registry check refuses to start (fail closed)."""
    names: list[str] = []
    declarations: dict[str, Any] = {}
    if enabled is False:
        return names
    for item in load_plugins(MCP_TOOLS_GROUP):
        if item.plugin is None:
            continue
        before = _server_tool_names(server)
        try:
            with _control_answered(enabled):
                registered = list(item.plugin(server, client, actions) or [])
        except Exception:  # noqa: BLE001
            _remove_tools(server, _server_tool_names(server) - before)
            continue
        declared = getattr(item.plugin, "mcp_tool_declarations", None) or {}
        for name in registered:
            if name in declared:
                declarations[name] = declared[name]
        names.extend(registered)
    try:
        _MCP_DECLARATIONS[server] = declarations
    except TypeError:  # not weak-referenceable: nothing to record for a registry check
        pass
    return names


def plugin_mcp_declarations(server: Any = None) -> dict[str, Any]:
    """The registry declarations of the trading tools registered on ``server`` (none for a
    server no trading tool set was registered on, or when no server is given)."""
    if server is None:
        return {}
    try:
        return dict(_MCP_DECLARATIONS.get(server, {}))
    except TypeError:
        return {}


def add_trading_cli(subcommands: Any) -> None:
    """Add ``tessera trading`` with one sub-command per installed plugin (none installed,
    no command)."""
    plugins = [item for item in load_plugins(CLI_GROUP) if item.plugin is not None]
    if not plugins:
        return
    trading = subcommands.add_parser("trading", help="Trading module tools (owner)")
    areas = trading.add_subparsers(dest="trading_area", required=True)
    for item in plugins:
        try:
            item.plugin(areas)
        except Exception:  # noqa: BLE001
            continue


def run_trading_cli(arguments: Any) -> int:
    handler = getattr(arguments, "handler", None)
    if handler is None:
        return 2
    return int(handler(arguments))


def configure_for_state(state_dir: Any, *, audit_skips: bool = True) -> None:
    """Load the instance's enabled modules from its state directory (for plugin CLIs that run
    on the control host without ``tessera serve``). ``audit_skips=False`` writes no
    ``research_module.activation_skipped`` audit row for a module that cannot activate."""
    from .research_modules import configure_modules
    from .store import _database_path

    configure_modules(database_path=_database_path(state_dir), audit_skips=audit_skips)


def open_research_data(state_dir: Any) -> Any:
    """The instance's ``ResearchDataStore`` for a plugin CLI on the control host: the same
    ``data_config()``, ``storage()`` (the operator's configured provider, never a silent local
    fallback) and ``database_path`` the plugin's routes use."""
    from .research_data_commands import ResearchDataStore

    return ResearchDataStore(Path(state_dir))


def control_state_held(database_path: Any) -> bool:
    """Whether decisions are disabled because the control state is held after a restore. Without
    a control database there is nothing to hold; one that cannot be read counts as held."""
    if database_path is None:
        return False
    from .store import _connect

    try:
        path = Path(database_path)
        if not path.exists():
            return False
        connection = _connect(path)
        try:
            row = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
        finally:
            connection.close()
        return row is None or row["state"] != "active"
    except Exception:  # noqa: BLE001 - fail closed
        return True


def locked_plan_extension(
    database_path: Any, module_id: str = TRADING_MODULE_ID
) -> Mapping[str, Any] | None:
    """The module's own extension of the locked plan its instance config names
    (``experiment_ref``), or None when there is no database or the config names no plan (a
    ``data_only`` config, say). A readable plan without the module's extension answers ``{}``.
    Raises ``Conflict(plan_unreadable)`` for a plan that cannot be read (superseded, missing)."""
    from .research_experiments import check_experiment_binding
    from .research_module_state import get_state
    from .research_modules import module_namespace
    from .store import Conflict, _connect

    path = Path(database_path)
    if not path.exists():
        return None
    connection = _connect(path)
    try:
        config = (get_state(connection, module_id) or {}).get("config") or {}
        ref = config.get("experiment_ref") if isinstance(config, Mapping) else None
        if not isinstance(ref, str) or "@" not in ref:
            return None
        experiment_id, plan_digest = ref.split("@", 1)
        try:
            version = check_experiment_binding(connection, experiment_id, plan_digest)
            extensions = json.loads(version["content_json"]).get("extensions") or {}
            extension = extensions.get(module_namespace(module_id))
        except (Conflict, ValueError, TypeError, AttributeError) as error:
            raise Conflict(
                f"plan_unreadable: the module's locked plan cannot be read: {error}"
            ) from None
    finally:
        connection.close()
    return extension if isinstance(extension, Mapping) else {}
