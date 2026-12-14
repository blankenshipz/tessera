"""Research-module registry and loader (ADR 0192).

A research module is an installable unit of domain vocabulary and narrow policy
(Trading, later Robotics). It is not a compute provider and must not replace a
registered module, widen trust, or write approvals. Installing a package only
makes a module discoverable. ``configure_modules`` registers a module only when
this instance has an approved enabled row in the control database whose module
digest and config still match what is installed. With no modules enabled (the
default), nothing registers. Tests may still call ``register_module`` /
``load_plugin`` explicitly.

The module digest is the canonical digest of the *effective* manifest: the
module's declared manifest plus the JSON Schema of its config model and a
sha256 pin of every file in its package (code, package data such as a
pre-registration card). An upgrade that changes any of those changes the
digest, so stale pins, approvals, and enabled rows stop matching.

Vocabulary is data: the categories a module adds are the ones its manifest
declares in ``metric_vocabulary``, all under the module's own namespace (the
last segment of ``module_id``). An optional ``register()`` hook still runs, but
the registry refuses and rolls back a module whose hook adds undeclared
vocabulary or changes any core registry (providers, go authority, program
budgets, provider trust, core categories).

The entry-point groups are ``tessera.research_modules`` and the compatibility
alias ``tessera.research_packs``. Loader shape follows
``campaign_providers.load_plugin``.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import inspect
import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, StringConstraints, model_serializer, model_validator

from .research_models import NonBlank200, StrictResearchRequest
from .store import Conflict, canonical_digest

ModuleId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=200,
        pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$",
    ),
]
# Review 2, L-12: a module id has at least one dot (``vendor.name``), so no module id can
# collide with a fixed route segment such as ``/modules/proposals``.
DottedModuleId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=3,
        max_length=200,
        pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$",
    ),
]
NamespacedCategory = Annotated[
    str,
    StringConstraints(
        min_length=3, max_length=200, pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"
    ),
]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
PinPath = Annotated[str, StringConstraints(min_length=1, max_length=400, pattern=r"^[^\\]+$")]

ENTRY_POINT_GROUPS = ("tessera.research_modules", "tessera.research_packs")
PLUGIN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
MAX_PINNED_FILES = 512
MAX_PINNED_BYTES = 16 * 1024 * 1024
_SKIP_SUFFIXES = (".pyc", ".pyo")

# Codes a spec pin can be refused with (ADR 0192 section 3).
MODULE_UNAVAILABLE = "module_unavailable"
MODULE_DIGEST_MISMATCH = "module_digest_mismatch"
MODULE_CONFIG_DIGEST_MISMATCH = "module_config_digest_mismatch"
MODULE_CONFIG_DIGEST_REQUIRED = "module_config_digest_required"
MODULE_PIN_CODES = frozenset(
    {
        MODULE_UNAVAILABLE,
        MODULE_DIGEST_MISMATCH,
        MODULE_CONFIG_DIGEST_MISMATCH,
        MODULE_CONFIG_DIGEST_REQUIRED,
    }
)


class ModulePinRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """A spec's module pin does not match the live registry (409 at the API).

    Also a ``ValueError`` so existing ``except ValueError`` refusal paths keep the code.
    ``str(error)`` is exactly the code.
    """

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class MetricVocabularyEntry(StrictResearchRequest):
    name: NamespacedCategory
    display_name: NonBlank200
    unit: NonBlank200 | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_unit(self, handler):
        value = handler(self)
        if self.unit is None:
            value.pop("unit", None)
        return value


class ResearchModuleManifest(StrictResearchRequest):
    """Digest-pinned declaration of a research module.

    Absent optional fields are omitted from the canonical dump so a later
    additive field does not churn existing pins.
    """

    module_id: DottedModuleId
    module_version: NonBlank200
    contract_version: NonBlank200
    display_name: NonBlank200
    interfaces: Annotated[list[NonBlank200], Field(max_length=32)] = []  # noqa: RUF012
    # JSON Schema of the module's pydantic config model, with defaults. Filled by the
    # registry from ``config_model()``; omitted when the module has no configuration.
    config_schema: dict[str, Any] | None = None
    # trading | robotics | ... (chemistry is not a domain module).
    domain: NonBlank200 | None = None
    # Check ids admission must not skip for a campaign that pins this module.
    required_checks: Annotated[list[NonBlank200], Field(max_length=32)] = []  # noqa: RUF012
    # The only categories this module may add, all under its own namespace.
    metric_vocabulary: Annotated[list[MetricVocabularyEntry], Field(max_length=64)] = []  # noqa: RUF012
    # sha256 of every file in the module's package, keyed by relative path. Filled by the
    # registry from the installed files; a declared value must match them.
    content_pins: dict[PinPath, Sha256Hex] | None = None

    @model_validator(mode="after")
    def _unique_entries(self) -> ResearchModuleManifest:
        if len(set(self.interfaces)) != len(self.interfaces):
            raise ValueError("module interfaces must be unique")
        if len(set(self.required_checks)) != len(self.required_checks):
            raise ValueError("module required_checks must be unique")
        names = [entry.name for entry in self.metric_vocabulary]
        if len(set(names)) != len(names):
            raise ValueError("module metric_vocabulary names must be unique")
        namespace = module_namespace(self.module_id) + "."
        for name in names:
            if not name.startswith(namespace):
                raise ValueError(f"metric category {name!r} must be under {namespace!r}")
        return self

    @model_serializer(mode="wrap")
    def _omit_empty_fields(self, handler):
        value = handler(self)
        for key in ("interfaces", "required_checks", "metric_vocabulary"):
            if not getattr(self, key):
                value.pop(key, None)
        for key in ("config_schema", "domain", "content_pins"):
            if getattr(self, key) is None:
                value.pop(key, None)
        return value


def module_namespace(module_id: str) -> str:
    """The category namespace a module owns: the last segment of its id."""
    return module_id.rsplit(".", 1)[-1]


@dataclass(frozen=True)
class RegisteredModule:
    manifest: ResearchModuleManifest
    digest: str
    plugin_name: str | None
    target: Any
    categories: tuple[str, ...] = field(default_factory=tuple)
    config_digest: str | None = None
    config_model: Any = None


_MODULES: dict[str, RegisteredModule] = {}
_PLUGIN_NAMES: dict[str, str] = {}  # plugin name -> module_id
_DISCOVERY: dict[tuple[str, str, str], dict[str, Any]] = {}


def manifest_digest(manifest: ResearchModuleManifest) -> str:
    """Canonical digest of the manifest as it would be pinned on a spec or receipt."""
    return canonical_digest(manifest.model_dump(mode="json"))


# -- effective manifest: config schema and content pins ----------------------------------


def _config_model(target: Any) -> Any:
    config_fn = getattr(target, "config_model", None)
    return config_fn() if callable(config_fn) else None


def config_schema_of(model: Any) -> dict[str, Any] | None:
    if model is None or not getattr(model, "model_fields", None):
        return None
    return model.model_json_schema()


def _content_root(target: Any) -> Path | None:
    """The package directory (or single file) whose bytes define this module."""
    if inspect.ismodule(target):
        module = target
    elif inspect.isclass(target):
        module = inspect.getmodule(target)
    else:
        module = inspect.getmodule(type(target))
    if module is None:
        return None
    paths = getattr(module, "__path__", None)
    if paths:
        return Path(next(iter(paths)))
    filename = getattr(module, "__file__", None)
    return None if filename is None else Path(filename)


def content_pins(target: Any) -> dict[str, str]:
    """sha256 of every file under the module's package (or its single source file)."""
    root = _content_root(target)
    if root is None or not root.exists():
        raise ValueError("research module has no installed files to pin")
    files: list[Path]
    if root.is_dir():
        files = sorted(
            path
            for path in root.rglob("*")
            if path.is_file()
            and "__pycache__" not in path.relative_to(root).parts
            and not path.name.endswith(_SKIP_SUFFIXES)
        )
        base = root
    else:
        files, base = [root], root.parent
    if len(files) > MAX_PINNED_FILES:
        raise ValueError("research module package has too many files to pin")
    pins: dict[str, str] = {}
    total = 0
    for path in files:
        data = path.read_bytes()
        total += len(data)
        if total > MAX_PINNED_BYTES:
            raise ValueError("research module package is too large to pin")
        pins[path.relative_to(base).as_posix()] = hashlib.sha256(data).hexdigest()
    return pins


SPLIT_POLICY_KINDS = frozenset({"purged_walk_forward"})


def _check_split_policy(target: Any) -> None:
    """A module declaring SplitPolicy must expose ``split_policy()`` naming a base split kind
    (it parameterises a base kind; it never adds its own split code).

    A module whose policy needs its instance config (Trading reads a locked plan) declares the
    kind with ``split_policy_kind()``; registration never calls such a ``split_policy()``
    without config, so there is no default plan to fall back to.
    """
    hook = getattr(target, "split_policy", None)
    if not callable(hook):
        raise ValueError("a SplitPolicy module must expose split_policy()")
    kind_hook = getattr(target, "split_policy_kind", None)
    if callable(kind_hook):
        kind = kind_hook()
    else:
        policy = hook()
        kind = policy.get("kind") if isinstance(policy, dict) else None
    if kind not in SPLIT_POLICY_KINDS:
        raise ValueError("split_policy() must name a Research-base split kind")


def effective_manifest(target: Any) -> tuple[ResearchModuleManifest, Any]:
    """The declared manifest with the config schema and content pins the registry binds."""
    manifest_fn = getattr(target, "manifest", None)
    if manifest_fn is None:
        raise ValueError("research module has no manifest()")
    manifest = manifest_fn()
    if not isinstance(manifest, ResearchModuleManifest):
        manifest = ResearchModuleManifest.model_validate(manifest)
    from .research_checks import unknown_checks

    unknown = unknown_checks(manifest.required_checks)
    if unknown:
        # Fail closed (H-3): a check id core cannot verify would otherwise be skipped silently.
        raise ValueError("unknown required check: " + ", ".join(unknown))
    if "SplitPolicy" in manifest.interfaces:
        _check_split_policy(target)
    model = _config_model(target)
    schema = config_schema_of(model)
    if manifest.config_schema is not None and manifest.config_schema != schema:
        raise ValueError("declared config_schema does not match the module's config model")
    pins = content_pins(target)
    if manifest.content_pins is not None and manifest.content_pins != pins:
        raise ValueError("module_content_mismatch: installed files differ from content_pins")
    effective = manifest.model_copy(update={"config_schema": schema, "content_pins": pins})
    # Re-validate so the effective manifest obeys the same rules as a declared one.
    return ResearchModuleManifest.model_validate(effective.model_dump(mode="json")), model


# -- core-registry guard ----------------------------------------------------------------


def _guard_snapshot() -> dict[str, Any]:
    """Identity of every process-global policy a module must not change."""
    from . import (
        campaign_gates,
        campaign_providers,
        evaluation_models,
        program_budget,
        provider_trust,
    )

    return {
        "providers": tuple(
            (key, id(value)) for key, value in sorted(campaign_providers._PROVIDERS.items())
        ),
        "go_classes": campaign_gates._GO_CLASSES,
        "program_budget": (id(program_budget._config), program_budget._broken),
        "provider_trust": id(getattr(provider_trust, "_current", None)),
        "core_categories": id(evaluation_models.CORE_METRIC_CATEGORIES),
    }


def register_module(target: Any, *, plugin_name: str | None = None) -> RegisteredModule:
    """Register one module object that exposes ``manifest()``.

    Declared vocabulary is registered from the manifest; ``register()``, if present,
    runs after. A failure at any point removes every category added since the call
    began and frees the id. A hook that adds undeclared vocabulary or changes any core
    registry is refused the same way. A registered module cannot be replaced.
    """
    from .evaluation_models import (
        register_metric_category,
        registered_metric_categories,
        unregister_metric_category,
    )

    manifest, model = effective_manifest(target)
    module_id = manifest.module_id
    if module_id in _MODULES:
        raise ValueError(f"Research module already registered: {module_id}")
    namespace = module_namespace(module_id)
    for other in _MODULES.values():
        if module_namespace(other.manifest.module_id) == namespace:
            raise ValueError(
                f"metric namespace {namespace!r} is already owned by {other.manifest.module_id}"
            )
    digest = manifest_digest(manifest)
    before = set(registered_metric_categories())
    guard = _guard_snapshot()
    _MODULES[module_id] = RegisteredModule(
        manifest=manifest,
        digest=digest,
        plugin_name=plugin_name,
        target=target,
        config_model=model,
    )
    if plugin_name is not None:
        _PLUGIN_NAMES[plugin_name] = module_id
    try:
        for entry in manifest.metric_vocabulary:
            register_metric_category(entry.name, display_name=entry.display_name)
        hook = getattr(target, "register", None)
        if callable(hook):
            hook()
        added = set(registered_metric_categories()) - before
        declared = {entry.name for entry in manifest.metric_vocabulary}
        if added - declared:
            raise ValueError(
                "research module registered undeclared metric categories: "
                + ", ".join(sorted(added - declared))
            )
        if _guard_snapshot() != guard:
            raise ValueError("research module may not change core registries or policy")
    except BaseException:
        for name in set(registered_metric_categories()) - before:
            unregister_metric_category(name)
        _MODULES.pop(module_id, None)
        if plugin_name is not None:
            _PLUGIN_NAMES.pop(plugin_name, None)
        raise
    recorded = RegisteredModule(
        manifest=manifest,
        digest=digest,
        plugin_name=plugin_name,
        target=target,
        categories=tuple(sorted(added)),
        config_model=model,
    )
    _MODULES[module_id] = recorded
    return recorded


def unregister_module(module_id: str) -> None:
    """Drop a registered module and any metric categories it added."""
    recorded = _MODULES.pop(module_id, None)
    if recorded is None:
        return
    if recorded.plugin_name is not None:
        _PLUGIN_NAMES.pop(recorded.plugin_name, None)
    if recorded.categories:
        from .evaluation_models import unregister_metric_category

        for name in recorded.categories:
            unregister_metric_category(name)


def reset_modules() -> None:
    """Tests only: drop every registered module and the discovery cache."""
    for module_id in list(_MODULES):
        unregister_module(module_id)
    _MODULES.clear()
    _PLUGIN_NAMES.clear()
    _DISCOVERY.clear()


def get_module(module_id: str) -> RegisteredModule:
    try:
        return _MODULES[module_id]
    except KeyError:
        raise KeyError(f"Unknown research module: {module_id!r}") from None


def stamp_registered_config(module_id: str, config_digest: str | None) -> None:
    """Record the instance config digest on an already-registered module."""
    recorded = get_module(module_id)
    _MODULES[module_id] = replace(recorded, config_digest=config_digest)


def module_ids() -> tuple[str, ...]:
    return tuple(_MODULES)


# -- discovery --------------------------------------------------------------------------


def _entry_points(group: str) -> Any:
    """Installed entry points of one group (a seam tests patch to install a module)."""
    return importlib.metadata.entry_points(group=group)


def _plugin_module(name: str) -> Any:
    """Resolve an operator-named plugin: an installed entry point first, else a dotted module."""
    if not PLUGIN_NAME_RE.match(name):
        raise ValueError(f"Invalid research module plugin name {name!r}")
    for group in ENTRY_POINT_GROUPS:
        for entry in _entry_points(group):
            if entry.name == name:
                return entry.load()
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as error:
        if error.name == name.split(".", 1)[0] or error.name == name:
            raise ValueError(f"Research module plugin {name!r} is not installed") from None
        raise


def load_plugin(name: str) -> RegisteredModule:
    """Load one plugin and register it. A plugin may not replace a registered module."""
    if name in _PLUGIN_NAMES:
        return _MODULES[_PLUGIN_NAMES[name]]
    target = _plugin_module(name)
    before = set(_MODULES)
    try:
        if hasattr(target, "manifest"):
            return register_module(target, plugin_name=name)
        register = getattr(target, "register_module", None)
        if register is None and callable(target):
            register = target
        if register is None:
            raise ValueError(
                f"Research module plugin {name!r} has no manifest() or register_module"
            )
        register()
        added = set(_MODULES) - before
        if len(added) != 1:
            raise ValueError(f"Research module plugin {name!r} registered no module")
        module_id = next(iter(added))
        _PLUGIN_NAMES[name] = module_id
        return _MODULES[module_id]
    except BaseException:
        for module_id in set(_MODULES) - before:
            unregister_module(module_id)
        raise


def _discover_entry(entry: Any) -> dict[str, Any]:
    key = (entry.group, entry.name, entry.value)
    cached = _DISCOVERY.get(key)
    if cached is not None:
        return cached
    try:
        target = entry.load()
        manifest, model = effective_manifest(target)
        item: dict[str, Any] = {
            "plugin_name": entry.name,
            "target": target,
            "manifest": manifest,
            "digest": manifest_digest(manifest),
            "config_model": model,
            "broken": None,
        }
    except Exception as error:  # noqa: BLE001 - one broken package must not hide the others
        item = {"plugin_name": entry.name, "broken": f"{type(error).__name__}: {error}"[:300]}
    _DISCOVERY[key] = item
    return item


def discover_all() -> tuple[dict[str, Any], ...]:
    """Every installed entry point, including broken ones (``broken`` holds the reason)."""
    seen: set[str] = set()
    found: list[dict[str, Any]] = []
    for group in ENTRY_POINT_GROUPS:
        for entry in _entry_points(group):
            if entry.name in seen:
                continue
            seen.add(entry.name)
            found.append(_discover_entry(entry))
    return tuple(found)


def discover_installed() -> tuple[dict[str, Any], ...]:
    """Installed, loadable entry-point modules, without registering or enabling them."""
    return tuple(item for item in discover_all() if item["broken"] is None)


def installed_module(module_id: str) -> dict[str, Any] | None:
    for item in discover_installed():
        if item["manifest"].module_id == module_id:
            return item
    return None


# -- instance activation ------------------------------------------------------------------


_REFUSAL_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_REFUSAL_DETAIL_MAX = 200


class InstanceConfigRefused(ValueError):
    """A module's instance-config hook refusing with a code and a reason it wrote itself.

    Core relays ``config_refused:<code>`` and a one-line detail. Any other exception from the
    hook stays the bare ``config_refused``: its text could echo config values, which may hold
    secret references, so only text a module author wrote as a refusal reason is relayed.
    """

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _refusal_detail(detail: Any) -> str:
    text = str(detail) if detail is not None else ""
    lines = text.splitlines()
    return (lines[0] if lines else "")[:_REFUSAL_DETAIL_MAX]


def instance_config_refusal(
    target: Any, config: dict[str, Any], connection: sqlite3.Connection
) -> tuple[str, str | None] | None:
    """Run the module's ``validate_instance_config(config, resolve=...)`` hook, if it has one.

    The hook checks what a schema cannot: for Trading, that ``experiment_ref`` names the current
    locked plan. ``resolve`` reads a locked experiment's extension over this connection and
    refuses a missing, unlocked or superseded one. Returns ``(problem, detail)`` or None when it
    passes. ``detail`` is set only for an ``InstanceConfigRefused`` with a well-formed code: its
    first line, at most 200 characters. Every other failure is a bare code with no detail.
    """
    hook = getattr(target, "validate_instance_config", None)
    if not callable(hook):
        return None
    from .research_experiments import ExperimentBindingRefused, locked_experiment_extension

    def resolve(experiment_id: str, content_digest: str, namespace: str) -> dict[str, Any]:
        return locked_experiment_extension(connection, experiment_id, content_digest, namespace)

    try:
        hook(config, resolve=resolve)
    except ExperimentBindingRefused as error:
        return f"config_refused:{error.code}", None
    except InstanceConfigRefused as error:
        code = getattr(error, "code", None)
        if not isinstance(code, str) or _REFUSAL_CODE.fullmatch(code) is None:
            return "config_refused", None
        return f"config_refused:{code}", _refusal_detail(getattr(error, "detail", None))
    except sqlite3.OperationalError:
        raise  # transient storage trouble is not a verdict on the config
    except Exception:  # noqa: BLE001 - any hook refusal keeps the module inactive
        return "config_refused", None
    return None


def instance_config_problem(
    target: Any, config: dict[str, Any], connection: sqlite3.Connection
) -> str | None:
    """The short code of ``instance_config_refusal``, or None when the hook passes."""
    refusal = instance_config_refusal(target, config, connection)
    return None if refusal is None else refusal[0]


def activation_problem(
    item: dict[str, Any] | None,
    row: dict[str, Any],
    connection: sqlite3.Connection | None = None,
) -> str | None:
    """Why an enabled row cannot activate, or None when it can.

    With a connection the module's instance-config hook runs too (``instance_config_problem``);
    every activation path (startup, after an approval, after an experiment lock) passes one.
    """
    from .research_module_state import validate_module_config

    if item is None:
        return "not_installed"
    if item["digest"] != row["module_digest"]:
        return "digest_mismatch"
    try:
        _, digest = validate_module_config(item.get("config_model"), row["config"])
    except ValueError:
        return "config_invalid"
    if digest != row["config_digest"]:
        return "config_digest_mismatch"
    if connection is not None:
        return instance_config_problem(item["target"], row["config"], connection)
    return None


def _activate(item: dict[str, Any], row: dict[str, Any]) -> str | None:
    module_id = row["module_id"]
    if module_id not in _MODULES:
        try:
            register_module(item["target"], plugin_name=item["plugin_name"])
        except Exception as error:  # noqa: BLE001 - reported, never half-registered
            return f"register_failed: {type(error).__name__}"[:120]
    elif get_module(module_id).digest != item["digest"]:
        return "registered_digest_mismatch"
    stamp_registered_config(module_id, row["config_digest"])
    return None


def reconcile_module(connection: sqlite3.Connection, module_id: str) -> tuple[bool, str | None]:
    """Make this process's registry match the instance row for one module.

    Returns (active, problem). Called after a committed approval and at startup;
    idempotent.
    """
    from .research_module_state import get_state

    row = get_state(connection, module_id)
    if row is None or not row["enabled"]:
        unregister_module(module_id)
        return False, None
    item = installed_module(module_id)
    problem = activation_problem(item, row, connection)
    if problem is None:
        problem = _activate(item, row)
    if problem is not None:
        unregister_module(module_id)
        return False, problem
    return True, None


def reconcile_enabled_modules(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Re-check every enabled module (after an experiment lock can supersede a module's plan).

    Returns one entry per enabled module: ``module_id``, ``active`` and ``activation_problem``.
    """
    from .research_module_state import enabled_rows

    result = []
    for row in enabled_rows(connection):
        if not row["enabled"]:
            continue
        active, problem = reconcile_module(connection, row["module_id"])
        result.append(
            {"module_id": row["module_id"], "active": active, "activation_problem": problem}
        )
    return result


def configure_modules(
    *, database_path: Path | str | None = None, audit_skips: bool = True
) -> tuple[str, ...]:
    """Discover installed modules and register only those enabled for this instance.

    With no database path, or with no enabled rows, nothing is registered. A row that
    cannot activate (not installed, digest or config mismatch, failed registration) is
    skipped and recorded as a ``research_module.activation_skipped`` operator audit event,
    unless ``audit_skips`` is False: a read-only caller (a local status CLI) then writes
    nothing, and the control service still records the skip when it starts.
    """
    if database_path is None or not Path(database_path).exists():
        # No instance database yet means no enabled rows; never create one here.
        return module_ids()
    from .research_module_state import enabled_rows
    from .store import _connect, utc_now

    connection = _connect(Path(database_path))
    try:
        rows = [row for row in enabled_rows(connection) if row["enabled"]]
        skipped: list[tuple[str, str]] = []
        for row in rows:
            active, problem = reconcile_module(connection, row["module_id"])
            if not active and problem is not None:
                skipped.append((row["module_id"], problem))
        if skipped and audit_skips:
            from . import provider_trust

            try:
                connection.execute("BEGIN IMMEDIATE")
                now = utc_now()
                for module_id, problem in skipped:
                    provider_trust.audit_operator_event(
                        connection,
                        "research_module.activation_skipped",
                        "denied",
                        "system",
                        {"module_id": module_id, "reason": problem},
                        now,
                    )
                connection.execute("COMMIT")
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
    finally:
        connection.close()
    return module_ids()


# -- spec pins --------------------------------------------------------------------------


def require_pinned_module(module_id: str, module_digest: str) -> RegisteredModule:
    """Refuse a pin whose module is missing or whose digest does not match the registry."""
    if module_id not in _MODULES:
        raise ModulePinRefused(MODULE_UNAVAILABLE)
    recorded = _MODULES[module_id]
    if recorded.digest != module_digest:
        raise ModulePinRefused(MODULE_DIGEST_MISMATCH)
    return recorded


def check_spec_module(spec: Any) -> None:
    """No-op when the spec has no module pin; otherwise require a live matching module.

    A module with a non-empty config requires the spec to pin ``config_digest`` too, so
    the receipt always names the config the run used.
    """
    module_id = getattr(spec, "module_id", None)
    module_digest = getattr(spec, "module_digest", None)
    if module_id is None and module_digest is None:
        return
    if module_id is None or module_digest is None:
        raise ValueError("module_id and module_digest must be set together")
    recorded = require_pinned_module(module_id, module_digest)
    config_digest = getattr(spec, "config_digest", None)
    if config_digest is None:
        if recorded.manifest.config_schema is not None:
            raise ModulePinRefused(MODULE_CONFIG_DIGEST_REQUIRED)
        return
    if recorded.config_digest is None or recorded.config_digest != config_digest:
        raise ModulePinRefused(MODULE_CONFIG_DIGEST_MISMATCH)


def pinned_required_checks(spec: Any) -> tuple[str, ...]:
    """Required check ids of the live module a spec pins (empty when unpinned)."""
    module_id = getattr(spec, "module_id", None)
    if module_id is None or module_id not in _MODULES:
        return ()
    return tuple(_MODULES[module_id].manifest.required_checks)


def receipt_module_fields(spec_json: str) -> dict[str, str]:
    """Optional receipt keys, omitted when the spec has no pin so existing receipts keep shape."""
    try:
        payload = json.loads(spec_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    module_id = payload.get("module_id")
    module_digest = payload.get("module_digest")
    if not isinstance(module_id, str) or not isinstance(module_digest, str):
        return {}
    fields = {"module_id": module_id, "module_digest": module_digest}
    config_digest = payload.get("config_digest")
    if isinstance(config_digest, str):
        fields["config_digest"] = config_digest
    return fields
