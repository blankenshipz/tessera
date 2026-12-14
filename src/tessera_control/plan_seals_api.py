"""Read-only plan seals for one project: which snapshots locked plans pin as sealed inputs.

``GET /projects/{project_id}/plan-seals`` lists every seal (``plan_seals.plan_seals``) whose
snapshot belongs to the caller's project, with the sealed input's name, the snapshot id and
digest, the pinning experiment and its locked version, and the owning module. A seal whose
snapshot is in another project (or is not a stored snapshot) is only counted
(``other_projects_sealed_count``); one in this project pinned by an experiment the caller may
not read (a module plan is private to the owner and its creator) is only counted too
(``withheld_sealed_count``). Neither count names an id, a name or a digest.

When the seals cannot be read the answer is still 200, with ``state`` ``unreadable``, the
refusal code (``plan_seal_unreadable``) and a detail, and no seals: the same state that makes
submit, approval and input release refuse. The instance owner gets the refusal's detail with
experiment ids redacted; any other reader gets the fixed detail "the plan seals could not be
read", so a module id or hook error is never shown to them.

A locked plan that pins no sealed snapshot (such as a module's waived holdout) seals nothing,
so it has no entry here; every answer carries a fixed ``note`` saying so.

Nothing here writes: no idempotency key, no event, no persisted state.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from .external_agent_api import Actor
from .plan_seals import PLAN_SEAL_UNREADABLE, PlanSeal, PlanSealRefused, plan_seals
from .research_api_errors import CodedErrorRoute
from .research_experiment_commands import ResearchExperimentStore
from .research_experiments import _extension_model_for_namespace, _has_table
from .route_access import declare_routes
from .store import _read_snapshot

router = APIRouter(route_class=CodedErrorRoute)

_EXPERIMENT_ID = re.compile(r"rexp_[0-9a-f]+")


class PlanSealOut(BaseModel):
    name: str
    snapshot_id: str
    digest: str
    experiment_id: str
    version: int
    module_id: str


class PlanSealRefusalOut(BaseModel):
    code: str
    detail: str


SEALS_NOTE = (
    "a locked plan that pins no sealed snapshot (such as a waived holdout) seals nothing and is "
    "not listed"
)


class PlanSealsOut(BaseModel):
    project_id: str
    state: Literal["ok", "unreadable"]
    seals: list[PlanSealOut]
    other_projects_sealed_count: int
    withheld_sealed_count: int
    refusal: PlanSealRefusalOut | None = None
    note: str = SEALS_NOTE


class _Mismatch(Exception):
    pass


def _named_seals(connection: sqlite3.Connection, seals: list[PlanSeal]) -> list[dict[str, Any]]:
    """``seals`` with each seal's input name and pinning version, read from the same locked
    versions in the same order ``plan_seals`` walks them. Any disagreement raises."""
    rows = connection.execute(
        """SELECT experiment_id, version, content_json FROM experiment_definition_versions
        WHERE status='locked' ORDER BY experiment_id, version"""
    ).fetchall()
    named: list[dict[str, Any]] = []
    for experiment_id, version, content_json in rows:
        extensions = json.loads(content_json).get("extensions", {})
        for namespace, extension in sorted(extensions.items()):
            owner = _extension_model_for_namespace(namespace)
            if owner is None:
                continue
            module_id, target = owner
            for item in target.plan_sealed_inputs(extension):
                named.append(
                    {
                        "name": item["name"],
                        "snapshot_id": item["snapshot_id"],
                        "digest": item["digest"],
                        "experiment_id": experiment_id,
                        "version": version,
                        "module_id": module_id,
                    }
                )
    expected = [(s.module_id, s.experiment_id, s.snapshot_id, s.digest) for s in seals]
    found = [(n["module_id"], n["experiment_id"], n["snapshot_id"], n["digest"]) for n in named]
    if found != expected:
        raise _Mismatch
    return named


def _snapshot_project(connection: sqlite3.Connection, snapshot_id: str) -> str | None:
    if not _has_table(connection, "source_snapshots"):
        return None
    row = connection.execute(
        "SELECT project_id FROM source_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()
    return None if row is None else row[0]


_UNREADABLE_DETAIL = "the plan seals could not be read"


def _unreadable(project_id: str, detail: str, *, owner: bool) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "state": "unreadable",
        "seals": [],
        "other_projects_sealed_count": 0,
        "withheld_sealed_count": 0,
        "refusal": {
            "code": PLAN_SEAL_UNREADABLE,
            "detail": _EXPERIMENT_ID.sub("an experiment", detail) if owner else _UNREADABLE_DETAIL,
        },
        "note": SEALS_NOTE,
    }


class PlanSealReadStore(ResearchExperimentStore):
    def project_plan_seals(self, principal, project_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            with _read_snapshot(connection):
                live = self._actor(connection, principal)
                self._require_reader(connection, live)
                self._project(connection, live, project_id)
                owner = self._is_owner(connection, live)
                try:
                    seals = plan_seals(connection)
                    named = _named_seals(connection, seals)
                    projects = {
                        snapshot_id: _snapshot_project(connection, snapshot_id)
                        for snapshot_id in {seal["snapshot_id"] for seal in named}
                    }
                except PlanSealRefused as refused:
                    return _unreadable(project_id, refused.detail, owner=owner)
                except Exception:
                    return _unreadable(project_id, _UNREADABLE_DETAIL, owner=owner)
                listed: list[dict[str, Any]] = []
                others = withheld = 0
                readable: dict[str, bool] = {}
                for seal in named:
                    if projects[seal["snapshot_id"]] != project_id:
                        others += 1
                        continue
                    experiment_id = seal["experiment_id"]
                    if experiment_id not in readable:
                        experiment = self._experiment(connection, experiment_id)
                        readable[experiment_id] = self._may_read(
                            connection, live, experiment, owner=owner
                        )
                    if readable[experiment_id]:
                        listed.append(seal)
                    else:
                        withheld += 1
        finally:
            connection.close()
        return {
            "project_id": project_id,
            "state": "ok",
            "seals": listed,
            "other_projects_sealed_count": others,
            "withheld_sealed_count": withheld,
            "refusal": None,
            "note": SEALS_NOTE,
        }


def plan_seal_store(request: Request) -> PlanSealReadStore:
    return request.app.state.plan_seal_reads


Seals = Annotated[PlanSealReadStore, Depends(plan_seal_store)]


@router.get("/projects/{project_id}/plan-seals", response_model=PlanSealsOut)
def list_plan_seals(project_id: str, actor: Actor, store: Seals) -> dict[str, Any]:
    """The project's plan seals; other projects' seals only as a count. A locked plan that pins
    no sealed snapshot seals nothing and is not listed. Writes nothing."""
    return store.project_plan_seals(actor, project_id)


# Route access (ADR 0202). Each class carries over the permission this router's handlers
# already enforce, as listed in the research tool manifest (``tessera_mcp.tool_manifest``):
# agent reads ``read``, agent proposals ``propose``, owner-signed delegated decisions
# ``decide_delegated``, and the instance owner's decisions ``owner``.
declare_routes(
    router,
    {
        "GET /projects/{project_id}/plan-seals": "read",
    },
)
