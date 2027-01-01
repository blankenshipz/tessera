"""Neutral plugin hooks for optional research modules (ADR 0192 and its secondary-modules
amendment).

A research module adds optional support for one field. It ships as separate distributions and
registers its surfaces under three entry-point groups that core reads only here:

* ``tessera.module.routers``: a zero-argument callable returning a FastAPI ``APIRouter``;
* ``tessera.module.mcp_tools``: ``register(server, client, actions) -> list[str]``, with an
  ``mcp_tool_declarations`` attribute (``{name: McpToolDecl}``) naming every tool it registers;
* ``tessera.module.cli``: ``add_parser(subcommands)``, adding commands under
  ``tessera <namespace>`` whose parsers set a ``handler`` default: ``handler(arguments)`` returns
  the exit code, and None means 0.

**Naming.** An entry point is named ``<namespace>`` or ``<namespace>.<plugin>`` (``example``,
``example.extra``). Its owning module is ``tessera.<namespace>``. Everything it adds stays
in that namespace: routes under ``/<namespace>/``, tools named ``tessera_<namespace>_...`` and
commands under ``tessera <namespace>``.

**One owner per namespace.** Every plugin of a namespace, and the base package that registers the
module under ``tessera.research_modules``, must come from one distribution, or from the
``tessera-<namespace>`` family (``tessera-example``, ``tessera-example-extra``). When anything
else claims the namespace too, every claimant is refused, so install order never decides who wins.
Trading keeps its own groups (``tessera.trading.*``, :data:`TRADING_ALIASES`) and
``trading_plugins``; a neutral plugin may not claim ``trading``, a name core uses, or the first
word of a tool family core has or reserves (:data:`RESERVED_NAMESPACES`).

**Three levels, per module** (:func:`module_seam_state`). (1) Not installed: nothing is mounted,
added or registered. (2) Installed but not enabled on the instance: core loads none of the module's
plugins. It answers in their place, refusing every path under ``/<namespace>`` and every
``tessera <namespace>`` command with ``<namespace>_module_disabled`` (for example
``example_module_disabled``), and registers no tool. (3) Enabled by the owner: the surfaces are
loaded and work. Routers load when the control service starts, so restart it after enabling a
module; until then its paths answer ``<namespace>_module_restart_required``. Disabling takes
effect at once: every route, command and ``LOCAL`` tool checks the enabled state each time it is
used. The enabled state, module digest and config stay in the research-module registry.

**Off switches**, read when the process starts its surfaces (restart to change them):
``TESSERA_MODULE_PLUGINS=off`` (also ``0``, ``false``, ``no``, ``disabled``) loads no neutral
plugin; ``TESSERA_MODULE_PLUGINS_OFF=example,another`` switches off the named modules, and an
entry that is not a module name is reported in the log. A switched-off module exposes nothing, not
even a refusal. Trading is switched only by ``TESSERA_TRADING_PLUGINS``.

A refused, broken or misbehaving plugin is skipped and listed by :func:`module_plugin_report`
with a reason code or error class, never a message, and never stops the host. Plugins are trusted
in-process code: these checks contain mistakes, they are not a sandbox.
"""

from __future__ import annotations

import argparse
import functools
import importlib.metadata
import inspect
import logging
import os
import re
import sys
import weakref
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import trading_plugins
from .store import Conflict

ROUTERS_GROUP = "tessera.module.routers"
MCP_TOOLS_GROUP = "tessera.module.mcp_tools"
CLI_GROUP = "tessera.module.cli"
GROUPS = (ROUTERS_GROUP, MCP_TOOLS_GROUP, CLI_GROUP)
# Trading's own name for each neutral group. ``trading_plugins`` still reads these.
TRADING_ALIASES = {
    ROUTERS_GROUP: trading_plugins.ROUTERS_GROUP,
    MCP_TOOLS_GROUP: trading_plugins.MCP_TOOLS_GROUP,
    CLI_GROUP: trading_plugins.CLI_GROUP,
}
DISABLE_ENV = "TESSERA_MODULE_PLUGINS"
DISABLE_LIST_ENV = "TESSERA_MODULE_PLUGINS_OFF"
MODULE_PREFIX = "tessera."
TRADING_NAMESPACE = "trading"
# First route segments and top-level commands core already uses, so a module can never shadow
# one. ``tests/test_module_plugins.py`` fails when core gains one that is missing here.
CORE_NAMESPACES = frozenset(
    """admin agent api astra authority backup campaign campaigns capabilities conclusions
    credentials data db delegations dev docs experiments findings health inbox init interaction
    ledger mcp me migrate modules operator owner people projects providers reasoning recovery redoc
    restore retention salad serve skills snapshots sources status storage studies tasks variants
    worker workers workspace""".split()
)
# Neutral tool families core owns (``tessera_<prefix>_...``), whether or not a tool exists yet.
CORE_TOOL_PREFIXES = frozenset(
    """objective objectives cascade cascades oracle oracles experience experiences split splits
    service_lease service_leases lease leases""".split()
)
# The first word of every tool core has today (``tessera_<word>_...``), so a module never owns a
# name in one of core's tool families. For a core tool without that prefix (``memory_search``),
# both of its first two words. A test derives this set from ``MCP_TOOLS``.
CORE_TOOL_WORDS = frozenset(
    """acknowledge agent agents approve archive attempt attempts authority campaign cancel consume
    context credential data decision delegated delegation deploy end enroll expand experiment
    experiments export generated get heavy issue limit list memory model module modules notebook
    pause plan prepare program project propose read record reduce register render renew request
    rerun resolve resume revoke search split status steer storage submit unattended validate
    write""".split()
)
# A namespace has no underscore, so ``service`` is the one that could claim
# ``tessera_service_lease_...``: the first word of each prefix is what must be reserved.
RESERVED_NAMESPACES = (
    CORE_NAMESPACES
    | CORE_TOOL_WORDS
    | {TRADING_NAMESPACE}
    | {prefix.split("_", 1)[0] for prefix in CORE_TOOL_PREFIXES}
)

# Why a plugin was refused before it was loaded.
SWITCHED_OFF = "switched_off"
NAME_INVALID = "name_invalid"
NAMESPACE_RESERVED = "namespace_reserved"
NAMESPACE_CONFLICT = "namespace_conflict"
NAME_DUPLICATE = "name_duplicate"
DISTRIBUTION_UNKNOWN = "distribution_unknown"
ENTRY_UNREADABLE = "entry_unreadable"
# Not a fault: the plugin is not loaded because its module is not enabled.
NOT_ENABLED = "not_enabled"

SeamState = Literal["not_installed", "switched_off", "installed_disabled", "enabled"]

# No underscore in a namespace: ``tessera_<namespace>_`` then names one module only.
_NAME = re.compile(r"([a-z][a-z0-9]{0,31})(?:\.[a-z][a-z0-9_]{0,63})?")
_OFF_ENTRY = re.compile(r"(?:tessera\.)?[a-z][a-z0-9]{0,31}")
_OFF = frozenset({"off", "0", "false", "no", "disabled"})
_BROKEN = (Exception, SystemExit)  # a plugin that exits at import must not end the host either
_LOG = logging.getLogger(__name__)
# Plugins that loaded but could not be used, by (group, name) -> reason (never a message).
_USE_FAILURES: dict[tuple[str, str], str] = {}
# Which plugin registered each module tool, so a tool the registry skips is reported under it.
_TOOL_PLUGINS: dict[str, tuple[str, str]] = {}
# The mark a mounted module route carries: the (group, name) of its plugin, for the same report.
_ROUTE_PLUGIN = "tessera_module_plugin"
# How long a ``LOCAL`` tool waits for control to say whether its module is enabled.
_ENABLED_READ_SECONDS = 8.0
_REASON = re.compile(r"[A-Za-z0-9_:]{1,96}")
_REPORTED_OFF_LISTS: set[str] = set()  # each malformed off list is logged once
# The modules control reports active, while a separate ``tessera-mcp`` (which has no module
# registry of its own) registers tool sets. None: this process's registry decides.
_CONTROL_ANSWER: ContextVar[frozenset[str] | None] = ContextVar(
    "tessera_enabled_modules", default=None
)


class ModuleDisabled(Conflict):
    """An installed module's surface was used while the module is not enabled (HTTP 409)."""

    coded_refusal = True

    def __init__(self, module_id: str, detail: str | None = None) -> None:
        self.code = disabled_code(module_id)
        detail = detail or f"the {module_id} module is not enabled on this instance"
        super().__init__(f"{self.code}: {detail}")


class LocalToolDisabled(ModuleDisabled, ValueError):
    """The refusal of a ``LOCAL`` tool. ``tessera-mcp`` passes on the text, and so the code, of a
    ``ValueError`` only."""


class _PluginRefused(Exception):  # noqa: N818 - internal; carries only a reason code
    """A loaded plugin broke a rule of its surface."""


@dataclass(frozen=True)
class ModulePlugin:
    """One neutral entry point. ``error`` set means it is refused, broken or not enabled, and so
    not used."""

    group: str
    name: str
    module_id: str | None
    entry: Any
    error: str | None = None
    plugin: Any | None = None


# -- modules ------------------------------------------------------------------------------


def _namespace(module_id: str) -> str:
    from .research_modules import module_namespace

    return module_namespace(module_id)


def disabled_code(module_id: str) -> str:
    """The refusal code of a module that is not enabled, e.g. ``example_module_disabled``."""
    return f"{_namespace(module_id)}_module_disabled"


def _off_list() -> list[str]:
    """The entries of ``TESSERA_MODULE_PLUGINS_OFF``, lower case."""
    listed = re.split(r"[,\s]+", os.environ.get(DISABLE_LIST_ENV, "").lower())
    return [item for item in listed if item]


def _report_malformed_off_list() -> None:
    """Log the entries that are not module names, by position: a value could be a pasted secret."""
    raw, listed = os.environ.get(DISABLE_LIST_ENV, ""), _off_list()
    wrong = [str(at) for at, item in enumerate(listed, 1) if _OFF_ENTRY.fullmatch(item) is None]
    if wrong and raw not in _REPORTED_OFF_LISTS:
        _REPORTED_OFF_LISTS.add(raw)
        _LOG.warning(
            "%s: entry %s of %d is not a module name and switches nothing off; "
            "use comma-separated names such as example,another",
            DISABLE_LIST_ENV,
            ", ".join(wrong),
            len(listed),
        )


def plugins_disabled(module_id: str | None = None) -> bool:
    """True when the deployment switched off every neutral plugin, or this module's."""
    if module_id == trading_plugins.TRADING_MODULE_ID:
        return trading_plugins.plugins_disabled()
    if os.environ.get(DISABLE_ENV, "").strip().lower() in _OFF:
        return True
    if module_id is None:
        return False
    return _namespace(module_id) in {item.removeprefix(MODULE_PREFIX) for item in _off_list()}


def module_enabled(module_id: str) -> bool:
    """True when the module is registered (enabled by the owner, and loaded) on this instance.

    While :func:`register_module_mcp_tools` runs with ``enabled`` given, that answer (the
    control API's) is used instead of this process's registry."""
    if module_id == trading_plugins.TRADING_MODULE_ID:
        return trading_plugins.trading_enabled()
    answered = _CONTROL_ANSWER.get()
    if answered is not None:
        return module_id in answered
    try:
        from .research_modules import module_ids
    except Exception:  # noqa: BLE001 - a broken registry means nothing is enabled
        return False
    return module_id in module_ids()


def require_module_enabled(module_id: str) -> None:
    """Raise :class:`ModuleDisabled` unless the module is enabled. Core already does this for
    every mounted route and command; a plugin needs it only for other ways in."""
    if not module_enabled(module_id):
        raise ModuleDisabled(module_id)


def module_seam_state(module_id: str) -> SeamState:
    """Where a module stands on this instance. The off switch wins over an enabled module,
    because its surfaces are then not loaded. Asking about a module with no surface plugin reads
    the installed module manifests, which imports those packages."""
    from .research_modules import installed_module

    enabled = module_enabled(module_id)
    if module_id == trading_plugins.TRADING_MODULE_ID:
        has_plugin = any(list(trading_plugins._entry_points(g)) for g in trading_plugins.GROUPS)
    else:
        has_plugin = any(
            item.module_id == module_id and item.error in (None, SWITCHED_OFF) for item in _survey()
        )
    if not (enabled or has_plugin or installed_module(module_id) is not None):
        return "not_installed"
    if plugins_disabled(module_id):
        return "switched_off"
    return "enabled" if enabled else "installed_disabled"


@contextmanager
def _control_answered(enabled: frozenset[str] | None) -> Iterator[None]:
    token = _CONTROL_ANSWER.set(enabled)
    try:
        yield
    finally:
        _CONTROL_ANSWER.reset(token)


# -- discovery ----------------------------------------------------------------------------


def _entry_points(group: str) -> Any:
    """Installed entry points of one group (a seam tests patch)."""
    return importlib.metadata.entry_points(group=group)


def _read_group(group: str) -> list[tuple[str, Any]]:
    """``(name, entry)`` of one group, sorted. Metadata that cannot be read yields nothing."""
    try:
        found = [(str(getattr(entry, "name", "")), entry) for entry in _entry_points(group)]
    except Exception as failure:  # noqa: BLE001 - broken metadata must not stop the host
        _LOG.warning("entry points of %s not read (%s)", group, type(failure).__name__)
        return []
    return sorted(found, key=lambda item: (item[0], str(getattr(item[1], "value", ""))))


def _claimant(entry: Any, namespace: str) -> str:
    """Who an entry point belongs to: its distribution (its top-level package when it has none).
    The distributions of the ``tessera-<namespace>`` family are one claimant. Refused when the
    distribution does not say its name, as when its ``METADATA`` is missing."""
    dist = getattr(entry, "dist", None)
    if dist is None:
        source = re.split(r"[.:]", entry.value, maxsplit=1)[0]
    else:
        try:
            source = dist.name
        except Exception:  # noqa: BLE001 - unreadable metadata is an unknown owner
            source = None
    if not isinstance(source, str) or not source.strip():
        raise _PluginRefused(DISTRIBUTION_UNKNOWN)
    owner = re.sub(r"[-_.]+", "-", source.strip()).lower()
    family = f"tessera-{namespace}"
    return family if owner.startswith(family + "-") else owner


def _base_claimants() -> dict[str, set[str]]:
    """Who registers each module itself, from metadata alone: nothing is loaded.

    A base entry point claims the namespace it is named for (``example`` or
    ``tessera.example``), the one its ``tessera_<namespace>`` package names, and the one of the
    module it is registered as. An owner that cannot be read counts as another claimant."""
    from .research_modules import _MODULES, ENTRY_POINT_GROUPS, module_ids

    # By id, not through ``get_module``: a caller may report ids that are not in the registry.
    registered = {
        recorded.plugin_name: _namespace(module_id)
        for module_id in module_ids()
        if (recorded := _MODULES.get(module_id)) is not None
    }
    claimants: dict[str, set[str]] = {}
    for group in ENTRY_POINT_GROUPS:
        for name, entry in _read_group(group):
            named = _NAME.fullmatch(name.removeprefix(MODULE_PREFIX))
            package = re.match(
                r"tessera_([a-z][a-z0-9]{0,31})(?![a-z0-9])", str(getattr(entry, "value", ""))
            )
            namespaces = {match[1] for match in (named, package) if match is not None}
            if name in registered:
                namespaces.add(registered[name])
            for namespace in namespaces:
                try:
                    owner = _claimant(entry, namespace)
                except Exception:  # noqa: BLE001 - fail closed: nobody else may share with it
                    owner = f"unknown:{group}:{name}"
                claimants.setdefault(namespace, set()).add(owner)
    return claimants


def _survey() -> tuple[ModulePlugin, ...]:
    """Every neutral entry point with its owning module and any refusal. Loads nothing, and one
    bad entry is refused without affecting the rest."""
    _report_malformed_off_list()
    claimants = _base_claimants()
    uses: dict[tuple[str, str], int] = {}
    found: list[tuple[str, str, Any, str | None, str | None]] = []
    for group in GROUPS:
        for name, entry in _read_group(group):
            uses[(group, name)] = uses.get((group, name), 0) + 1
            match = _NAME.fullmatch(name)
            if match is None:
                found.append((group, name, entry, None, NAME_INVALID))
                continue
            error = None
            try:
                claimants.setdefault(match[1], set()).add(_claimant(entry, match[1]))
            except _PluginRefused as refusal:
                error = str(refusal)
            except Exception:  # noqa: BLE001 - one bad entry must not stop discovery
                error = ENTRY_UNREADABLE
            found.append((group, name, entry, match[1], error))
    plugins = []
    for group, name, entry, namespace, error in found:
        if namespace is None:
            plugins.append(ModulePlugin(group, name, None, entry, error))
            continue
        module_id = MODULE_PREFIX + namespace
        if namespace in RESERVED_NAMESPACES:
            error = NAMESPACE_RESERVED
        elif error is None and len(claimants[namespace]) > 1:
            error = NAMESPACE_CONFLICT
        elif error is None and uses[(group, name)] > 1:
            error = NAME_DUPLICATE
        elif error is None and plugins_disabled(module_id):
            error = SWITCHED_OFF
        plugins.append(ModulePlugin(group, name, module_id, entry, error))
    return tuple(plugins)


def _load(item: ModulePlugin) -> ModulePlugin:
    """The plugin, loaded. The one place that loads one, and only while its module is enabled."""
    if item.error is not None:
        return item
    plugin = None
    if not module_enabled(item.module_id):
        error = NOT_ENABLED
    else:
        try:
            plugin = item.entry.load()
        except _BROKEN as failure:
            error = type(failure).__name__
        else:
            error = None if callable(plugin) else "TypeError"
    return ModulePlugin(item.group, item.name, item.module_id, item.entry, error, plugin)


def load_plugins(group: str) -> tuple[ModulePlugin, ...]:
    """The plugins of one neutral group: usable ones of enabled modules loaded, the rest with
    ``error`` set."""
    if group not in GROUPS:
        raise ValueError(f"not a module plugin group: {group!r}")
    return tuple(_load(item) for item in _survey() if item.group == group)


def _usable(items: Iterable[ModulePlugin]) -> list[ModulePlugin]:
    usable = []
    for item in items:
        if item.error is None:
            usable.append(item)
        elif item.error not in (SWITCHED_OFF, NOT_ENABLED):
            _LOG.warning("module plugin %r (%s) not loaded (%s)", item.name, item.group, item.error)
    return usable


def module_plugin_report() -> list[dict[str, Any]]:
    """Group, name, owning module and refusal or error of every neutral plugin (secret-free:
    no entry-point value, path or exception message). ``error`` None means usable;
    ``not_enabled`` means that only its name and owner were checked, because it is not loaded."""
    return [
        {
            "group": item.group,
            "name": item.name,
            "module_id": item.module_id,
            "error": item.error or _USE_FAILURES.get((item.group, item.name)),
        }
        for group in GROUPS
        for item in load_plugins(group)
    ]


def _failed(item: ModulePlugin, step: str, failure: BaseException) -> None:
    reason = str(failure) if isinstance(failure, _PluginRefused) else type(failure).__name__
    _USE_FAILURES[(item.group, item.name)] = f"{step}:{reason}"
    _LOG.warning("module plugin %r (%s) skipped (%s: %s)", item.name, item.group, step, reason)


def _worked(item: ModulePlugin) -> None:
    _USE_FAILURES.pop((item.group, item.name), None)


# -- routes -------------------------------------------------------------------------------


def _runs_nothing(lifespan: Any) -> bool:
    """True for FastAPI's default lifespan, or the merge of several that including a router makes.
    Compared with what this FastAPI builds itself; anything unrecognised counts as custom."""
    from fastapi import APIRouter

    sample = APIRouter()
    if type(lifespan) is type(sample.lifespan_context) and not inspect.isfunction(lifespan):
        return True
    sample.include_router(APIRouter())
    merged, given = inspect.unwrap(sample.lifespan_context), inspect.unwrap(lifespan)
    if getattr(given, "__code__", None) is not getattr(merged, "__code__", merged):
        return False
    return all(_runs_nothing(cell.cell_contents) for cell in given.__closure__ or ())


def _manifest_methods() -> frozenset[str]:
    """The methods a tool registry entry may have."""
    from typing import get_args

    from .tool_registry_models import ManifestEntry

    return frozenset(get_args(ManifestEntry.model_fields["method"].annotation))


def _check_router(router: Any, namespace: str, prefix: str = "") -> None:
    """Every route is under ``/<namespace>`` and of a kind the enabled check applies to (FastAPI
    runs no dependency for a mounted app or a plain Starlette route), and no router, nested ones
    included, asks to run code when the host starts or stops. The tool registry must be able to list
    each route, so its methods and its endpoint's name are checked too."""
    from fastapi.routing import APIRoute, APIWebSocketRoute

    methods = _manifest_methods() - {"LOCAL"}
    if (
        getattr(router, "on_startup", None)
        or getattr(router, "on_shutdown", None)
        or not _runs_nothing(router.lifespan_context)
    ):
        raise _PluginRefused("router_lifecycle_unsupported")
    if getattr(router, "_low_priority_routes", None):  # static frontends, kept out of ``routes``
        raise _PluginRefused("route_kind_unsupported")
    for route in router.routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            context = getattr(route, "include_context", None)
            _check_router(inner, namespace, prefix + (getattr(context, "prefix", "") or ""))
        elif not isinstance(route, APIRoute | APIWebSocketRoute):
            raise _PluginRefused("route_kind_unsupported")
        elif not f"{prefix}{route.path}/".startswith(f"/{namespace}/"):
            raise _PluginRefused("route_outside_namespace")
        elif isinstance(route, APIRoute):
            if not set(route.methods) <= methods:
                raise _PluginRefused("route_method_unsupported")
            # The tool registry names a route after its endpoint function.
            if not all(
                isinstance(getattr(route.endpoint, name, None), str)
                for name in ("__name__", "__module__")
            ):
                raise _PluginRefused("route_endpoint_unnamed")


def _mark_routes(router: Any, item: ModulePlugin) -> None:
    """Record on each route, nested ones included, which plugin it came from."""
    for route in router.routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            _mark_routes(inner, item)
        else:
            setattr(route, _ROUTE_PLUGIN, (item.group, item.name))


def _routes_only(router: Any) -> Any:
    """A router core owns holding just the checked routes, so nothing else of the plugin's router
    (its lifecycle above all) can reach the app. Prefix, tags and dependencies are already part of
    each route; the three defaults are read from the router when a route is served."""
    from fastapi import APIRouter

    kept = {
        name: getattr(router, name)
        for name in ("default_response_class", "generate_unique_id_function", "strict_content_type")
        if hasattr(router, name)
    }
    own = APIRouter(**kept)
    own.routes.extend(router.routes)
    return own


@contextmanager
def _app_restored_on_failure(app: Any) -> Iterator[None]:
    """Undo everything including a router changes on the app: routes and lifecycle."""
    router = app.router
    lists = [
        (held, list(held))
        for name in ("routes", "on_startup", "on_shutdown")
        if isinstance(held := getattr(router, name, None), list)
    ]
    lifespan = router.lifespan_context
    try:
        yield
    except BaseException:
        for held, before in lists:
            held[:] = before
        router.lifespan_context = lifespan
        raise


def _enabled_check(module_id: str) -> Any:
    async def module_is_enabled() -> None:
        require_module_enabled(module_id)

    return module_is_enabled


_METHODS = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "TRACE"]


def _mount_refusal(app: Any, module_id: str) -> None:
    """Answer for a module whose routers were not loaded: 409 for every path of its namespace.

    A plain route, so it is in neither the OpenAPI document nor the tool registry. It needs no
    credential, because it says only that the module is installed and not available."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from .route_access import ACCESS_ATTRIBUTE

    namespace = _namespace(module_id)

    async def module_not_available(_request: Any) -> JSONResponse:
        if module_enabled(module_id):  # enabled after this service started
            code = f"{namespace}_module_restart_required"
            text = f"{code}: the {module_id} module is enabled; restart the control service"
        else:
            refusal = ModuleDisabled(module_id)
            code, text = refusal.code, str(refusal)
        return JSONResponse(status_code=409, content={"detail": text, "code": code})

    for path in (f"/{namespace}", f"/{namespace}/{{rest:path}}"):
        route = Route(path, module_not_available, methods=_METHODS, include_in_schema=False)
        setattr(route, ACCESS_ATTRIBUTE, dict.fromkeys(_METHODS, "public"))
        app.router.routes.append(route)


def mount_module_routers(app: Any) -> list[str]:
    """Include the routers of the enabled modules on ``app``, each behind its module's enabled
    check, and a refusal in place of each other installed module's. Returns the names mounted."""
    from fastapi import Depends

    mounted: list[str] = []
    items = load_plugins(ROUTERS_GROUP)
    for item in _usable(items):
        try:
            with _app_restored_on_failure(app):
                router = item.plugin()
                _check_router(router, _namespace(item.module_id))
                _mark_routes(router, item)
                app.include_router(
                    _routes_only(router), dependencies=[Depends(_enabled_check(item.module_id))]
                )
        except _BROKEN as failure:
            _failed(item, "mount", failure)
            continue
        _worked(item)
        mounted.append(item.name)
    for module_id in sorted({item.module_id for item in items if item.error == NOT_ENABLED}):
        _mount_refusal(app, module_id)
    return mounted


def module_route_namespace(path: str) -> str | None:
    """The module namespace a served path belongs to, or None for core's and Trading's paths."""
    first = path.split("/", 2)[1] if path.startswith("/") else ""
    match = _NAME.fullmatch(first)
    return first if match and match[1] == first and first not in RESERVED_NAMESPACES else None


# -- MCP tools ----------------------------------------------------------------------------

# Declarations of the module tools registered on each server, keyed by the server so that one
# server's declarations never satisfy another server's registry check.
_MCP_DECLARATIONS: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()


def module_mcp_tools_installed() -> frozenset[str]:
    """The modules with an installed tool set that is neither refused nor switched off."""
    return frozenset(
        item.module_id for item in _survey() if item.group == MCP_TOOLS_GROUP and item.error is None
    )


def _check_declaration(decl: Any, namespace: str) -> None:
    """What one tool says it reaches belongs to its module.

    A route is under ``/<namespace>/``. A ``LOCAL`` target is ``local:<name>``, which names no
    package, or ``local:<module>.<function>`` in ``tessera_<namespace>``, a
    ``tessera_<namespace>_...`` package or ``tessera.<namespace>``."""
    from typing import get_args

    from .tool_registry_models import Permission

    if (
        decl.method not in _manifest_methods()
        or decl.permission not in get_args(Permission)
        or not isinstance(decl.path, str)
        or not isinstance(decl.scope, str | None)
    ):
        raise _PluginRefused("tool_declaration_invalid")
    if decl.method != "LOCAL":
        if not decl.path.startswith(f"/{namespace}/"):
            raise _PluginRefused("tool_route_outside_namespace")
        return
    target = decl.path.removeprefix("local:")
    own = rf"(?:tessera_{namespace}(?:_\w+)?|tessera\.{namespace})(?:\.\w+)+|\w+"
    if target == decl.path or re.fullmatch(own, target) is None:
        raise _PluginRefused("tool_target_outside_namespace")


def _check_tools(plugin: Any, namespace: str, returned: set[str], added: set[str]) -> dict:
    """The declarations of the tools one tool set added, or a refusal."""
    from .tool_registry_mcp_table import MCP_TOOLS, McpToolDecl
    from .tool_registry_models import NAME

    if returned != added:  # includes a name another tool already has
        raise _PluginRefused("tools_misreported")
    if any(not name.startswith(f"tessera_{namespace}_") or name in MCP_TOOLS for name in added):
        raise _PluginRefused("tool_outside_namespace")
    if any(NAME.fullmatch(name) is None for name in added):
        raise _PluginRefused("tool_name_invalid")
    declared = getattr(plugin, "mcp_tool_declarations", None) or {}
    if any(not isinstance(declared.get(name), McpToolDecl) for name in added):
        raise _PluginRefused("tool_undeclared")
    for name in sorted(added):
        _check_declaration(declared[name], namespace)
    return {name: declared[name] for name in added}


# What a tool set could add to a server, as (manager, collection); the manager None is the server.
_SERVER_TOOLS = ("_tool_manager", "_tools")
_SERVER_COLLECTIONS = (
    _SERVER_TOOLS,
    ("_resource_manager", "_resources"),
    ("_resource_manager", "_templates"),
    ("_prompt_manager", "_prompts"),
    (None, "_custom_starlette_routes"),
)


def _server_contents(server: Any) -> dict[tuple[str | None, str], Any]:
    """The live collections of a server that a tool set could change."""
    found = {}
    for manager, name in _SERVER_COLLECTIONS:
        held = getattr(getattr(server, manager, None) if manager else server, name, None)
        if isinstance(held, dict | list):
            found[(manager, name)] = held
    return found


async def _require_enabled_by_control(client: Any, module_id: str) -> None:
    """Refuse unless control says now that the module is active. No answer is a refusal."""
    import anyio

    try:
        with anyio.fail_after(_ENABLED_READ_SECONDS):
            active = (await client.research_get(f"/modules/{module_id}"))["active"] is True
    except Exception:  # noqa: BLE001 - fail closed; the cause could quote a response
        raise LocalToolDisabled(
            module_id, f"control did not confirm that the {module_id} module is enabled"
        ) from None
    if not active:
        raise LocalToolDisabled(module_id)


def _checked_local_tool(tool: Any, module_id: str, client: Any, ask_control: bool) -> Any:
    """The tool, refusing at each call unless its module is enabled at that moment. No route
    stands behind a ``LOCAL`` tool, so nothing else would stop it after a disable."""
    handler, is_async = tool.fn, tool.is_async

    @functools.wraps(handler)
    async def checked(*args: Any, **kwargs: Any) -> Any:
        if ask_control:
            await _require_enabled_by_control(client, module_id)
        elif not module_enabled(module_id):
            raise LocalToolDisabled(module_id)
        result = handler(*args, **kwargs)
        return await result if is_async else result

    return tool.model_copy(update={"fn": checked, "is_async": True})


def _register_tool_set(
    item: ModulePlugin, server: Any, client: Any, actions: frozenset[str], ask_control: bool
) -> dict:
    """Run one tool set and return the declarations of its tools. A failure or refusal leaves the
    server exactly as it was."""
    live = _server_contents(server)
    before = {key: held.copy() for key, held in live.items()}
    try:
        returned = set(item.plugin(server, client, actions) or [])
        tools, had = live.get(_SERVER_TOOLS, {}), before.get(_SERVER_TOOLS, {})
        if any(tools.get(name) is not tool for name, tool in had.items()):
            raise _PluginRefused("tool_replaced")
        if any(held != before[key] for key, held in live.items() if key != _SERVER_TOOLS):
            raise _PluginRefused("only_tools_supported")
        declared = _check_tools(
            item.plugin, _namespace(item.module_id), returned, set(tools) - set(had)
        )
        for name, decl in declared.items():
            if decl.method == "LOCAL":
                tools[name] = _checked_local_tool(tools[name], item.module_id, client, ask_control)
        return declared
    except BaseException:
        for key, held in live.items():
            if isinstance(held, list):
                held[:] = before[key]
            else:
                held.clear()
                held.update(before[key])
        raise


def register_module_mcp_tools(
    server: Any,
    client: Any,
    actions: frozenset[str],
    *,
    enabled: frozenset[str] | None = None,
) -> list[str]:
    """Register the tool sets of the enabled modules for the scopes the credential holds
    (``actions``): a tool whose declared scope is not among them is removed again.

    ``enabled`` is the module ids the control API reports active. A separate ``tessera-mcp``
    process must pass it: its own registry is always empty. None asks this process's registry.
    It only decides what is listed. At use each route still refuses by itself, and core checks
    before each call of a ``LOCAL`` tool, with control again when ``enabled`` is given.

    A tool set that raises, adds anything but tools, or registers a tool that is outside its
    namespace, undeclared, declared for another module's route or not in the list it returns, is
    skipped and everything it added is removed."""
    names: list[str] = []
    declarations: dict[str, Any] = {}
    with _control_answered(enabled):
        active = {
            module_id for module_id in module_mcp_tools_installed() if module_enabled(module_id)
        }
        # Loaded one by one, so a disabled module's package is not even imported.
        for listed in _survey():
            if listed.group != MCP_TOOLS_GROUP or listed.module_id not in active:
                continue
            item = _load(listed)
            if item.error is not None:
                _LOG.warning("module tool set %r not loaded (%s)", item.name, item.error)
                if item.error != NOT_ENABLED:
                    _USE_FAILURES[(item.group, item.name)] = item.error
                continue
            try:
                declared = _register_tool_set(item, server, client, actions, enabled is not None)
            except _BROKEN as failure:
                _failed(item, "register", failure)
                continue
            _worked(item)
            unscoped = {
                name
                for name, decl in declared.items()
                if decl.scope is not None and decl.scope not in actions
            }
            trading_plugins._remove_tools(server, unscoped)
            for name in sorted(declared.keys() - unscoped):
                declarations[name] = declared[name]
                _TOOL_PLUGINS[name] = (item.group, item.name)
                names.append(name)
    _MCP_DECLARATIONS[server] = declarations
    return names


def skipped_mcp_tool_sets() -> list[str]:
    """Why each installed tool set that is refused, or failed when it was last registered, is
    missing: one reason code or error class each, sorted. Loads nothing. A module that is switched
    off or not enabled is no fault and is left out."""
    reasons = []
    for item in _survey():
        if item.group != MCP_TOOLS_GROUP or item.error == SWITCHED_OFF:
            continue
        reason = item.error or _USE_FAILURES.get((item.group, item.name))
        if reason is not None:
            # An error class is named by the plugin, so its name could be any text.
            reasons.append(reason if _REASON.fullmatch(reason) else "unnamed_error")
    return sorted(reasons)


def module_mcp_declarations(server: Any = None) -> dict[str, Any]:
    """The registry declarations of the module tools registered on ``server``."""
    return {} if server is None else dict(_MCP_DECLARATIONS.get(server, {}))


def module_tool_listed(name: str, decl: Any, route: Any) -> bool:
    """Whether the tool registry may list a module's tool. ``route`` is the served route the tool
    declares, if there is one. A tool that is not listed is logged and reported under its plugin;
    raising instead would take the registry away from core's own tools."""
    from .route_access import route_permission

    if decl.method == "LOCAL":
        return True
    if module_route_namespace(decl.path) != name.split("_", 2)[1]:
        reason = "tool_route_outside_namespace"
    elif route is None:
        reason = "tool_route_not_served"
    elif (route_permission(route, decl.method) or "owner") != decl.permission:
        reason = "tool_permission_mismatch"  # an unclassified route is for the owner only
    else:
        return True
    _LOG.warning("module tool %r left out of the tool registry (%s)", name, reason)
    if name in _TOOL_PLUGINS:
        _USE_FAILURES[_TOOL_PLUGINS[name]] = f"registry:{reason}"
    return False


def module_entry_invalid(subject: str, plugin: tuple[str, str] | None) -> None:
    """Report a module entry the tool registry left out because it is not a valid entry."""
    _LOG.warning("module entry %r left out of the tool registry (entry_invalid)", subject)
    if plugin is not None:
        _USE_FAILURES[plugin] = "registry:entry_invalid"


def tool_plugin(name: str) -> tuple[str, str] | None:
    """The (group, name) of the plugin that registered a module tool."""
    return _TOOL_PLUGINS.get(name)


def route_plugin(route: Any) -> tuple[str, str] | None:
    """The (group, name) of the plugin a mounted module route came from."""
    return getattr(route, _ROUTE_PLUGIN, None)


def installed_mcp_declarations(server: Any = None) -> dict[str, Any]:
    """The declarations of every installed tool on ``server``: Trading's and the modules'."""
    return {
        **trading_plugins.plugin_mcp_declarations(server),
        **module_mcp_declarations(server),
    }


# -- commands -----------------------------------------------------------------------------


@contextmanager
def _commands_restored_on_failure(subcommands: Any) -> Iterator[None]:
    """Drop the commands a failing block added, so no half-built command is offered."""
    parsers, listed = dict(subcommands._name_parser_map), list(subcommands._choices_actions)
    try:
        yield
    except BaseException:
        subcommands._name_parser_map.clear()
        subcommands._name_parser_map.update(parsers)
        subcommands._choices_actions[:] = listed
        raise


def add_module_cli(subcommands: Any) -> None:
    """Add ``tessera <namespace>`` for each installed module with a command plugin (none
    installed, no command).

    Which instance to ask is itself an argument (``--state-dir``), so nothing is loaded here.
    Core's own options go under names only core uses, and the rest of the line is kept for
    :func:`run_module_cli` to parse once it knows that the module is enabled."""
    items = [item for item in _survey() if item.group == CLI_GROUP]
    for module_id in sorted({item.module_id for item in _usable(items)}):
        namespace = _namespace(module_id)
        command = subcommands.add_parser(
            namespace, help=f"{module_id} module commands", add_help=False
        )
        _add_core_options(command)
        command.add_argument("plugin_arguments", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
        command.set_defaults(plugin_module_id=module_id)


def _add_core_options(command: Any) -> None:
    command.add_argument(
        "-h", "--help", dest="plugin_help", action="store_true", help="show the module's commands"
    )
    command.add_argument(
        "--state-dir",
        dest="plugin_state_dir",
        type=Path,
        help="instance state directory (default: TESSERA_STATE_DIR, else the current directory)",
    )


def module_command_parser(module_id: str) -> argparse.ArgumentParser | None:
    """The parser of an enabled module's own commands, or None when no command plugin works."""
    parser = argparse.ArgumentParser(prog=f"tessera {_namespace(module_id)}", add_help=False)
    _add_core_options(parser)  # shown in its help; the values were read by the outer parser
    areas = parser.add_subparsers(dest="module_command", required=True)
    items = (
        _load(item) for item in _survey() if item.group == CLI_GROUP and item.module_id == module_id
    )
    for item in _usable(items):
        try:
            with _commands_restored_on_failure(areas):
                item.plugin(areas)
        except _BROKEN as failure:
            _failed(item, "add", failure)
        else:
            _worked(item)
    return parser if areas.choices else None


def run_module_cli(arguments: Any) -> int:
    """Run a module command, or refuse with exit 2 while the module is not enabled.

    The plugin parses its part of the line into its own namespace, so no argument name it chooses
    can change what core reads. Its ``state_dir`` is set to the directory core checked."""
    module_id = arguments.plugin_module_id
    state = Path(arguments.plugin_state_dir or os.environ.get("TESSERA_STATE_DIR") or ".")
    try:
        if state.is_dir():
            trading_plugins.configure_for_state(state, audit_skips=False)
        require_module_enabled(module_id)
    except ModuleDisabled as refusal:
        print(refusal, file=sys.stderr)
        return 2
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        print(
            f"{disabled_code(module_id)}: the instance state could not be read "
            f"({type(failure).__name__})",
            file=sys.stderr,
        )
        return 2
    parser = module_command_parser(module_id)
    if parser is None:
        print(f"no command of the {module_id} module could be loaded", file=sys.stderr)
        return 2
    if arguments.plugin_help:
        parser.print_help()
        return 0
    own = parser.parse_args(arguments.plugin_arguments)
    asked = getattr(own, "state_dir", None)
    if asked is not None and Path(asked) != state:
        # Running on the checked instance after being asked for another would mislead.
        print(f"give --state-dir directly after 'tessera {_namespace(module_id)}'", file=sys.stderr)
        return 2
    handler = getattr(own, "handler", None)
    if handler is None:
        print("the command has no handler", file=sys.stderr)
        return 2
    own.state_dir = state
    result = handler(own)
    return 0 if result is None else int(result)
