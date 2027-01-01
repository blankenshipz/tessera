"""Public plugin hooks for the Trading research module (ADR 0192).

Trading code ships as separate distributions (``tessera-trading``, the vendor-data
wrappers, the security master) and registers under four entry-point groups that core reads
only here:

* ``tessera.trading.connectors``: connector classes for the data API (ADR 0199);
* ``tessera.trading.routers``: a zero-argument callable returning a FastAPI ``APIRouter``;
* ``tessera.trading.mcp_tools``: ``register(server, client, actions) -> list[str]``;
* ``tessera.trading.cli``: ``add_parser(subcommands)``, adding one command under
  ``tessera trading`` whose parser sets a ``handler`` default.

A router callable may also carry ``owner_decision_source``, an :class:`OwnerDecisionSource`: the
plugin's proposals that wait for the instance owner. The owner inbox lists and decides them
through it (:func:`owner_decision_sources`), so core names no plugin and none of its routes. A
plugin without the attribute whose routes decide proposals is reported there as out of date.

Connectors are listed only while the ``trading`` research module is registered on the instance
(the registry is read from the instance's own database on every call), so installing a
distribution never makes a connector runnable by itself. Routers, MCP tools and commands are
mounted when installed, because a server cannot add them after enabling a module without a
restart; each route and command refuses at use with ``trading_module_disabled`` until the module
is enabled, and a tool set registers nothing while it is not (the plugins do this themselves,
and the tests here pin it). A plugin that fails to load is skipped and listed in
:func:`trading_plugin_report`, never fatal. Plugins use only public interfaces: on the control
side ``ResearchDataStore`` (``authorize``, ``reads_as_owner``, ``data_config``, ``storage``,
``database_path``, ``state_dir``), the ``trading_data_delegation`` module,
:func:`configure_for_state`, :func:`open_research_data`, :func:`control_state_held`,
:func:`module_instance_config`,
:func:`locked_plan_extension`, :class:`GateRecordReads` and :func:`is_core_refusal` here,
``campaign_receipt_reader.load_receipt`` (the published receipt contract), and
``sealed_windows.read_ceiling`` (required of any plugin read that opens a connector log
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
from collections.abc import Callable, Iterator, Mapping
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


@dataclass(frozen=True)
class OwnerDecisionSource:
    """A plugin's proposals that only the instance owner decides, for the owner inbox.

    Each callable must apply the plugin's own authorization and checks: it gets the calling
    ``actor`` and the research data ``store``, exactly as the plugin's routes do.

    * ``label`` and ``subject_prefix`` are fixed text of the plugin, never taken from a record:
      an item is titled ``Decide a <label> <kind> proposal`` and its subject kind is
      ``<subject_prefix>_<kind>``.
    * ``proposals(actor=, store=)`` lists every proposal, decided ones included, each with
      ``id`` (unique among all sources; a shared one is withheld), ``kind``, ``status``,
      ``digest``, ``body``, ``proposed_at`` and ``proposed_by``, and optionally ``rationale``
      and ``reconciliation``. ``status`` is ``proposed`` or ``outcome_unknown`` while the owner
      has something to do.
    * ``approve`` and ``reject`` take ``kind=, proposal_id=, expected_digest=, rationale=,
      actor=, key=, store=`` and answer with what the plugin's own route answers.
    """

    label: str
    subject_prefix: str
    proposals: Callable[..., list[dict[str, Any]]]
    approve: Callable[..., Any]
    reject: Callable[..., Any]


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


@lru_cache(maxsize=64)
def _has_owner_decisions(build_router: Callable[[], Any]) -> bool:
    """Whether the plugin's own routes include an owner decision on a proposal: a ``POST`` with
    ``{proposal_id}`` in its path that is declared ``owner``, or not declared, which counts as
    ``owner`` at request time. The router is built once per process; a build that raises is not
    remembered."""
    from .route_access import iter_routes, route_permission

    return any(
        "{proposal_id}" in path
        and "POST" in (getattr(route, "methods", None) or ())
        and route_permission(route, "POST") in ("owner", None)
        for path, route in iter_routes(getattr(build_router(), "routes", ()))
    )


def owner_decision_sources() -> tuple[tuple[OwnerDecisionSource, ...], tuple[str, ...]]:
    """What the installed router plugins contribute to the owner inbox, and why any plugin's
    proposals may be missing from it (secret-free sentences).

    A plugin is a problem when it did not load, when its ``owner_decision_source`` is of another
    type, or when it has no such attribute although its routes decide proposals, as in a version
    older than the attribute. ``owner_decision_source = None`` says that it contributes none."""
    sources: list[OwnerDecisionSource] = []
    problems: list[str] = []
    for item in load_plugins(ROUTERS_GROUP):
        if item.plugin is None:
            problems.append(f"Trading plugin {item.name} did not load ({item.error}).")
            continue
        try:
            source = item.plugin.owner_decision_source
        except AttributeError:
            try:
                unlisted = _has_owner_decisions(item.plugin)
            except Exception as failure:  # noqa: BLE001 - one bad plugin must not hide the others
                problems.append(
                    f"Trading plugin {item.name} did not load ({type(failure).__name__})."
                )
                continue
            if unlisted:
                problems.append(
                    f"Trading plugin {item.name} has owner decisions but does not list them in "
                    "the inbox; update its package."
                )
            continue
        if isinstance(source, OwnerDecisionSource):
            sources.append(source)
        elif source is not None:
            problems.append(f"Trading plugin {item.name} did not load (TypeError).")
    return tuple(sources), tuple(problems)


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


class GateRecordReads:
    """The three recorded facts a plugin checks research gates against, read-only, for one
    credential: a campaign's receipt, a recorded attempt score and a partition's holdout claims.

    The token is authenticated here (``Forbidden`` when it is refused). Every read then goes
    through the same core command as its HTTP route, which checks the principal again: its
    current standing, enrolled actions, project and organization. Core's refusals are raised
    unchanged; :func:`is_core_refusal` recognises them. It has no write and hands out no store,
    connection or principal."""

    def __init__(self, state_dir: Any, token: str) -> None:
        from .agent_campaign_reads import AgentCampaignReads
        from .attempt_ledger_commands import AttemptLedgerStore

        self._campaigns = AgentCampaignReads(Path(state_dir))
        self._ledger = AttemptLedgerStore(Path(state_dir))
        self._principal = self._campaigns.authenticate(token)

    def receipt(self, campaign_id: str) -> Mapping[str, Any]:
        """The stored receipt and its digest, as ``GET /campaigns/{id}/receipt`` answers them.
        Read it with ``campaign_receipt_reader.load_receipt``, which recomputes the digest."""
        return self._campaigns.get_campaign_receipt(self._principal, campaign_id)

    def score(self, program_id: str, score_id: str) -> Mapping[str, Any]:
        """One recorded score of an attempt program."""
        return self._ledger.get_score(self._principal, program_id, score_id)

    def claims(self, project_id: str, partition_digest: str) -> list[Mapping[str, Any]]:
        """The holdout claims on one partition that this credential may see, oldest first and
        at most 1,000 of them.

        A person sees every claim in the project; an agent only those of campaigns it may read.
        The cap applies after that filter, so the newest visible claims are the ones left out.
        Core's read also answers ``truncated``, which is true whenever exactly 1,000 claims come
        back, even if there are no more; this method returns the list only and drops that flag.
        A caller can therefore tell only from the length: fewer than 1,000 is every claim this
        credential may see, and exactly 1,000 may be incomplete. There is no way to page on, and
        a claim missing from the list is not proof that the partition is unclaimed."""
        found = self._campaigns.holdout_claims(self._principal, project_id, partition_digest)
        return found["claims"]


def is_core_refusal(error: BaseException) -> bool:
    """Whether core raised ``error`` to refuse a request or to say that a record was not found,
    as opposed to a fault. The error's own class name and message are safe to show."""
    from .store import StoreError

    return isinstance(error, StoreError)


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


def module_instance_config(
    database_path: Any, module_id: str = TRADING_MODULE_ID
) -> Mapping[str, Any] | None:
    """The approved instance config of the enabled module, as it is stored, or None when there is
    no database, no enabled row or no config. It is not validated. It can name the locked plan,
    so a caller must not return it."""
    from .research_module_state import get_state
    from .store import _connect

    path = Path(database_path)
    if not path.exists():
        return None
    connection = _connect(path)
    try:
        config = (get_state(connection, module_id) or {}).get("config")
    finally:
        connection.close()
    return config if isinstance(config, Mapping) and config else None


def module_change_records(
    database_path: Any, *, limit: int, plans: bool, module_id: str = TRADING_MODULE_ID
) -> dict[str, Any]:
    """The module's state row, and its newest stored changes: ``{module, total, changes}``.

    A change is a module proposal (enable, disable, configure) or, with ``plans``, a version of an
    experiment that has the module's extension in any version. Only records of the instance
    organization are read. Who may read what is the caller's to check: a plan is owner-only
    (``plans=False`` leaves plans out of ``total`` too), and a proposal needs ``modules:read``.
    ``config_json`` can name the locked plan, so a caller must not return it. A principal of
    another organization has no ``actor_id`` and no ``actor_role``. Opens the database for reading
    only; ``sqlite3.Error`` is the caller's to handle."""
    from .research_modules import module_namespace
    from .store import LOCAL_ORG_ID, _connect, _read_snapshot

    path = Path(database_path)
    if not path.exists():
        return {"module": None, "total": 0, "changes": []}
    sources = [
        (
            "r.action, r.config_json, NULL AS experiment_id, NULL AS content_digest,"
            " NULL AS version",
            "research_module_proposals r",
            "r.module_id = ? AND r.created_org_id = ?",
            (module_id, LOCAL_ORG_ID),
        )
    ]
    if plans:
        sources.append(
            (
                "'lock' AS action, NULL AS config_json, r.experiment_id, r.content_digest,"
                " r.version",
                "experiment_definition_versions r"
                " JOIN experiment_definitions d ON d.id = r.experiment_id",
                "d.org_id = ? AND r.created_org_id = ? AND EXISTS ("
                "SELECT 1 FROM experiment_definition_versions x"
                " WHERE x.experiment_id = r.experiment_id"
                " AND json_type(x.content_json, ?) IS NOT NULL)",
                (LOCAL_ORG_ID, LOCAL_ORG_ID, f'$.extensions."{module_namespace(module_id)}"'),
            )
        )
    total, changes = 0, []
    connection = _connect(path)
    try:
        connection.execute("PRAGMA query_only = ON")
        with _read_snapshot(connection):
            module = connection.execute(
                "SELECT enabled, module_version, revision, updated_at FROM research_module_state"
                " WHERE module_id = ?",
                (module_id,),
            ).fetchone()
            for columns, table, where, args in sources:
                total += connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {where}", args
                ).fetchone()[0]
                rows = connection.execute(
                    f"""SELECT r.id, {columns}, r.status, r.approval_class, r.created_at,
                        COALESCE(r.decided_at, r.created_at) AS at,
                        COALESCE(r.decided_by, r.created_by) = 'system' AS by_system,
                        p.id AS actor_id, p.role AS actor_role
                    FROM {table}
                    LEFT JOIN principals p
                        ON p.id = COALESCE(r.decided_by, r.created_by) AND p.org_id = ?
                    WHERE {where} ORDER BY at DESC, r.rowid DESC LIMIT ?""",
                    (LOCAL_ORG_ID, *args, limit),
                )
                changes += [dict(row) for row in rows]
    finally:
        connection.close()
    changes.sort(key=lambda row: row["at"], reverse=True)  # stable, so ties keep their order
    return {
        "module": None if module is None else dict(module),
        "total": total,
        "changes": changes[:limit],
    }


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
