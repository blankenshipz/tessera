"""Which domain modules a project uses (``project_modules``, schema 107).

Two layers decide whether a campaign may pin a module, and both must hold:

* the server: the module is installed and an approved proposal enabled it
  (``research_module_commands``);
* the project: its owner activated the module here. That is a plain owner toggle, so a module
  may be chosen before the server enables it. Choosing one enables nothing.

Removing a module deletes only its row: campaigns, studies and results are kept. It is refused
while an unfinished campaign of the project pins the module.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from .approval_trust import require_decision_actor
from .module_config_visibility import config_is_owner_only, reader_is_owner, visible_project_module
from .research_module_state import enabled_module_ids, validate_module_config
from .research_modules import installed_module
from .store import (
    Conflict,
    Forbidden,
    NotFound,
    Store,
    StoreError,
    _connect,
    canonical_digest,
    utc_now,
)

MODULE_NOT_ACTIVATED = "module_not_activated_on_project"
MODULE_IN_USE = "module_in_use_by_active_campaigns"
MODULE_NOT_INSTALLED = "module_not_installed"
MODULE_CONFIG_INVALID = "module_config_invalid"

_TERMINAL_CAMPAIGN = ("succeeded", "stopped", "failed", "cancelled")
_LISTED_CAMPAIGNS = 5

# What ``installed_module`` answered for each requested id, read before the write lock is taken:
# the first look at a module imports its package.
Installed = dict[str, dict[str, Any] | None]


class ProjectModuleInvalid(StoreError):
    """A module choice that cannot be recorded (400 at the API), with its stable ``code``."""

    coded_refusal = True  # the API adds ``code`` to the body

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class ProjectModuleRefused(Conflict):
    """A refusal by the project's current modules (409 at the API), with its stable ``code``."""

    coded_refusal = True  # the API adds ``code`` to the body

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


# -- inside the caller's transaction, after its project access check -------------------------


def find_installed(module_ids: Iterable[str]) -> Installed:
    return {module_id: installed_module(module_id) for module_id in module_ids}


def project_module_ids(
    connection: sqlite3.Connection, project_ids: Iterable[str]
) -> dict[str, list[str]]:
    """The sorted module ids of each project; an empty list for a project without any."""
    found: dict[str, list[str]] = {project_id: [] for project_id in project_ids}
    marks = ",".join("?" for _ in found)
    for row in connection.execute(
        f"SELECT project_id, module_id FROM project_modules WHERE project_id IN ({marks}) "
        "ORDER BY project_id, module_id",
        tuple(found),
    ):
        found[row["project_id"]].append(row["module_id"])
    return found


def with_modules(
    connection: sqlite3.Connection, projects: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Project responses with their ``modules``."""
    modules = project_module_ids(connection, [project["id"] for project in projects])
    return [{**project, "modules": modules[project["id"]]} for project in projects]


def _require_owner(actor: dict[str, Any]) -> None:
    if actor["role"] != "human":
        raise Forbidden("Only the owner may change a project's modules.")
    require_decision_actor(actor, forbidden=Forbidden)


def _row(connection: sqlite3.Connection, project_id: str, module_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        """SELECT project_id, module_id, revision, activated_at, activated_by, config_json
        FROM project_modules WHERE project_id=? AND module_id=?""",
        (project_id, module_id),
    ).fetchone()
    return None if row is None else dict(row)


def _config_json(
    module_id: str, installed: dict[str, Any] | None, config: dict[str, Any] | None
) -> str | None:
    if config is None:
        return None
    if installed is None:
        raise ProjectModuleInvalid(
            MODULE_NOT_INSTALLED, f"{module_id} is not installed, so its config cannot be checked."
        )
    try:
        # The module's own config model, which refuses a raw secret at any depth.
        checked, _digest = validate_module_config(installed["config_model"], config)
    except ValueError as error:
        raise ProjectModuleInvalid(MODULE_CONFIG_INVALID, str(error)) from None
    return json.dumps(checked, sort_keys=True, separators=(",", ":"))


def activate(
    connection: sqlite3.Connection,
    actor: dict[str, Any],
    project_id: str,
    module_id: str,
    installed: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Activate a module, or change the config of an active one. ``(created, record)``.

    An active module without a new ``config`` is left as it is, even when its package has since
    been uninstalled. The caller checked that the actor may access the project."""
    _require_owner(actor)
    current = _row(connection, project_id, module_id)
    if current is None and installed is None:
        raise ProjectModuleInvalid(
            MODULE_NOT_INSTALLED, f"{module_id} is not a module installed on this server."
        )
    encoded = _config_json(module_id, installed, config)
    if current is not None and (config is None or encoded == current["config_json"]):
        return False, current
    if current is None:
        connection.execute(
            """INSERT INTO project_modules
            (project_id, module_id, revision, activated_at, activated_by, config_json)
            VALUES (?, ?, 1, ?, ?, ?)""",
            (project_id, module_id, utc_now(), actor["id"], encoded),
        )
    else:
        connection.execute(
            """UPDATE project_modules SET config_json=?, revision=revision+1
            WHERE project_id=? AND module_id=?""",
            (encoded, project_id, module_id),
        )
    record = _row(connection, project_id, module_id)
    assert record is not None
    Store._audit(
        connection,
        actor,
        "project_module.activated" if current is None else "project_module.configured",
        "allowed",
        {"module_id": module_id, "revision": record["revision"]},
        project_id=project_id,
    )
    return current is None, record


def deactivate(
    connection: sqlite3.Connection, actor: dict[str, Any], project_id: str, module_id: str
) -> dict[str, Any]:
    """Remove a module from the project. No campaign, study or result is touched."""
    _require_owner(actor)
    current = _row(connection, project_id, module_id)
    if current is None:
        raise NotFound("The module is not activated on this project.")
    marks = ",".join("?" for _ in _TERMINAL_CAMPAIGN)
    unfinished = [
        row["id"]
        for row in connection.execute(
            f"""SELECT id FROM campaigns WHERE org_id=? AND project_id=?
            AND status NOT IN ({marks}) AND json_extract(spec_json, '$.module_id')=?
            ORDER BY created_at, id""",
            (actor["org_id"], project_id, *_TERMINAL_CAMPAIGN, module_id),
        )
    ]
    if unfinished:
        more = ", ..." if len(unfinished) > _LISTED_CAMPAIGNS else ""
        raise ProjectModuleRefused(
            MODULE_IN_USE,
            f"{len(unfinished)} unfinished campaign(s) of this project use {module_id} "
            f"({', '.join(unfinished[:_LISTED_CAMPAIGNS])}{more}). Finish or cancel them first.",
        )
    connection.execute(
        "DELETE FROM project_modules WHERE project_id=? AND module_id=?", (project_id, module_id)
    )
    Store._audit(
        connection,
        actor,
        "project_module.deactivated",
        "allowed",
        {"module_id": module_id, "revision": current["revision"]},
        project_id=project_id,
    )
    return {"project_id": project_id, "module_id": module_id, "activated": False}


def check_project_module(connection: sqlite3.Connection, project_id: str, spec: Any) -> None:
    """Refuse a campaign spec that pins a module its project has not activated. The server-level
    pin check (``check_spec_module``) is separate and still applies."""
    module_id = getattr(spec, "module_id", None)
    if module_id is None or _row(connection, project_id, module_id) is not None:
        return
    raise ProjectModuleRefused(
        MODULE_NOT_ACTIVATED,
        f"{module_id} is not activated on this project. The owner activates it with "
        f"POST /projects/{project_id}/modules/{module_id}/activate.",
    )


# -- commands and reads ----------------------------------------------------------------------


def _with_server_state(
    record: dict[str, Any], installed: dict[str, Any] | None, enabled: Iterable[str]
) -> dict[str, Any]:
    return {
        **record,
        "installed": installed is not None,
        "enabled": record["module_id"] in enabled,
    }


def _reads_as_owner(store: Store, principal: dict[str, Any], module_ids: Iterable[str]) -> bool:
    """Whether the caller may see owner-only config. Looked up only for a module that has any."""
    if not any(config_is_owner_only(module_id) for module_id in module_ids):
        return False
    from .research_data_commands import ResearchDataStore  # imports this module

    return reader_is_owner(ResearchDataStore(store.database_path.parent), principal)


def list_project_modules(
    store: Store, principal: dict[str, Any], project_id: str
) -> list[dict[str, Any]]:
    """A project's modules, each with whether this server has it installed and enabled, and its
    config as the caller may see it."""
    connection = _connect(store.database_path)
    try:
        connection.execute("BEGIN")
        actor = store._live_principal(connection, principal)
        store._project(connection, actor, project_id)
        rows = connection.execute(
            """SELECT project_id, module_id, revision, activated_at, activated_by, config_json
            FROM project_modules WHERE project_id=? ORDER BY module_id""",
            (project_id,),
        ).fetchall()
        enabled = enabled_module_ids(connection)
    finally:
        connection.close()
    owner = _reads_as_owner(store, principal, [row["module_id"] for row in rows])
    return [
        visible_project_module(
            _with_server_state(dict(row), installed_module(row["module_id"]), enabled), owner=owner
        )
        for row in rows
    ]


def activate_project_module(
    store: Store,
    principal: dict[str, Any],
    project_id: str,
    module_id: str,
    key: str,
    config: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """The answer shows the config as the caller may see it. It is filtered after the write,
    because the full response is what is recorded and replayed."""
    installed = installed_module(module_id)
    # Before the write, so that a failed lookup cannot follow a commit.
    owner = _reads_as_owner(store, principal, [module_id])

    def command(
        connection: sqlite3.Connection, actor: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        store._project(connection, actor, project_id)
        created, record = activate(connection, actor, project_id, module_id, installed, config)
        return 201 if created else 200, _with_server_state(
            record, installed, enabled_module_ids(connection)
        )

    status, response = store._mutate(
        principal,
        key,
        "POST",
        f"/projects/{project_id}/modules/{module_id}/activate",
        canonical_digest({"config": config}),
        command,
    )
    return status, visible_project_module(response, owner=owner)


def deactivate_project_module(
    store: Store, principal: dict[str, Any], project_id: str, module_id: str, key: str
) -> tuple[int, dict[str, Any]]:
    def command(
        connection: sqlite3.Connection, actor: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        store._project(connection, actor, project_id)
        return 200, deactivate(connection, actor, project_id, module_id)

    return store._mutate(
        principal,
        key,
        "DELETE",
        f"/projects/{project_id}/modules/{module_id}",
        canonical_digest({}),
        command,
    )
