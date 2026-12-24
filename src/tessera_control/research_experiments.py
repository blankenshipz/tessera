"""Plan and gate experiments as Research objects (ADR 0194).

An experiment is a domain-neutral base object: the question, universe and dates, the comparison,
the statistic and test, look dates, rules for mid-test events and void days, the evidence
class, and what a pass would not show. A research module extends an experiment with vocabulary
only: its own metric categories, and data under its own namespace in ``extensions``
validated by the module's ``experiment_extension_model()``. A module cannot change the experiment's
lifecycle or governance.

Lifecycle. Every version is an append-only row. A version is proposed (a draft), then
locked or rejected by the instance owner. Locking records the version's content digest. After a
lock, a change is a new version (an amendment) with a mandatory reason; nothing is edited in
place. The latest locked version is current; an older locked version is superseded.

A module (for example Trading) may cite a locked experiment by id and content digest
(``experiment_ref``). A v2 campaign spec may also bind locked experiments (``experiments``,
omitted when absent, so existing spec digests are unchanged); admission refuses a binding
whose experiment is missing, not locked, or superseded (unless the binding's policy allows
superseded).

TODO(ADR 0194): echo the bound experiment digests on the campaign receipt once the receipt
lanes in flight on ``campaign_receipts.py`` land. Until then the binding is read from the
approved spec (whose digest the receipt already carries) and from this module's tables.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, field_validator, model_serializer, model_validator

from .evaluation_models import MetricCategory, stored_metric_categories
from .objective_scores import select_score_kind
from .research_models import StrictResearchRequest
from .store import Conflict, canonical_digest

EXPERIMENT_KINDS = ("plan", "gate")
ExperimentKind = Literal["plan", "gate"]
ExperimentId = Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Day = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)]
Namespace = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
MAX_DATES = 400
MAX_LOOKS = 50
MAX_CATEGORIES = 32
MAX_EXTENSIONS = 8
MAX_CONTENT_BYTES = 256_000

# Admission refusal codes (409 at the API; kept as the reason on delegated and standing paths).
EXPERIMENT_MISSING = "experiment_missing"
EXPERIMENT_NOT_LOCKED = "experiment_not_locked"
EXPERIMENT_SUPERSEDED = "experiment_superseded"
EXPERIMENT_KIND_MISMATCH = "experiment_kind_mismatch"
EXPERIMENT_BINDING_CODES = frozenset(
    {EXPERIMENT_MISSING, EXPERIMENT_NOT_LOCKED, EXPERIMENT_SUPERSEDED, EXPERIMENT_KIND_MISMATCH}
)


StageKey = Annotated[str, StringConstraints(min_length=1, max_length=128)]
MAX_EXPERIMENT_BINDINGS = 8


class ExperimentBinding(StrictResearchRequest):
    """A campaign spec's binding to a locked experiment version (ADR 0194).

    ``role`` must equal the experiment's kind. A gate binding may name the stages (each with
    ``gate_evidence``) the gate experiment governs. ``on_superseded`` is the admission policy when a
    newer version of the experiment has been locked since: ``refuse`` (default) or ``allow``.
    """

    experiment_id: ExperimentId
    content_digest: Digest
    role: ExperimentKind
    stage_keys: Annotated[list[StageKey], Field(max_length=32)] | None = None
    on_superseded: Literal["refuse", "allow"] = "refuse"

    @model_validator(mode="after")
    def _shape(self) -> ExperimentBinding:
        if self.stage_keys is not None:
            if self.role != "gate":
                raise ValueError("stage_keys apply to a gate experiment binding only")
            if not self.stage_keys or len(set(self.stage_keys)) != len(self.stage_keys):
                raise ValueError("stage_keys must be non-empty and unique")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        value = handler(self)
        if self.stage_keys is None:
            value.pop("stage_keys", None)
        return value


class ExperimentBindingRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """A spec binds an experiment that is missing, unlocked, superseded, or of the wrong kind."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def _real_day(value: str) -> str:
    date.fromisoformat(value)
    return value


class ExperimentDates(StrictResearchRequest):
    start: Day
    end: Day
    # The days the test is measured on and the planned looks (interim analyses).
    test_dates: Annotated[list[Day], Field(max_length=MAX_DATES)] = []  # noqa: RUF012
    look_dates: Annotated[list[Day], Field(max_length=MAX_LOOKS)] = []  # noqa: RUF012

    @model_validator(mode="after")
    def _ordered(self) -> ExperimentDates:
        for value in (self.start, self.end, *self.test_dates, *self.look_dates):
            try:
                _real_day(value)
            except ValueError:
                raise ValueError(f"{value!r} is not a real day") from None
        if self.start > self.end:
            raise ValueError("dates.start must not be after dates.end")
        for name in ("test_dates", "look_dates"):
            values = getattr(self, name)
            if values != sorted(set(values)):
                raise ValueError(f"dates.{name} must be unique and ascending")
            if values and (values[0] < self.start or values[-1] > self.end):
                raise ValueError(f"dates.{name} must lie within start and end")
        return self


MetricKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.]{0,63}$")]
CriterionStageKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
MAX_CRITERIA = 16
_COMPARE = {
    "ge": lambda value, bar: value >= bar,
    "gt": lambda value, bar: value > bar,
    "le": lambda value, bar: value <= bar,
    "lt": lambda value, bar: value < bar,
}


class Criterion(StrictResearchRequest):
    """A machine-readable bar on one measured metric (review 2, H-5).

    A gate experiment's ``criteria`` must all hold for a pass. A plan's ``kill_conditions`` stop
    the line of research when any holds (for example ``trading.net_sharpe le 0``). ``stage_key``
    names the campaign stage that measures the metric, when a campaign binds the experiment.
    """

    metric: MetricKey
    comparison: Literal["ge", "gt", "le", "lt"]
    threshold: Annotated[float, Field(allow_inf_nan=False)]
    stage_key: CriterionStageKey | None = None
    minimum_samples: Annotated[int, Field(ge=1, le=2**63 - 1)] | None = None


class Experiment(StrictResearchRequest):
    """The domain-neutral experiment. Modules add vocabulary (categories, extensions) only."""

    kind: ExperimentKind
    title: Title
    question: Text
    universe: Text
    dates: ExperimentDates
    # How the comparison is made (for example: against the baseline on the same days only).
    comparison: Text
    # The statistic computed per period (for example a daily statistic) and how it is tested.
    statistic: Text
    test: Text
    mid_test_event_rules: Text
    void_day_rules: Text
    evidence_class: Text
    what_a_pass_would_not_show: Text
    metric_categories: Annotated[list[MetricCategory], Field(max_length=MAX_CATEGORIES)] = []  # noqa: RUF012
    kill_rule: Text | None = None
    # Machine-readable bars (H-5); omitted when absent so earlier content digests are unchanged.
    criteria: Annotated[list[Criterion], Field(min_length=1, max_length=MAX_CRITERIA)] | None = None
    kill_conditions: (
        Annotated[list[Criterion], Field(min_length=1, max_length=MAX_CRITERIA)] | None
    ) = None
    extensions: Annotated[dict[Namespace, dict[str, Any]], Field(max_length=MAX_EXTENSIONS)] = {}  # noqa: RUF012

    @model_validator(mode="after")
    def _bars_fit_kind(self) -> Experiment:
        if self.criteria is not None and self.kind != "gate":
            raise ValueError("criteria belong to a gate experiment")
        if self.kill_conditions is not None and self.kind != "plan":
            raise ValueError("kill_conditions belong to a plan experiment")
        return self

    @field_validator("metric_categories")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("metric_categories must be unique")
        return value


def _extension_model_for_namespace(namespace: str) -> tuple[str, Any] | None:
    """(module id, extension hook owner) for a namespace: a registered module first, else an
    installed, loadable module that is not registered. The installed fallback is read for
    validation only; it is never registered, enabled or configured here."""
    from .research_modules import _MODULES, discover_installed, module_namespace

    for recorded in _MODULES.values():
        if module_namespace(recorded.manifest.module_id) == namespace:
            return recorded.manifest.module_id, recorded.target
    for item in discover_installed():
        if module_namespace(item["manifest"].module_id) == namespace:
            return item["manifest"].module_id, item["target"]
    return None


def validate_experiment_content(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Validate new experiment content; returns (canonical content, content digest).

    Namespaced metric categories must be registered now; each extension must belong to a
    registered module, or else to an installed, loadable module (not yet enabled), that
    declares ``experiment_extension_model()``, and must validate against it. Validating
    against an installed module neither registers nor enables it, so a plan can be locked
    before the module that will use it is enabled; broken or absent packages still refuse.

    An extension asking for both kinds of score raises ``ObjectiveScoreRefused``
    (``score_kind_ambiguous``). The data as sent is checked first, so a model that knows only one
    of the two sections cannot hide the reason; then the data as it would be stored.
    """
    if len(json.dumps(payload, separators=(",", ":"))) > MAX_CONTENT_BYTES:
        raise ValueError("experiment content is too large")
    content = Experiment.model_validate(payload)
    value = content.model_dump(mode="json")
    for optional in ("kill_rule", "criteria", "kill_conditions"):
        if getattr(content, optional) is None:
            value.pop(optional)
    for name in ("criteria", "kill_conditions"):
        for item in value.get(name, ()):
            for field in ("stage_key", "minimum_samples"):
                if item.get(field) is None:
                    item.pop(field, None)
    for data in content.extensions.values():
        select_score_kind(data)
    extensions: dict[str, Any] = {}
    for namespace, data in content.extensions.items():
        owner = _extension_model_for_namespace(namespace)
        if owner is None:
            raise ValueError(
                "no registered or installed module owns the experiment extension "
                f"namespace {namespace!r}"
            )
        module_id, target = owner
        hook = getattr(target, "experiment_extension_model", None)
        if not callable(hook):
            raise ValueError(f"module {module_id} declares no experiment extension")
        model = hook()
        extensions[namespace] = model.model_validate(data).model_dump(mode="json")
        select_score_kind(extensions[namespace])
    value["extensions"] = extensions
    return value, canonical_digest(value)


def _observed(observed: dict[str, Any], criterion: dict[str, Any]) -> dict[str, Any]:
    """One criterion against observed metrics: ``{"value", "samples"}`` or a bare number."""
    staged = (
        f"{criterion['stage_key']}:{criterion['metric']}" if criterion.get("stage_key") else None
    )
    raw = observed.get(staged) if staged in observed else observed.get(criterion["metric"])
    value, samples = (
        (raw.get("value"), raw.get("samples")) if isinstance(raw, dict) else (raw, None)
    )
    result = {**criterion, "observed": value, "samples": samples}
    if not isinstance(value, int | float) or isinstance(value, bool) or value != value:
        return {**result, "status": "unmeasured"}
    minimum = criterion.get("minimum_samples")
    if minimum is not None and (not isinstance(samples, int) or samples < minimum):
        return {**result, "status": "too_few_samples"}
    holds = _COMPARE[criterion["comparison"]](float(value), float(criterion["threshold"]))
    return {**result, "status": "holds" if holds else "fails"}


def judge_experiment(content: dict[str, Any], observed: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a version's machine-readable bars against observed metrics (H-5).

    A gate passes only when every criterion holds; any unmeasured or under-sampled criterion
    makes the outcome ``incomplete`` (never a pass). A plan is ``killed`` when any kill condition
    holds on a measured value, ``continue`` when every one is measured and fails, else
    ``incomplete``. Content without machine-readable bars is ``not_machine_readable``: its bar is
    recorded as text only and is not enforced.
    """
    if content["kind"] == "gate":
        criteria = content.get("criteria") or []
        if not criteria:
            return {"outcome": "not_machine_readable", "results": []}
        results = [_observed(observed, item) for item in criteria]
        if any(item["status"] == "fails" for item in results):
            outcome = "fail"
        elif all(item["status"] == "holds" for item in results):
            outcome = "pass"
        else:
            outcome = "incomplete"
        return {"outcome": outcome, "results": results}
    conditions = content.get("kill_conditions") or []
    if not conditions:
        return {"outcome": "not_machine_readable", "results": []}
    results = [_observed(observed, item) for item in conditions]
    if any(item["status"] == "holds" for item in results):
        outcome = "killed"
    elif all(item["status"] == "fails" for item in results):
        outcome = "continue"
    else:
        outcome = "incomplete"
    return {"outcome": outcome, "results": results}


def stored_content(content_json: str) -> dict[str, Any]:
    """Read stored content structurally (a disabled module never makes an experiment unreadable)."""
    value = json.loads(content_json)
    with stored_metric_categories():
        Experiment.model_validate({**value, "extensions": {}})
    return value


# -- tables (created in the research-module migration, schema 99) -----------------------------

EXPERIMENT_DEFINITIONS_TABLE_SQL = """CREATE TABLE experiment_definitions (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rexp_*'),
            kind TEXT NOT NULL CHECK (kind IN ('plan', 'gate')),
            title TEXT NOT NULL,
            org_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL
        )"""

EXPERIMENT_DEFINITION_VERSIONS_TABLE_SQL = """CREATE TABLE experiment_definition_versions (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rexver_*'),
            experiment_id TEXT NOT NULL REFERENCES experiment_definitions(id),
            version INTEGER NOT NULL CHECK (version >= 1),
            status TEXT NOT NULL CHECK (status IN ('proposed', 'locked', 'rejected')),
            content_json TEXT NOT NULL,
            content_digest TEXT NOT NULL,
            proposal_digest TEXT NOT NULL,
            amends_version INTEGER CHECK (amends_version IS NULL OR amends_version >= 1),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 2000),
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_credential_id TEXT,
            created_org_id TEXT NOT NULL,
            decided_at TEXT,
            decided_by TEXT,
            rationale TEXT,
            approval_class TEXT,
            delegation_id TEXT,
            UNIQUE (experiment_id, version),
            CHECK ((status = 'proposed') = (decided_at IS NULL)),
            CHECK (amends_version IS NULL OR reason IS NOT NULL)
        )"""

EXPERIMENT_DEFINITION_DELEGATED_DECISIONS_TABLE_SQL = """CREATE TABLE
        experiment_definition_delegated_decisions (
            id TEXT PRIMARY KEY CHECK (id GLOB 'rexdec_*'),
            delegation_id TEXT NOT NULL REFERENCES approval_delegations(id),
            org_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            experiment_id TEXT NOT NULL REFERENCES experiment_definitions(id),
            version_id TEXT NOT NULL REFERENCES experiment_definition_versions(id),
            outcome TEXT NOT NULL CHECK (outcome IN ('approved', 'rejected', 'escalated')),
            reason TEXT CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 300),
            evaluation_json TEXT NOT NULL,
            proposal_digest TEXT NOT NULL,
            actor_principal_id TEXT NOT NULL,
            actor_kind TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""

_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS experiment_definitions_kept
        BEFORE UPDATE ON experiment_definitions
        BEGIN SELECT RAISE(ABORT, 'experiments are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS experiment_definitions_no_delete
        BEFORE DELETE ON experiment_definitions
        BEGIN SELECT RAISE(ABORT, 'experiments are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS experiment_definition_versions_decided_kept
        BEFORE UPDATE ON experiment_definition_versions
        WHEN OLD.status <> 'proposed'
           OR NEW.id IS NOT OLD.id OR NEW.experiment_id IS NOT OLD.experiment_id
           OR NEW.version IS NOT OLD.version OR NEW.content_json IS NOT OLD.content_json
           OR NEW.content_digest IS NOT OLD.content_digest
           OR NEW.proposal_digest IS NOT OLD.proposal_digest
           OR NEW.amends_version IS NOT OLD.amends_version OR NEW.reason IS NOT OLD.reason
           OR NEW.created_by IS NOT OLD.created_by
           OR NEW.created_credential_id IS NOT OLD.created_credential_id
        BEGIN SELECT RAISE(ABORT, 'experiment versions are kept once decided'); END""",
    """CREATE TRIGGER IF NOT EXISTS experiment_definition_versions_no_delete
        BEFORE DELETE ON experiment_definition_versions
        BEGIN SELECT RAISE(ABORT, 'experiment versions are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS experiment_definition_delegated_decisions_no_update
        BEFORE UPDATE ON experiment_definition_delegated_decisions
        BEGIN SELECT RAISE(ABORT, 'experiment delegated decisions are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS experiment_definition_delegated_decisions_no_delete
        BEFORE DELETE ON experiment_definition_delegated_decisions
        BEGIN SELECT RAISE(ABORT, 'experiment delegated decisions are append-only'); END""",
)


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def create_experiment_definition_schema(connection: sqlite3.Connection) -> None:
    """Idempotent. Additive tables for experiments, their versions, and the delegated ledger."""
    if not _has_table(connection, "experiment_definitions"):
        connection.execute(EXPERIMENT_DEFINITIONS_TABLE_SQL)
    if not _has_table(connection, "experiment_definition_versions"):
        connection.execute(EXPERIMENT_DEFINITION_VERSIONS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS experiment_definition_versions_by_digest "
            "ON experiment_definition_versions(content_digest)"
        )
    if not _has_table(connection, "experiment_definition_delegated_decisions"):
        connection.execute(EXPERIMENT_DEFINITION_DELEGATED_DECISIONS_TABLE_SQL)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS experiment_definition_delegated_decisions_by_delegation "
            "ON experiment_definition_delegated_decisions(delegation_id, created_at)"
        )
    for trigger in _TRIGGERS:
        connection.execute(trigger)


# -- reads --------------------------------------------------------------------------------


def experiment_versions(connection: sqlite3.Connection, experiment_id: str) -> list[dict[str, Any]]:
    if not _has_table(connection, "experiment_definition_versions"):
        return []
    rows = connection.execute(
        "SELECT * FROM experiment_definition_versions WHERE experiment_id=? ORDER BY version",
        (experiment_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def current_locked(versions: list[dict[str, Any]]) -> dict[str, Any] | None:
    locked = [row for row in versions if row["status"] == "locked"]
    return locked[-1] if locked else None


def experiment_state(versions: list[dict[str, Any]]) -> str:
    """``draft`` (nothing locked yet) or ``locked`` (a current locked version exists)."""
    return "locked" if current_locked(versions) is not None else "draft"


def check_experiment_binding(
    connection: sqlite3.Connection,
    experiment_id: str,
    content_digest: str,
    *,
    kind: str | None = None,
    allow_superseded: bool = False,
) -> dict[str, Any]:
    """The locked version a binding names; raises ``ExperimentBindingRefused`` otherwise."""
    experiment = None
    if _has_table(connection, "experiment_definitions"):
        experiment = connection.execute(
            "SELECT * FROM experiment_definitions WHERE id=?", (experiment_id,)
        ).fetchone()
    if experiment is None:
        raise ExperimentBindingRefused(
            EXPERIMENT_MISSING, f"experiment {experiment_id} does not exist"
        )
    if kind is not None and experiment["kind"] != kind:
        raise ExperimentBindingRefused(
            EXPERIMENT_KIND_MISMATCH,
            f"experiment {experiment_id} is a {experiment['kind']} experiment",
        )
    versions = experiment_versions(connection, experiment_id)
    named = [row for row in versions if row["content_digest"] == content_digest]
    if not named:
        raise ExperimentBindingRefused(
            EXPERIMENT_MISSING, f"experiment {experiment_id} has no version with that digest"
        )
    locked = [row for row in named if row["status"] == "locked"]
    if not locked:
        raise ExperimentBindingRefused(
            EXPERIMENT_NOT_LOCKED, f"experiment {experiment_id} with that digest is not locked"
        )
    current = current_locked(versions)
    version = locked[-1]
    if current is not None and current["version"] != version["version"] and not allow_superseded:
        raise ExperimentBindingRefused(
            EXPERIMENT_SUPERSEDED,
            f"experiment {experiment_id} version {version['version']} is superseded by "
            f"version {current['version']}",
        )
    return version


def check_spec_experiments(connection: sqlite3.Connection, spec: Any) -> None:
    """No-op without ``experiments``; otherwise every binding must hold (admission)."""
    bindings = getattr(spec, "experiments", None)
    if not bindings:
        return
    for binding in bindings:
        check_experiment_binding(
            connection,
            binding.experiment_id,
            binding.content_digest,
            kind=binding.role,
            allow_superseded=binding.on_superseded == "allow",
        )


def experiment_decision_rows(
    connection: sqlite3.Connection,
    *,
    delegation_id: str | None = None,
    project_id: str | None = None,
    org_id: str | None = None,
    escalated_only: bool = False,
    undecided_only: bool = False,
    actor_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Delegated experiment decisions in the shape of the owner's escalation and delegation
    views (review 2, H-7), like ``module_decision_rows``;
    ``undecided_only`` leaves out a version that was since locked or rejected, by any route."""
    if not _has_table(connection, "experiment_definition_delegated_decisions"):
        return []
    clauses, args = [], []
    for column, value in (
        ("delegation_id", delegation_id),
        ("project_id", project_id),
        ("org_id", org_id),
        ("actor_principal_id", actor_id),
    ):
        if value is not None:
            clauses.append(f"{column}=?")
            args.append(value)
    if escalated_only:
        clauses.append("outcome='escalated'")
    if undecided_only:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM experiment_definition_versions s "
            "WHERE s.id=experiment_definition_delegated_decisions.version_id "
            "AND s.status<>'proposed')"
        )
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = connection.execute(
        f"""SELECT * FROM experiment_definition_delegated_decisions{where}
        ORDER BY created_at DESC, rowid DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "delegation_id": row["delegation_id"],
            "subject_kind": "experiment",
            "subject_id": row["version_id"],
            "campaign_id": None,
            "kind": "experiment_lock",
            "experiment_id": row["experiment_id"],
            "version_id": row["version_id"],
            "outcome": row["outcome"],
            "reasons": (row["reason"] or "").split(",") if row["reason"] else [],
            "evaluation": json.loads(row["evaluation_json"]),
            "actor_principal_id": row["actor_principal_id"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


SUPERSEDED_ALLOW_NEEDS_OWNER = "superseded_allow_needs_owner"


def superseded_allowed_bindings(connection: sqlite3.Connection, spec: Any) -> list[str]:
    """Bindings that admission lets through only because ``on_superseded`` is ``allow``
    (review 2, M-1). A delegated approval of such a spec escalates to the owner: an older,
    looser plan must not move the goalposts without the owner."""
    found = []
    for binding in getattr(spec, "experiments", None) or ():
        if binding.on_superseded != "allow":
            continue
        current = current_locked(experiment_versions(connection, binding.experiment_id))
        if current is not None and current["content_digest"] != binding.content_digest:
            found.append(binding.experiment_id)
    return found


def locked_experiment_extension(
    connection: sqlite3.Connection, experiment_id: str, content_digest: str, namespace: str
) -> dict[str, Any]:
    """A module's extension data from the current locked version a ref names."""
    version = check_experiment_binding(connection, experiment_id, content_digest)
    extensions = json.loads(version["content_json"]).get("extensions", {})
    if namespace not in extensions:
        raise ValueError(f"experiment {experiment_id} has no {namespace!r} extension")
    return extensions[namespace]


def receipt_experiments_section(
    connection: sqlite3.Connection, spec_json: str | None
) -> dict[str, Any]:
    """Platform patch 2: echo the spec's experiment bindings on the receipt.

    ``{"experiments": [{experiment_id, content_digest, version, role}]}`` in spec order, with
    ``version`` the version number whose content the binding named (``None`` if that row is
    gone, which append-only storage should prevent). Returns ``{}`` when the spec binds no
    experiments, so existing receipts keep their exact bytes and digest.
    """
    try:
        payload = json.loads(spec_json or "")
    except (TypeError, ValueError):
        return {}
    bindings = payload.get("experiments") if isinstance(payload, dict) else None
    if not isinstance(bindings, list) or not bindings:
        return {}
    echoed = []
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        row = connection.execute(
            """SELECT version FROM experiment_definition_versions
            WHERE experiment_id=? AND content_digest=? ORDER BY version LIMIT 1""",
            (binding.get("experiment_id"), binding.get("content_digest")),
        ).fetchone()
        echoed.append(
            {
                "experiment_id": binding.get("experiment_id"),
                "content_digest": binding.get("content_digest"),
                "version": None if row is None else row[0],
                "role": binding.get("role"),
            }
        )
    return {"experiments": echoed} if echoed else {}


def experiment_resolver(database_path):
    """A ``resolve(experiment_id, content_digest, namespace)`` callable over the control database,
    for a module that reads its experiment from a locked experiment object (for example Trading)."""

    def resolve(experiment_id: str, content_digest: str, namespace: str) -> dict[str, Any]:
        from .store import _connect

        connection = _connect(database_path)
        try:
            return locked_experiment_extension(connection, experiment_id, content_digest, namespace)
        finally:
            connection.close()

    return resolve
