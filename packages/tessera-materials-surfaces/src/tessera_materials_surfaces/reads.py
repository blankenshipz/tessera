"""What each surface answers. ``read`` is the only way in, and it checks the module gate first.

Every record is validated again by the package that defines it, and every verdict shown here is
recomputed from the record, not copied. A record that fails has ``state`` ``invalid`` and a
``code``, and none of its content is shown. Nothing here writes.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import math
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from itertools import islice
from typing import Annotated, Any, Literal, get_args

from pydantic import Field, ValidationError
from pydantic_core.core_schema import ErrorType
from tessera_materials import (
    MODULE_ID,
    HazardScreenPolicy,
    HazardScreenRefused,
    HazardScreenResult,
    HazardSubject,
    SplitPolicy,
    SplitRefused,
    require_passing_hazard_screen,
    verify_split,
)
from tessera_materials.hazard import HAZARD_SCREEN_MISSING
from tessera_materials.types import Name
from tessera_materials_cascades import (
    LEVELS,
    CascadeRefused,
    CascadeSpec,
    PromotionDecision,
    StageOutput,
    check_output,
    evaluate_promotion,
    load_cascade_spec,
)
from tessera_materials_cascades.errors import HAZARD_UNSCREENED
from tessera_materials_lab import (
    BatchReconciliation,
    ItemReconciliation,
    LabRefused,
    PropertyAssay,
)
from tessera_materials_lab.assays import bind_checked_assay
from tessera_materials_structures import (
    HullClaim,
    MatchTolerances,
    NoveltyClaim,
    StabilityClaim,
    Structure,
    StructuresError,
    check_derivation,
    chemical_system,
    group_polymorphs,
    polymorph_group,
    reduced_formula,
    structural_fingerprint,
    structure_digest,
    validate_claim,
)
from tessera_materials_structures.errors import first_problem
from tessera_materials_structures.grouping import MAX_FINGERPRINT_SITES
from tessera_materials_structures.schema import Record

from . import DISABLED_CODE
from .evidence import Entry, EvidenceSource, MaterialsSurfaceRefused

MAX_RECORDS = 200
MAX_DISORDERED_SITES = 100
# Neighbour distances one read may compute; larger cells are listed as not compared.
MAX_DISTANCES = 2_000_000

RECORD_MALFORMED = "materials_evidence_malformed"
OK, INVALID = "ok", "invalid"

Gate = bool | Callable[[], bool]
Answer = dict[str, Any]

PACKAGES = {
    "tessera-materials": "tessera_materials",
    "tessera-materials-structures": "tessera_materials_structures",
    "tessera-materials-cascades": "tessera_materials_cascades",
    "tessera-materials-lab": "tessera_materials_lab",
    "tessera-materials-surfaces": "tessera_materials_surfaces",
}

# Pydantic's own error types, which are not codes of the Materials packages.
_GENERIC = frozenset(get_args(ErrorType))


def materials_enabled() -> bool:
    """True when the Materials module is active in this process's registry."""
    from tessera_control.research_modules import module_ids

    return MODULE_ID in module_ids()


def require_enabled(enabled: Gate = materials_enabled) -> None:
    if (enabled() if callable(enabled) else enabled) is not True:
        raise MaterialsSurfaceRefused(
            DISABLED_CODE, "the Materials module is not enabled on this instance"
        )


def read(
    name: str,
    source: EvidenceSource,
    *,
    enabled: Gate = materials_enabled,
    now: datetime | None = None,
) -> Answer:
    """The answer of one surface, or ``MaterialsSurfaceRefused`` while the module is off."""
    require_enabled(enabled)
    return {"surface": name, **_VIEWS[name](source, now or datetime.now(UTC))}


# -- records ---------------------------------------------------------------------------------


def _code(error: Exception) -> str:
    if isinstance(error, ValidationError):
        code = first_problem(error)[0]
    else:
        code = getattr(error, "code", None)
    return code if isinstance(code, str) and code not in _GENERIC else RECORD_MALFORMED


def _parsed(entry: Entry, view: Callable[[Any], Answer]) -> Answer:
    if entry.content is None:
        return {"record": entry.name, "state": INVALID, "code": entry.code}
    head = {"record": entry.name, "sha256": hashlib.sha256(entry.content).hexdigest()}
    try:
        return {**head, "state": OK, **view(json.loads(entry.content))}
    except (ValueError, ArithmeticError, RecursionError) as error:
        return {**head, "state": INVALID, "code": _code(error)}


def _listed(source: EvidenceSource, kind: str, view: Callable[[Any], Answer]) -> Answer:
    found = source.entries(kind)
    records = [_parsed(entry, view) for entry in islice(found, MAX_RECORDS)]
    return {"records": records, "truncated": next(found, None) is not None}


def _dump(record: Any) -> Any:
    return record.model_dump(mode="json")


# -- structures ------------------------------------------------------------------------------


def _structure(structure: Structure) -> Answer:
    disordered = [site for site in structure.sites if site.is_disordered]
    groups = {site.site_disorder_group for site in structure.sites} | {
        item.disorder_group for site in structure.sites for item in site.species
    }
    return {
        "structure_id": structure.structure_id,
        "structure_digest": structure_digest(structure),
        "representation": structure.representation,
        "chemical_system": chemical_system(structure),
        "reduced_formula": reduced_formula(structure),
        "polymorph_group": polymorph_group(structure),
        "lattice": _dump(structure.lattice),
        "periodicity": list(structure.periodicity),
        "charge": structure.charge,
        "spin_multiplicity": structure.spin_multiplicity,
        "symmetry": _dump(structure.symmetry),
        "origin": _dump(structure.origin),
        "site_count": len(structure.sites),
        "disordered": structure.is_disordered,
        "disorder_groups": sorted(groups - {None}),
        "disordered_site_count": len(disordered),
        "disordered_sites": [_dump(site) for site in disordered[:MAX_DISORDERED_SITES]],
    }


def _distances(structure: Structure) -> float:
    """How many neighbour distances fingerprinting this structure computes, at most."""
    first, second, third = structure.lattice.vectors
    cutoff = MatchTolerances().cutoff_angstrom
    images = 1
    for (ux, uy, uz), (vx, vy, vz), periodic in zip(
        (second, third, first), (third, first, second), structure.periodicity, strict=True
    ):
        area = math.hypot(uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)
        if periodic:
            images *= 2 * math.ceil(cutoff * area / structure.lattice.volume + 0.5) + 1
    count = len(structure.sites)
    return images * count * (count + 1) / 2


def _parent(child: Structure, known: Mapping[str, Structure]) -> Answer | None:
    name = child.origin.parent_structure_id
    if name is None:
        return None
    answer = {"structure_id": name, "enumeration_method": child.origin.enumeration_method}
    if name not in known:
        return {**answer, "link": "parent_not_published", "code": None}
    try:
        check_derivation(child, known[name])
    except StructuresError as error:
        return {**answer, "link": "refused", "code": error.code}
    return {**answer, "link": "verified", "code": None}


def _structures(source: EvidenceSource, _now: datetime) -> Answer:
    parsed: list[Structure] = []

    def view(value: Any) -> Answer:
        structure = Structure.model_validate(value)
        answer = _structure(structure)
        parsed.append(structure)
        return answer

    listed = _listed(source, "structures", view)
    # Two records under one id: neither can be a parent or a group member.
    repeated = {name for name, n in Counter(item.structure_id for item in parsed).items() if n > 1}
    known = {item.structure_id: item for item in parsed if item.structure_id not in repeated}
    records = []
    for row in listed["records"]:
        name = row.get("structure_id")
        if name in repeated:
            kept = {key: row[key] for key in ("record", "sha256")}
            row = {**kept, "state": INVALID, "code": "structure_id_repeated"}
        elif name is not None:
            row = {**row, "parent": _parent(known[name], known)}
        records.append(row)
    compared, left = [], MAX_DISTANCES
    for structure in known.values():
        # Fingerprinting also refuses a cell above MAX_FINGERPRINT_SITES, whatever it costs.
        cost = _distances(structure)
        if cost <= left and len(structure.sites) <= MAX_FINGERPRINT_SITES:
            left -= cost  # charged even if fingerprinting fails
            try:
                # One record that cannot be fingerprinted (e.g. overflowing coordinates)
                # is listed as not compared, not allowed to fail the whole read.
                structural_fingerprint(structure)
            except (StructuresError, ArithmeticError, ValueError):
                continue
            compared.append(structure)
    done = {item.structure_id for item in compared}
    return {
        **listed,
        "records": records,
        # Each inner list is one distinct polymorph; more than one id in it means duplicates.
        "polymorph_groups": [
            {"polymorph_group": key, "polymorphs": clusters}
            for key, clusters in group_polymorphs(compared).items()
        ],
        "not_compared": sorted(set(known) - done),
    }


# -- thermodynamic and novelty claims --------------------------------------------------------


class ClaimRecord(Record):
    claim_type: Literal["hull", "stability", "novelty"]
    claim: Any


def _hull(claim: HullClaim) -> Answer:
    return {
        "candidate_id": claim.candidate_id,
        "energy_above_hull_ev_per_atom": claim.energy_above_hull_ev_per_atom,
        "uncertainty_ev_per_atom": claim.uncertainty_ev_per_atom,
        "method": {**_dump(claim.method), "method_id": claim.method.method_id},
        "reference_set_version": claim.reference_set_version,
        "reference_phase_count": len(claim.reference_phases),
        "corrections": [_dump(item) for item in claim.corrections],
    }


def _claim(value: Any) -> Answer:
    record = ClaimRecord.model_validate(value)
    head = {"claim_type": record.claim_type}
    if record.claim_type == "novelty":
        novelty = validate_claim(NoveltyClaim, record.claim)
        return {**head, **_dump(novelty), "statement": novelty.statement}
    if record.claim_type == "hull":
        return {**head, **_hull(validate_claim(HullClaim, record.claim))}
    stability = validate_claim(StabilityClaim, record.claim)
    return {
        **head,
        **_hull(stability.hull),
        "label": stability.label,
        "threshold_ev_per_atom": stability.threshold_ev_per_atom,
        "threshold_within_uncertainty": stability.threshold_within_uncertainty,
    }


def _hull_claims(source: EvidenceSource, _now: datetime) -> Answer:
    return _listed(source, "hull-claims", _claim)


# -- hazard screens --------------------------------------------------------------------------


class ScreenRecord(Record):
    subject: HazardSubject
    screen: Any = None


def _pinned_policy(source: EvidenceSource, digest: str) -> HazardScreenPolicy | None:
    for entry in source.entries("hazard-policies"):
        try:
            policy = HazardScreenPolicy.model_validate(json.loads(entry.content or b"null"))
        except (ValueError, RecursionError):
            continue
        if policy.digest == digest:
            return policy
    return None


def _recorded_screen(value: Any) -> Answer | None:
    try:
        return _dump(HazardScreenResult.model_validate(value))
    except ValidationError:
        return None


def _hazard_screens(source: EvidenceSource, now: datetime) -> Answer:
    digest = source.pins().hazard_policy_digest
    policy = _pinned_policy(source, digest) if digest else None

    def gate(record: ScreenRecord) -> Answer:
        if record.screen is None:
            return {"status": "blocked", "code": HAZARD_SCREEN_MISSING}
        if digest is None or policy is None:
            missing = "not_pinned" if digest is None else "not_published"
            return {"status": "not_checked", "code": f"materials_hazard_policy_{missing}"}
        try:
            require_passing_hazard_screen(
                record.screen,
                subject=record.subject,
                policy=policy,
                policy_digest=digest,
                now=now,
            )
        except HazardScreenRefused as error:
            return {"status": "blocked", "code": error.code}
        return {"status": "passing", "code": None}

    def view(value: Any) -> Answer:
        record = ScreenRecord.model_validate(value)
        return {
            "candidate_id": record.subject.candidate_id,
            "elements": sorted(set(record.subject.elements)),
            "identifier_count": len(set(record.subject.identifiers)),
            "gate": gate(record),
            # As recorded. Only ``gate`` says whether it holds now, under the pinned policy.
            "recorded_screen": _recorded_screen(record.screen),
        }

    return {
        **_listed(source, "hazard-screens", view),
        "pinned_policy": {
            "policy_digest": digest,
            "policy_id": policy.policy_id if policy else None,
            "policy_version": policy.policy_version if policy else None,
            "expires_at": policy.expires_at if policy else None,
        },
        "checked_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# -- holdout splits --------------------------------------------------------------------------


class SplitRecord(Record):
    split_id: Name
    policy: SplitPolicy = SplitPolicy()
    records: list[dict[str, Any]]


def _split(value: Any) -> Answer:
    record = SplitRecord.model_validate(value)
    answer = {"split_id": record.split_id, "policy": _dump(record.policy)}
    try:
        sizes = verify_split(record.records, record.policy)
    except SplitRefused as error:
        # The detail names candidates and groups, which could reveal what is in the sealed
        # holdout. The code does not.
        return {**answer, "verdict": "refused", "code": error.code, "partition_sizes": None}
    return {**answer, "verdict": "disjoint", "code": None, "partition_sizes": sizes}


def _holdout_splits(source: EvidenceSource, _now: datetime) -> Answer:
    return _listed(source, "holdout-splits", _split)


# -- cascade runs ----------------------------------------------------------------------------


class CascadeRunRecord(Record):
    run_id: Name
    spec: Any
    outputs: Annotated[list[Any], Field(max_length=10_000)] = []
    decisions: Annotated[list[Any], Field(max_length=10_000)] = []


def _stages(spec: CascadeSpec) -> list[Answer]:
    return [
        {
            "level": stage.level,
            "title": LEVELS[stage.level].title,
            "evaluator": stage.evaluator,
            "executor": stage.executor,
            "typical_decision": stage.typical_decision,
            "risks": [_dump(risk) for risk in stage.risks],
            "images": [
                {
                    "image": image.pinned_image,
                    "tool_name": image.tool_name,
                    "tool_version": image.tool_version,
                }
                for image in stage.images
            ],
            "stage_digest": stage.digest,
            "promotion_rule": stage.promotion
            and {**_dump(stage.promotion), "rule_digest": stage.promotion.digest},
        }
        for stage in spec.stages
    ]


def _output(spec: CascadeSpec, output: StageOutput) -> Answer:
    head = {
        "candidate_id": output.candidate_id,
        "level": output.level,
        "output_digest": output.digest,
    }
    try:
        check_output(spec, output)
    except CascadeRefused as error:
        return {**head, "state": INVALID, "code": error.code}
    return {
        **head,
        "state": OK,
        "outcome": output.outcome,
        "codes": list(output.codes),
        "metrics": output.metrics,
        "risk_flags": list(output.risk_flags),
    }


def _verified(
    spec: CascadeSpec, outputs: list[StageOutput], decision: PromotionDecision, locked: str | None
) -> tuple[str, str | None]:
    """Apply the locked rule again and compare. The hazard evidence and owner release behind a
    level 4 decision are not in the record, so those two are reported as not checked."""
    if locked is None:
        return "not_checked", "materials_cascade_spec_not_pinned"
    chain = [
        item
        for item in outputs
        if item.candidate_id == decision.candidate_id and item.level <= decision.from_level
    ]
    differs = "not_reproduced", "materials_cascade_decision_differs"
    try:
        again = evaluate_promotion(
            spec,
            chain,
            from_level=decision.from_level,
            to_level=decision.to_level,
            locked_spec_digest=locked,
            rule_digest=decision.rule_digest,
        )
    except CascadeRefused as error:
        if error.code != HAZARD_UNSCREENED:
            return "not_reproduced", error.code
        last = next(item for item in chain if item.level == decision.from_level)
        same = (
            decision.advance
            and decision.spec_digest == spec.digest
            and decision.output_digest == last.digest
            and decision.next_structure_digest == last.next_structure_digest
            and decision.risks == spec.stages[decision.from_level].risks
            and decision.risk_flags == last.risk_flags
        )
        return ("clearance_not_checked", None) if same else differs
    return ("reproduced", None) if again == decision else differs


def _decision(
    spec: CascadeSpec, outputs: list[StageOutput], decision: PromotionDecision, locked: str | None
) -> Answer:
    verification, code = _verified(spec, outputs, decision, locked)
    answer = {
        "candidate_id": decision.candidate_id,
        "from_level": decision.from_level,
        "to_level": decision.to_level,
        "rule_digest": decision.rule_digest,
        "output_digest": decision.output_digest,
        "verification": verification,
        "code": code,
        "advance": None,
    }
    if verification not in ("reproduced", "clearance_not_checked"):
        return answer
    return {
        **answer,
        "advance": decision.advance,
        "reasons": [_dump(reason) for reason in decision.reasons],
        "risk_flags": list(decision.risk_flags),
        "owner_release_digest": decision.owner_release_digest,
    }


def _cascade_runs(source: EvidenceSource, _now: datetime) -> Answer:
    pinned = source.pins().cascade_spec_digest

    def view(value: Any) -> Answer:
        record = CascadeRunRecord.model_validate(value)
        spec = load_cascade_spec(record.spec)
        outputs = [StageOutput.model_validate(item) for item in record.outputs]
        decisions = [PromotionDecision.model_validate(item) for item in record.decisions]
        lock = "locked" if spec.digest == pinned else "not_locked"
        return {
            "run_id": record.run_id,
            "cascade_id": spec.cascade_id,
            "cascade_version": spec.cascade_version,
            "spec_digest": spec.digest,
            "spec_lock": lock if pinned else "not_pinned",
            "stages": _stages(spec),
            "outputs": [_output(spec, item) for item in outputs],
            "decisions": [_decision(spec, outputs, item, pinned) for item in decisions],
        }

    return {**_listed(source, "cascade-runs", view), "pinned_spec_digest": pinned}


# -- lab reconciliations ---------------------------------------------------------------------


class LabReconciliationRecord(Record):
    reconciliation: Any
    assays: Annotated[list[Any], Field(max_length=10_000)] = []


def _xrd(entry: ItemReconciliation) -> Answer | None:
    if entry.xrd is None:
        return None
    # The pattern's location stays out: only its digest identifies it here.
    shown = entry.xrd.model_dump(mode="json", exclude={"pattern_uri", "item_id", "schema_version"})
    return {**shown, "interpretation_digest": entry.xrd.digest}


def _item(batch: BatchReconciliation, item_id: str) -> Answer:
    entry, target = batch.entry(item_id), batch.target(item_id)
    answer = {"item_id": item_id, "target_phase": _dump(target)}
    if entry is None:
        return {**answer, "item_state": None}
    return {
        **answer,
        "item_state": entry.state,
        "identified_phases": [_dump(phase) for phase in entry.identified_phases],
        "xrd": _xrd(entry),
        "evidence_digests": list(entry.evidence_digests),
        # Who signed and what they noted stay in the laboratory's own file.
        "receipt": {
            "receipt_digest": entry.receipt.receipt_digest,
            "signed_at": entry.receipt.signed_at,
        },
    }


def _assay(batch: BatchReconciliation, value: Any, batch_digest: str | None = None) -> Answer:
    try:
        assay = PropertyAssay.model_validate(value)
    except ValidationError as error:
        return {"assay_id": None, "state": "refused", "code": _code(error)}
    head = {"assay_id": assay.assay_id, "item_id": assay.item_id}
    try:
        bound = bind_checked_assay(assay, batch, batch_digest)
    except LabRefused as error:
        return {**head, "state": "refused", "code": error.code}
    return {
        **head,
        "state": "bound",
        "property_name": assay.property_name,
        "value": assay.value,
        "uncertainty": assay.uncertainty,
        "unit": assay.unit,
        "conditions": assay.conditions,
        "phase_id": bound.phase.phase_id,
        "mixture": [phase.phase_id for phase in bound.mixture],
        "measures_pure_target": bound.measures_pure_target,
        "phase_evidence_digests": list(bound.phase_evidence_digests),
        "data_digest": assay.data_digest,
    }


def _lab(value: Any) -> Answer:
    record = LabReconciliationRecord.model_validate(value)
    batch = BatchReconciliation.model_validate(record.reconciliation)
    # Validated once here, not again for every assay.
    batch_digest = batch.digest if record.assays else None
    return {
        "lab_id": batch.lab_id,
        "summary": _dump(batch.summary()),
        "items": [_item(batch, item.item_id) for item in batch.planned],
        "assays": [_assay(batch, item, batch_digest) for item in record.assays],
    }


def _lab_reconciliations(source: EvidenceSource, _now: datetime) -> Answer:
    return _listed(source, "lab-reconciliations", _lab)


# -- plugins ---------------------------------------------------------------------------------


def _package(distribution: str, module: str) -> Answer:
    try:
        installed = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        installed = None
    try:
        loaded, error = importlib.import_module(module), None
    except Exception as failure:  # noqa: BLE001 - a package that does not load is the finding
        loaded, error = None, type(failure).__name__
    return {
        "package": distribution,
        "installed_version": installed,
        "module_version": getattr(loaded, "__version__", None),
        "loaded": loaded is not None,
        "error": error,
    }


def _plugins(_source: EvidenceSource, _now: datetime) -> Answer:
    records = [_package(name, module) for name, module in PACKAGES.items()]
    return {"records": records, "truncated": False}


_VIEWS: dict[str, Callable[[EvidenceSource, datetime], Answer]] = {
    "structures": _structures,
    "hull-claims": _hull_claims,
    "hazard-screens": _hazard_screens,
    "holdout-splits": _holdout_splits,
    "cascade-runs": _cascade_runs,
    "lab-reconciliations": _lab_reconciliations,
    "plugins": _plugins,
}
