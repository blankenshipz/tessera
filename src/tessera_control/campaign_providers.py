"""Compute provider plugins for campaign stages (ADR 0040).

The runner core calls only this protocol. A provider never writes state outside the
runner connection under the runner lease, and every external effect goes through a
delegated step (``campaign_delegation.STEP_TABLE``) that the provider declares.
This module imports no vendor module at import time.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

# Built-in kinds; a plugin may declare another lowercase slug (``route_*`` kinds name an
# ``execution_targets`` target, ``worker_grant`` runs through a worker grant).
ProviderKind = str
KNOWN_KINDS = ("worker_grant", "salad_route")
PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_OUTPUT_BYTES_LIMIT = 1 << 40
# Worker grants one principal may hold at once, and the largest scratch ceiling a provider may
# declare (the operator file accepts no more than either).
MAX_WORKER_SLOTS = 8
MAX_SCRATCH_BYTES = 64 * 1024**3
TrustClass = Literal["public", "private_code_approved", "private_derived"]
TRUST_CLASSES: tuple[TrustClass, ...] = ("public", "private_code_approved", "private_derived")
SettlementBasis = Literal[
    "local_zero",
    "unclaimed_zero",
    "human_charge",
    "human_reconcile",
    "guardian_bounded_hold",
    "provider_billed",
    "provider_absent_zero",
]
# Who administers the machine that receives a stage's data. ``operator_host`` is the operator's
# own host; ``operator_dedicated`` a rented single-tenant machine only the operator administers;
# ``third_party_shared`` everything else. Licensed data (``licensed_inputs``) is admitted by tier.
CustodyTier = Literal["third_party_shared", "operator_host", "operator_dedicated"]
CUSTODY_TIERS: tuple[CustodyTier, ...] = (
    "third_party_shared",
    "operator_host",
    "operator_dedicated",
)
Outcome = Literal["running", "succeeded", "failed_transient", "failed_permanent", "unknown"]
PrepareResult = Literal["ready", "progress", "waiting"]


@dataclass(frozen=True)
class OutputLimits:
    max_files: int
    max_total_bytes: int
    max_file_bytes: int


class _DerivedTier(str):
    """A tier read off ``third_party``, not set by the operator: ``dataclasses.replace`` derives
    it again instead of carrying it over as if it had been set."""


def check_custody_tier(tier: Any, *, third_party: Any, billable: Any) -> None:
    """Raise ValueError when a tier contradicts what the descriptor declares."""
    if tier not in CUSTODY_TIERS:
        raise ValueError(f"custody_tier must be one of {list(CUSTODY_TIERS)}")
    if (tier == "third_party_shared") != (third_party is not False):
        raise ValueError(f"custody_tier {tier} contradicts third_party={third_party}")
    if tier == "operator_dedicated" and billable is not False:
        raise ValueError("custody_tier operator_dedicated requires billable=False")


@dataclass(frozen=True)
class ProviderDescriptor:
    provider_id: str
    kind: ProviderKind
    runtimes: frozenset[str]
    # execution_targets name for route-based providers; None for worker grants.
    target: str | None
    billable: bool
    third_party: bool
    delegable_steps: frozenset[str]
    output_limits: OutputLimits
    worker_principal_id: str
    # Grants a worker principal may hold at once (ADR 0048); the operator sets it to the
    # number of pollers sharing the principal. Only worker-grant providers read it.
    worker_slots: int = 1
    # The largest scratch a stage may request from this provider's worker (ADR 0059): the
    # operator states what its worker's own ceiling grants, 64 MiB unless raised.
    max_scratch_bytes: int = 64 * 1024 * 1024
    # ADR 0123: registry destinations (``host[/path]`` prefixes) an image-build stage on this
    # provider may push to. Operator-owned; empty means no pushing build is accepted.
    build_repositories: tuple[str, ...] = ()
    # Optional ceiling on a stage image's compressed pull size (bytes); None means no ceiling
    # (the default). With ``strict_image_pull`` an image over it is refused at placement;
    # otherwise it is a recorded warning (see ``campaign_image_pull``).
    max_image_pull_bytes: int | None = None
    strict_image_pull: bool = False
    # Never None once built: unset, it follows ``third_party``. ``operator_dedicated`` comes only
    # from operator configuration, never from a spec.
    custody_tier: CustodyTier | None = None

    def __post_init__(self) -> None:
        if self.custody_tier is None or isinstance(self.custody_tier, _DerivedTier):
            # Anything but an explicit False is treated as shared (fail closed).
            tier = "operator_host" if self.third_party is False else "third_party_shared"
            object.__setattr__(self, "custody_tier", _DerivedTier(tier))
        else:
            check_custody_tier(
                self.custody_tier, third_party=self.third_party, billable=self.billable
            )


@dataclass(frozen=True)
class PlacementCapability:
    """What a provider is, for default placement (ADR 0088), reported per stage candidate.

    ``tier`` is ``local`` (capacity the operator hosts) or ``remote`` (rented capacity), and
    ``hardware`` is ``cpu`` or ``gpu``. A provider reports it from its own registration and the
    stage's configuration through the optional ``placement_capability(stage)`` method; placement
    reads only this, never a vendor name."""

    tier: Literal["local", "remote"]
    hardware: Literal["cpu", "gpu"]


def placement_capability_of(provider: Any, stage: Any) -> PlacementCapability | None:
    """The provider's own report for this stage candidate, else what its descriptor implies
    (a worker-grant provider is local CPU), else None (placement leaves it where it is)."""
    report = getattr(provider, "placement_capability", None)
    if callable(report):
        try:
            found = report(stage)
        except Exception:  # noqa: BLE001 - an unreadable stage config is not placed first
            return None
        return found if isinstance(found, PlacementCapability) else None
    if provider.descriptor.kind == "worker_grant":
        return PlacementCapability("local", "cpu")
    return None


# Runtime capabilities a provider's executor image may declare for a stage candidate. The
# vocabulary is closed; placement requires a capability only of a stage that needs it.
# ``pinned_fetch_manifest``: the image's runtime downloads and verifies a stage's pinned
# ``public_artifact`` files (ADR 0097) from the manifest it is handed, before the stage runs.
PINNED_FETCH_MANIFEST = "pinned_fetch_manifest"
# ``checkpoint_interval`` (ADR 0278): the image's Salad runtime accepts a manifest that sets its
# checkpoint upload interval (``checkpoint_every_seconds``); an older one refuses such a manifest
# only after a machine was placed, so placement refuses it first.
CHECKPOINT_INTERVAL = "checkpoint_interval"
RUNTIME_CAPABILITIES = frozenset({PINNED_FETCH_MANIFEST, CHECKPOINT_INTERVAL})


def runtime_capabilities_of(provider: Any, stage: Any) -> frozenset[str] | None:
    """The runtime capabilities the provider reports for the image that would run this stage
    candidate, through its optional ``runtime_capabilities(stage)`` method, or None when they
    cannot be determined (no method, an error, or a report that is not a set of names).

    None is "unknown", never "everything": placement refuses a stage that requires a
    capability on a candidate whose capabilities are unknown."""
    report = getattr(provider, "runtime_capabilities", None)
    if not callable(report):
        return None
    try:
        found = report(stage)
    except Exception:  # noqa: BLE001 - an unreadable report is unknown, never a capability
        return None
    if not isinstance(found, (set, frozenset)) or not all(isinstance(c, str) for c in found):
        return None
    return frozenset(found)


@dataclass(frozen=True)
class GrantRequest:
    worker_principal_id: str
    ttl_seconds: int
    # Upper bound on grant expiry beyond release/ttl (e.g. approval expiry); None = none.
    expires_not_after: str | None = None


@dataclass(frozen=True)
class Observation:
    outcome: Outcome
    failure_class: str | None = None
    detail: str = ""
    evidence_kind: Literal["run_receipt", "salad_live_receipt", "vendor_live_receipt"] | None = None
    evidence_digest: str | None = None
    manifest_id: str | None = None
    exit_code: int | None = None


@dataclass(frozen=True)
class Settlement:
    cents: int
    basis: SettlementBasis
    final: bool
    estimate_cents: int | None = None


# ADR 0157: whether a provider create (or start) was claimed for an attempt's grant.
ClaimState = Literal["none", "claimed", "unknown"]
CLAIM_STATES: tuple[ClaimState, ...] = ("none", "claimed", "unknown")
CLAIM_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class CreateClaim:
    """A provider's read of whether it claimed a create or start for an attempt (ADR 0157).

    ``state`` is ``none`` only when the provider can prove from control's own records that no
    create or start was claimed for the attempt's grant and none still can be; ``claimed``
    when one was (or an effect for one is recorded); ``unknown`` for anything else. ``reason``
    and ``proof`` are closed lowercase codes of the provider's choosing (``proof`` names what
    a ``none`` rests on); ``evidence`` holds record ids only and is digested into the
    receipt. Only ``none`` lets the runner reconcile the attempt automatically."""

    state: ClaimState
    reason: str
    proof: str | None = None
    evidence: Mapping[str, Any] | None = None


class Waiting(Exception):  # noqa: N818 - a control-flow signal, like the runner's _Waiting
    """The provider cannot progress or settle yet; the runner retries next tick."""


class RunnerServices(Protocol):
    """The narrow runner facade a provider may use (implemented by CampaignRunner)."""

    # Per-runner scratch space keyed by provider id; it dies with the runner.
    provider_state: dict[str, Any]

    def now(self) -> Any: ...
    def connection(self) -> Any: ...  # context manager: runner_connection under the lease
    def step(
        self,
        ctx: Any,
        key: str,
        attempt: int,
        step: str,
        ordinal: int,
        build: Callable[[], tuple[dict[str, str], dict[str, Any]]],
    ) -> Any: ...
    def rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]: ...
    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None: ...
    def set_stage(self, ctx: Any, key: str, **fields: Any) -> None: ...
    # ADR 0140: the stage-output inputs bound at stage start (resolved digests only).
    def bound_inputs(self, ctx: Any, key: str) -> tuple[Any, ...]: ...
    def set_attempt(self, attempt_id: str, **fields: Any) -> None: ...
    def emit_once(self, ctx: Any, event_type: str, match: dict, payload: dict) -> bool: ...
    def awaiting_human(self, ctx: Any, key: str, record: str, reason: str) -> None: ...


@runtime_checkable
class ComputeProvider(Protocol):
    descriptor: ProviderDescriptor
    config_model: type[BaseModel] | None  # validates StageV2.provider_config

    # submit/approve
    def validate_stage(self, stage: Any) -> None: ...  # pure; raise ValueError
    def check_stage(
        self, connection: sqlite3.Connection, project_id: str, stage: Any
    ) -> None: ...  # DB-aware; raise Conflict
    def execution_spec(self, stage: Any, input_digest: str) -> dict[str, Any]: ...

    # submit. ``prepare`` must be idempotent: once the provider's preparation of the stage
    # stands it returns "ready" without effects. The runner may call it before every
    # reservation of a placed stage (ADR 0060), not only once.
    def prepare(self, rt: RunnerServices, ctx: Any, key: str) -> PrepareResult: ...
    def grant_request(self, rt: RunnerServices, ctx: Any, stage: Any) -> GrantRequest: ...
    def after_admit(self, rt: RunnerServices, ctx: Any, attempt: Mapping[str, Any]) -> None: ...

    # poll: drive provider steps for an admitted attempt, then report
    def advance(
        self, rt: RunnerServices, ctx: Any, stage_row: Mapping, attempt: Mapping
    ) -> bool: ...
    def observe(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> Observation: ...

    # cancel (reduce-only); True once the attempt's authority is reconciled
    def cancel(self, rt: RunnerServices, ctx: Any, key: str, attempt: Mapping) -> bool: ...

    # cost/settle
    def settle(self, rt: RunnerServices, attempt: Mapping[str, Any]) -> Settlement: ...
    def exposure_open(self, connection: sqlite3.Connection, campaign_id: str) -> bool: ...
    def after_tick(self, rt: RunnerServices, ctx: Any) -> None: ...

    # receipts
    def receipt_fields(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> dict[str, Any]: ...


@runtime_checkable
class ProviderHooks(Protocol):
    """Optional runner hooks. A provider implements any it needs; the runner skips the rest.

    ``sweep(rt)``: tick-level upkeep. ``on_settled(connection, attempt_id, cents, stamp)``:
    bookkeeping that commits in the settlement transaction. ``experiment_ready(rt, ctx,
    stage, spec_stage)``: scaffolding before a hold (False after it ran a step).
    ``prestart_failure(connection, attempt)``: a closed reason from
    ``campaign_class_fallback.REASONS`` only when the provider's own records prove the failed
    attempt never started (no start effect), else None; without it a stage never moves to its
    next candidate after a pre-start failure (ADR 0060 addendum).
    ``image_pull_size_bytes(spec_stage)``: total compressed layer bytes of the stage image, or
    None; read outside the grant transaction under a time bound, for the receipt only.
    ``image_pull_limits(stage)``: the stage's ceiling on the image's compressed pull size and
    whether it is strict (else the descriptor's fields). ``image_pull_bytes(stage)``: the
    recorded compressed pull size of the stage image, or None (see ``campaign_image_pull``).
    ``create_claim_state(connection, attempt)``: a pure read returning a ``CreateClaim``;
    ``mark_unclaimed(connection, attempt_id, stamp)``: the provider's bookkeeping in the
    transaction that reconciles such an attempt. A provider without both is never
    reconciled automatically as unclaimed (ADR 0157)."""

    def sweep(self, rt: RunnerServices) -> None: ...
    def on_settled(
        self, connection: sqlite3.Connection, attempt_id: str, cents: int, stamp: str
    ) -> None: ...
    def experiment_ready(
        self, rt: RunnerServices, ctx: Any, stage: Any, spec_stage: Any
    ) -> bool: ...
    def image_pull_size_bytes(self, spec_stage: Any) -> int | None: ...
    def image_pull_limits(self, stage: Any) -> tuple[int | None, bool]: ...
    def image_pull_bytes(self, stage: Any) -> int | None: ...
    def create_claim_state(
        self, connection: sqlite3.Connection, attempt: Mapping[str, Any]
    ) -> CreateClaim: ...
    def mark_unclaimed(
        self, connection: sqlite3.Connection, attempt_id: str, stamp: str
    ) -> None: ...


class DefaultHooks:
    """Mixin with no-op optional hooks, for plugins that want none of them.

    It deliberately has no ``create_claim_state``: a provider that cannot read its own
    claims is never reconciled automatically as unclaimed (ADR 0157)."""

    def sweep(self, rt: RunnerServices) -> None:
        return None

    def on_settled(
        self, connection: sqlite3.Connection, attempt_id: str, cents: int, stamp: str
    ) -> None:
        return None

    def experiment_ready(self, rt: RunnerServices, ctx: Any, stage: Any, spec_stage: Any) -> bool:
        return True


_PROVIDERS: dict[str, ComputeProvider] = {}
# Modules whose import registers the built-in providers.
BUILTIN_MODULES = (
    "tessera_control.campaign_provider_worker",
    "tessera_control.campaign_provider_salad",
)


def validate_descriptor(d: Any) -> None:
    """Refuse a malformed provider descriptor at registration (ValueError)."""
    if not isinstance(d, ProviderDescriptor):
        raise ValueError("provider descriptor required")
    if type(d) is not ProviderDescriptor:
        raise ValueError(
            f"provider descriptor must be exactly ProviderDescriptor, not {type(d).__name__}"
        )
    pid = d.provider_id
    if not isinstance(pid, str) or not PROVIDER_ID_RE.match(pid):
        raise ValueError(f"Provider id {pid!r} must match {PROVIDER_ID_RE.pattern}")
    bad = f"Provider {pid}: invalid descriptor"
    if not isinstance(d.kind, str) or not KIND_RE.match(d.kind):
        raise ValueError(f"{bad} (kind)")
    if (
        not isinstance(d.runtimes, frozenset)
        or not d.runtimes
        or not all(isinstance(r, str) and r for r in d.runtimes)
    ):
        raise ValueError(f"{bad} (runtimes)")
    if not isinstance(d.delegable_steps, frozenset) or not all(
        isinstance(step, str) for step in d.delegable_steps
    ):
        raise ValueError(f"{bad} (delegable_steps)")
    # A worker grant has no route target; every other kind names its execution target.
    if (d.kind == "worker_grant") != (d.target is None) or (
        d.target is not None and not (isinstance(d.target, str) and d.target)
    ):
        raise ValueError(f"{bad} (kind {d.kind!r} and target {d.target!r} do not match)")
    if not isinstance(d.billable, bool) or not isinstance(d.third_party, bool):
        raise ValueError(f"{bad} (billable and third_party must be booleans)")
    if d.billable and not d.third_party:
        raise ValueError(f"{bad} (a billable provider must declare third_party)")
    if d.kind == "salad_route" and d.third_party is not True:
        raise ValueError(f"{bad} (a salad_route provider must declare third_party=True)")
    try:
        check_custody_tier(d.custody_tier, third_party=d.third_party, billable=d.billable)
    except ValueError as error:
        raise ValueError(f"{bad} ({error})") from None
    limits = d.output_limits
    if not isinstance(limits, OutputLimits):
        raise ValueError(f"{bad} (output limits)")
    for name in ("max_files", "max_total_bytes", "max_file_bytes"):
        value = getattr(limits, name)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 < value <= (MAX_OUTPUT_BYTES_LIMIT)
        ):
            raise ValueError(f"{bad} (output limit {name} must be a positive integer)")
    if limits.max_file_bytes > limits.max_total_bytes:
        raise ValueError(f"{bad} (max_file_bytes exceeds max_total_bytes)")
    if not isinstance(d.worker_principal_id, str):
        raise ValueError(f"{bad} (worker principal)")
    slots = d.worker_slots
    if type(slots) is not int or not 1 <= slots <= MAX_WORKER_SLOTS:
        raise ValueError(f"{bad} (worker_slots must be an integer in 1..{MAX_WORKER_SLOTS})")
    scratch = d.max_scratch_bytes
    if type(scratch) is not int or not 0 < scratch <= MAX_SCRATCH_BYTES:
        raise ValueError(f"{bad} (max_scratch_bytes must be an integer in 1..{MAX_SCRATCH_BYTES})")
    from .campaign_image_pull import validate_limits

    validate_limits(d.max_image_pull_bytes, d.strict_image_pull, bad)


# Every method a provider must implement; tests keep this in step with ComputeProvider.
REQUIRED_PROVIDER_METHODS = (
    "validate_stage",
    "check_stage",
    "execution_spec",
    "prepare",
    "grant_request",
    "after_admit",
    "advance",
    "observe",
    "cancel",
    "settle",
    "exposure_open",
    "after_tick",
    "receipt_fields",
)
# Hooks the runner reads with getattr; each must be callable when present.
OPTIONAL_PROVIDER_HOOKS = (
    "sweep",
    "on_settled",
    "experiment_ready",
    "placement_capability",
    "image_pull_size_bytes",
    "image_pull_limits",
    "image_pull_bytes",
    "create_claim_state",
    "mark_unclaimed",
)


def validate_provider_object(provider: Any) -> None:
    """Refuse a provider object that does not implement ComputeProvider (ValueError listing
    every problem found)."""
    problems: list[str] = []
    for name in REQUIRED_PROVIDER_METHODS:
        if not hasattr(provider, name):
            problems.append(f"missing method {name}")
        elif not callable(getattr(provider, name)):
            problems.append(f"{name} is not callable")
    if not hasattr(provider, "config_model"):
        problems.append("missing config_model")
    else:
        model = provider.config_model
        if model is not None and not (isinstance(model, type) and issubclass(model, BaseModel)):
            problems.append("config_model must be None or a pydantic BaseModel subclass")
    for name in OPTIONAL_PROVIDER_HOOKS:
        if hasattr(provider, name) and not callable(getattr(provider, name)):
            problems.append(f"optional hook {name} is not callable")
    if problems:
        raise ValueError("Provider object is not a ComputeProvider: " + "; ".join(problems))


def validate_provider(provider: Any) -> Any:
    """Run every registration check except the duplicate-id one; return the descriptor."""
    d = getattr(provider, "descriptor", None)
    validate_descriptor(d)
    validate_provider_object(provider)
    from .campaign_delegation import STEP_TABLE

    unknown = d.delegable_steps - frozenset(STEP_TABLE)
    if unknown:
        raise ValueError(f"Provider {d.provider_id} declares unknown steps: {sorted(unknown)}")
    return d


def register_provider(provider: ComputeProvider) -> ComputeProvider:
    d = validate_provider(provider)
    if d.provider_id in _PROVIDERS:
        raise ValueError(f"Provider already registered: {d.provider_id}")
    _PROVIDERS[d.provider_id] = provider
    return provider


def replace_provider(provider: ComputeProvider) -> ComputeProvider:
    """Swap in a provider for its id; the replacement is fully validated first, so a refusal
    leaves any existing provider registered and unchanged."""
    d = validate_provider(provider)
    _PROVIDERS[d.provider_id] = provider
    return provider


def unregister_provider(provider_id: str) -> None:
    """Tests only."""
    _PROVIDERS.pop(provider_id, None)


def get_provider(provider_id: str) -> ComputeProvider:
    try:
        return _PROVIDERS[provider_id]
    except (KeyError, TypeError):
        raise KeyError(f"Unknown compute provider: {provider_id!r}") from None


def provider_ids() -> tuple[str, ...]:
    return tuple(_PROVIDERS)


def load_builtin_providers(configure: Callable[[str], None] | None = None) -> None:
    """Import built-in provider modules; each registers from the operator file it is given."""
    for name in BUILTIN_MODULES:
        module = importlib.import_module(name)
        if configure is not None:
            configure(module.__name__)


@dataclass(frozen=True)
class ConfigSection:
    """Where a provider's entries live in the operator file and how they are checked (ADR 0081).

    A provider module (built in or a plugin) returns these from an optional module-level
    ``config_sections()``, so adding a vendor never edits the registration code or the runner.
    ``path`` locates a list of entries keyed by ``key_field``, or one object when ``key_field``
    is None. ``validate`` re-checks the whole document after a change and raises ValueError;
    ``describe`` returns the non-secret fields worth listing; ``worker`` names the principal the
    entry grants to (for the provider trust readout)."""

    name: str
    provider: str
    path: tuple[str, ...]
    key_field: str | None
    model: type[BaseModel]
    validate: Callable[[dict[str, Any]], None]
    describe: Callable[[dict[str, Any]], dict[str, Any]]
    worker: Callable[[dict[str, Any]], str | None] = lambda entry: None  # noqa: E731
    container: Callable[[], dict[str, Any]] | None = None
    # "organization": entries name their ``org_id`` and an organization's human may manage its
    # own; "deployment" (the default): shared by every organization, so only the deployment's
    # root owner may change them through the API.
    scope: Literal["organization", "deployment"] = "deployment"
    # The provider id an entry registers under, when it is not the section's (self-hosted: its id).
    provider_of: Callable[[dict[str, Any]], str] | None = None


ENTRY_POINT_GROUP = "tessera.campaign_providers"
PLUGIN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
_PLUGIN_MODULES: dict[str, str] = {}


def _plugin_module(name: str) -> Any:
    """Resolve an operator-named plugin: an installed entry point first, else a dotted module.

    Nothing is loaded unless the operator file names it, so installing a package never
    enables a vendor by itself."""
    if not PLUGIN_NAME_RE.match(name):
        raise ValueError(f"Invalid provider plugin name {name!r}")
    for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
        if entry.name == name:
            return entry.load()
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as error:
        if error.name == name.split(".")[0] or error.name == name:
            raise ValueError(f"Provider plugin {name!r} is not installed") from None
        raise


def load_plugin(name: str, section: Any) -> None:
    """Load one plugin and let it register from its own config section.

    The plugin exposes ``register_from_config(section)`` (module attribute or the loaded
    entry-point object) and registers providers through ``register_provider``. It may not
    replace a provider another module registered."""
    target = _plugin_module(name)
    register = getattr(target, "register_from_config", None)
    if register is None and callable(target):
        register = target
    if register is None:
        raise ValueError(f"Provider plugin {name!r} has no register_from_config")
    before = set(_PROVIDERS)
    try:
        register(section)
    except BaseException:
        # A failed plugin leaves nothing half-registered behind.
        for provider_id in set(_PROVIDERS) - before:
            _PROVIDERS.pop(provider_id, None)
        raise
    added = set(_PROVIDERS) - before
    for provider_id in added:
        _PLUGIN_MODULES[provider_id] = name
    if not added and not any(v == name for v in _PLUGIN_MODULES.values()):
        raise ValueError(f"Provider plugin {name!r} registered no provider")


def plugin_of(provider_id: str) -> str | None:
    """The plugin name that registered the provider, or None for a built-in."""
    return _PLUGIN_MODULES.get(provider_id)


PROVIDERS_FILE_SCHEMA = "tessera.campaign-providers.v1"
MAX_PROVIDERS_FILE_BYTES = 262144


def load_providers_file(path: Any) -> dict[str, Any]:
    """Read an owner-only (0600, single-link, no symlink) ``--campaign-providers`` file."""
    from .salad_live_check import _private_bytes
    from .salad_workload_jwt import strict_json

    try:
        document = strict_json(_private_bytes(path, MAX_PROVIDERS_FILE_BYTES))
    except (OSError, ValueError):
        document = None
    if not isinstance(document, dict) or document.get("schema") != PROVIDERS_FILE_SCHEMA:
        raise ValueError(
            "Campaign providers must be an owner-only (0600) absolute JSON file holding "
            f"a {PROVIDERS_FILE_SCHEMA} document."
        )
    return document


def configure_providers(config: dict[str, Any] | None) -> None:
    """Load the built-in provider modules and register each from the operator document.

    Then install the operator's ``placement_preferences`` (ADR 0070); absent clears them."""
    from . import campaign_placement_preference

    section = (config or {}).get("placement_preferences")
    campaign_placement_preference.parse(section)  # refuse a malformed section before effects
    load_builtin_providers(lambda name: importlib.import_module(name).register_from_config(config))
    for name, section_ in sorted(((config or {}).get("plugins") or {}).items()):
        load_plugin(name, section_)
    campaign_placement_preference.configure(section, provider_ids())
    _CONFIGURED.append(True)


_CONFIGURED: list[bool] = []


def providers_configured() -> bool:
    """True once ``configure_providers`` has completed in this process (in-memory read)."""
    return bool(_CONFIGURED)
