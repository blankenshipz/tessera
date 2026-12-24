"""Dry-run plan validation and the experiment schema read (both read-only).

``POST /experiments/validate`` (alias ``/experiment-definitions/validate``) checks a plan or
gate document (the experiment content with its module ``extensions``) the way a create or a
new version would, and stores nothing:
no experiment, no version, no event, no idempotency record. It is a POST only because the
document travels in the body; like the binding check and the judge it needs
``experiments:read`` (or a person), not ``experiments:propose``. The answer is
``{"valid", "errors": [{"path", "message"}], "digest"}``: ``path`` is the dotted field path
(``extensions.<namespace>.<field>`` for a module field, ``""`` for the whole document) and
``digest`` is the content digest the plan would be stored under, given only when it is valid.
Every answer also carries the fixed ``note``: ``valid`` means the document's fields validate,
not that the plan will lock or activate. Locking and module activation run further checks this
dry run does not (the module's instance-config and activation hooks, such as a trading plan's
pinned sealed snapshot or ``seal_waiver`` and its pinned inputs). A module failure while
checking an extension (or an unexpected failure of the whole-document check, at path ``""``)
is an error entry naming only the exception class, never a 500; the server logs the traceback.

``GET /experiment-schema`` returns the JSON Schema of the domain-neutral experiment and of each
module extension model, from a registered module or else an installed, loadable one (the same
resolution validation uses; nothing is registered or enabled). ``?namespace=`` narrows the
extensions to one namespace; an unknown namespace is ``not_found``.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from .external_agent_api import Actor
from .objective_scores import ObjectiveScoreRefused, select_score_kind
from .research_api_errors import CodedErrorRoute
from .research_experiment_api import ExperimentContent
from .research_experiment_commands import ResearchExperimentStore
from .research_experiments import (
    MAX_CONTENT_BYTES,
    Experiment,
    _extension_model_for_namespace,
    validate_experiment_content,
)
from .route_access import declare_routes
from .store import NotFound

logger = logging.getLogger(__name__)

router = APIRouter(route_class=CodedErrorRoute)

NamespaceQuery = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class ValidatePlan(BaseModel):
    """A plan or gate document to check. Nothing is stored."""

    model_config = ConfigDict(extra="forbid")

    content: ExperimentContent


class FieldErrorOut(BaseModel):
    path: str
    message: str


VALIDATION_NOTE = (
    "valid means the document's fields validate; locking and module activation run further "
    "checks this dry run does not"
)


class PlanValidationOut(BaseModel):
    valid: bool
    errors: list[FieldErrorOut]
    digest: str | None = None
    note: str = VALIDATION_NOTE


class ExtensionSchemaOut(BaseModel):
    namespace: str
    module_id: str
    registered: bool
    json_schema: dict[str, Any]


class ExperimentSchemaOut(BaseModel):
    experiment: dict[str, Any]
    extensions: list[ExtensionSchemaOut]


def _path(*parts: Any) -> str:
    return ".".join(str(part) for part in parts)


def _failure(error: Exception, namespace: str | None) -> str:
    """The fixed message for an unexpected failure, logged with its traceback here only."""
    name = type(error).__name__
    if namespace is None:
        logger.exception("dry-run plan validation failed (%s)", name)
        return f"validation failed ({name})"
    logger.exception("dry-run validation of extension %r failed (%s)", namespace, name)
    return f"the module's validation failed ({name})"


def _errors(error: ValidationError, *prefix: Any) -> list[dict[str, str]]:
    return [
        {"path": _path(*prefix, *item["loc"]), "message": item["msg"]} for item in error.errors()
    ]


def plan_validation(content: dict[str, Any]) -> dict[str, Any]:
    """Every field error in ``content`` (base fields, then each extension), or its digest."""
    if len(json.dumps(content, separators=(",", ":"))) > MAX_CONTENT_BYTES:
        return _invalid([{"path": "", "message": "experiment content is too large"}])
    try:
        Experiment.model_validate(content)
    except ValidationError as error:
        return _invalid(_errors(error))
    errors: list[dict[str, str]] = []
    for namespace, data in sorted(content.get("extensions", {}).items()):
        where = _path("extensions", namespace)
        try:
            errors.extend(_extension_errors(namespace, data))
        except Exception as error:
            errors.append({"path": where, "message": _failure(error, namespace)})
    if errors:
        return _invalid(errors)
    try:
        _, digest = validate_experiment_content(content)
    except ValidationError as error:
        return _invalid(_errors(error))
    except ValueError as error:
        return _invalid([{"path": "", "message": str(error)}])
    except Exception as error:
        return _invalid([{"path": "", "message": _failure(error, None)}])
    return {"valid": True, "errors": [], "digest": digest, "note": VALIDATION_NOTE}


def _extension_errors(namespace: str, data: Any) -> list[dict[str, str]]:
    """Field errors in one extension; any other failure of the owning module raises."""
    where = _path("extensions", namespace)
    try:
        select_score_kind(data)
    except ObjectiveScoreRefused as error:
        return [{"path": where, "message": str(error)}]
    owner = _extension_model_for_namespace(namespace)
    if owner is None:
        message = "no registered or installed module owns this extension namespace"
        return [{"path": where, "message": message}]
    module_id, target = owner
    hook = getattr(target, "experiment_extension_model", None)
    if not callable(hook):
        return [{"path": where, "message": f"module {module_id} declares no experiment extension"}]
    try:
        hook().model_validate(data)
    except ValidationError as error:
        return _errors(error, "extensions", namespace)
    return []


def _invalid(errors: list[dict[str, str]]) -> dict[str, Any]:
    return {"valid": False, "errors": errors, "digest": None, "note": VALIDATION_NOTE}


def _extension_schemas() -> list[dict[str, Any]]:
    """Each module's extension schema, by namespace, resolved as validation resolves it."""
    from .research_modules import _MODULES, discover_installed, module_namespace

    module_ids = [recorded.manifest.module_id for recorded in _MODULES.values()]
    module_ids += [item["manifest"].module_id for item in discover_installed()]
    registered = {recorded.manifest.module_id for recorded in _MODULES.values()}
    found: dict[str, dict[str, Any]] = {}
    for module_id in module_ids:
        namespace = module_namespace(module_id)
        if namespace in found:
            continue
        owner = _extension_model_for_namespace(namespace)
        if owner is None or owner[0] != module_id:
            continue
        hook = getattr(owner[1], "experiment_extension_model", None)
        if not callable(hook):
            continue
        found[namespace] = {
            "namespace": namespace,
            "module_id": module_id,
            "registered": module_id in registered,
            "json_schema": hook().model_json_schema(),
        }
    return [found[namespace] for namespace in sorted(found)]


class ExperimentValidateStore(ResearchExperimentStore):
    def _authorize_read(self, principal) -> None:
        connection = self._connect()
        try:
            self._require_reader(connection, self._actor(connection, principal))
        finally:
            connection.close()

    def validate_plan(self, principal, content: dict[str, Any]) -> dict[str, Any]:
        self._authorize_read(principal)
        return plan_validation(content)

    def experiment_schema(self, principal, namespace: str | None) -> dict[str, Any]:
        self._authorize_read(principal)
        extensions = _extension_schemas()
        if namespace is not None:
            extensions = [item for item in extensions if item["namespace"] == namespace]
            if not extensions:
                raise NotFound("No installed module declares that extension namespace.")
        return {"experiment": Experiment.model_json_schema(), "extensions": extensions}


def experiment_validation(request: Request) -> ExperimentValidateStore:
    return request.app.state.experiment_validation


Validation = Annotated[ExperimentValidateStore, Depends(experiment_validation)]


@router.post("/experiments/validate", response_model=PlanValidationOut)
@router.post("/experiment-definitions/validate", response_model=PlanValidationOut)
def validate_plan(body: ValidatePlan, actor: Actor, store: Validation) -> dict[str, Any]:
    """Read-only: field errors in a plan or gate document, or the digest it would have.
    ``valid`` means the fields validate, not that the plan will lock or activate: locking and
    module activation run further checks. Stores nothing; needs no idempotency key."""
    return store.validate_plan(actor, body.content)


@router.get("/experiment-schema", response_model=ExperimentSchemaOut)
def experiment_schema(
    actor: Actor,
    store: Validation,
    namespace: Annotated[NamespaceQuery | None, Query()] = None,
) -> dict[str, Any]:
    """Read-only: the experiment's JSON Schema and each module's extension schema."""
    return store.experiment_schema(actor, namespace)


# Route access (ADR 0202). Each class carries over the permission this router's handlers
# already enforce, as listed in the research tool manifest (``tessera_mcp.tool_manifest``):
# agent reads ``read``, agent proposals ``propose``, owner-signed delegated decisions
# ``decide_delegated``, and the instance owner's decisions ``owner``.
declare_routes(
    router,
    {
        "POST /experiment-definitions/validate": "read",
        "GET /experiment-schema": "read",
        "POST /experiments/validate": "read",
    },
)
