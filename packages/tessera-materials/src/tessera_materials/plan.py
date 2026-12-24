"""The Materials plan format: the ``materials`` extension of a governed experiment (ADR 0194)."""

from __future__ import annotations

import json
from datetime import date
from importlib.resources import files
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from tessera_control.research_models import StrictResearchRequest

from .objectives import PlannedObjective
from .splits import SplitPolicy
from .types import PLACEHOLDER_DIGEST, Day, Name, OmitNone, Sha256, Text
from .vocabulary import METRICS

EXAMPLE_EXPERIMENT_FILE = "example_experiment.json"
EXPERIMENT_SCHEMA_FILE = "experiment.schema.json"
# Check ids a campaign that pins this module may not skip. Core owns the vocabulary and refuses
# an id it cannot verify, so the split and hazard checks of this package are not listed here.
REQUIRED_CHECKS = ("beat_baseline_and_null", "kill_rule")


def _real_day(value: str) -> str:
    date.fromisoformat(value)
    return value


SiblingName = Annotated[str, StringConstraints(pattern=r"^tessera-materials-[a-z0-9-]{1,60}$")]
ClaimScope = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:/-]{0,127}$")]


class CascadeRef(StrictResearchRequest):
    """The fidelity-cascade spec the plan runs under, by the sha256 of its file."""

    cascade_id: Name
    spec_digest: Sha256


class HazardScreenPin(StrictResearchRequest):
    """The hazard policy every synthesis proposal is screened under."""

    policy_id: Name
    policy_version: Name
    policy_digest: Sha256


class ReferenceSetPin(StrictResearchRequest):
    """The dated reference set behind every hull and novelty figure."""

    reference_set_id: Name
    version: Name
    dated: Annotated[Day, AfterValidator(_real_day)]
    digest: Sha256


class SiblingPin(StrictResearchRequest):
    """A sibling package the plan relies on, by the sha256 of its distribution file. The
    module digest covers only this package's own files."""

    version: Name
    digest: Sha256


class HoldoutSnapshot(StrictResearchRequest):
    snapshot_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    digest: Sha256


class SealedHoldout(OmitNone):
    """The sealed partition. A locked plan pins its snapshot or says why it has none."""

    description: Text
    snapshot: HoldoutSnapshot | None = None
    claim_scope: ClaimScope | None = None
    seal_waiver: Text | None = None

    @model_validator(mode="after")
    def _coherent(self) -> SealedHoldout:
        if self.snapshot is not None and self.seal_waiver is not None:
            raise ValueError("sealed_holdout takes a snapshot or a seal_waiver, not both")
        if self.claim_scope is not None and self.snapshot is None:
            raise ValueError("sealed_holdout.claim_scope requires sealed_holdout.snapshot")
        return self


class MaterialsExperiment(OmitNone):
    """The format of a Materials plan experiment. Values belong to the instance."""

    status: Literal["EXAMPLE", "DRAFT", "LOCKED"]
    status_note: Text
    program: Text
    module_id: Literal["tessera.materials"]
    cascade: CascadeRef
    split_policy: SplitPolicy
    sealed_holdout: SealedHoldout
    objective: PlannedObjective
    hazard_screen: HazardScreenPin
    reference_set: ReferenceSetPin
    sibling_packages: Annotated[dict[SiblingName, SiblingPin], Field(max_length=16)] | None = None
    kill_rule: Text
    planted_signal_and_null: Text
    required_checks: list[Literal["beat_baseline_and_null", "kill_rule"]]
    metric_categories: Annotated[list[str], Field(min_length=1, max_length=64)]

    def pinned_digests(self) -> dict[str, str]:
        """Every file the plan pins, by name, except the sealed holdout."""
        pins = {
            "cascade_spec": self.cascade.spec_digest,
            "hazard_screen_policy": self.hazard_screen.policy_digest,
            "reference_set": self.reference_set.digest,
        }
        for name, pin in sorted((self.sibling_packages or {}).items()):
            pins[f"sibling:{name}"] = pin.digest
        return pins

    @model_validator(mode="after")
    def _coherent(self) -> MaterialsExperiment:
        if sorted(self.required_checks) != sorted(REQUIRED_CHECKS):
            raise ValueError("required_checks must be exactly the module's required checks")
        if len(set(self.metric_categories)) != len(self.metric_categories):
            raise ValueError("metric_categories repeats a name")
        unknown = sorted(set(self.metric_categories) - set(METRICS))
        if unknown:
            raise ValueError(f"metric_categories names unknown metric {unknown[0]!r}")
        missing = sorted(set(self.objective.metrics) - set(self.metric_categories))
        if missing:
            raise ValueError(f"metric_categories omits the objective's {missing[0]}")
        snapshot = self.sealed_holdout.snapshot
        if snapshot is not None and snapshot.digest in self.pinned_digests().values():
            raise ValueError("sealed_holdout.snapshot is also pinned as an ordinary input")
        if self.status == "LOCKED":
            self._check_locked()
        return self

    def _check_locked(self) -> None:
        holdout = self.sealed_holdout
        if holdout.snapshot is None and holdout.seal_waiver is None:
            raise ValueError(
                "a LOCKED plan must pin sealed_holdout.snapshot or set sealed_holdout.seal_waiver"
            )
        pins = self.pinned_digests()
        if holdout.snapshot is not None:
            pins["sealed_holdout"] = holdout.snapshot.digest
        for name, digest in pins.items():
            if digest == PLACEHOLDER_DIGEST:
                raise ValueError(f"a LOCKED plan may not pin the placeholder digest: {name}")


def _package_text(name: str) -> str:
    return files("tessera_materials").joinpath(name).read_text(encoding="utf-8")


def validate_experiment(data: Any) -> dict[str, Any]:
    """Validate an experiment against the format; returns the canonical JSON form."""
    return MaterialsExperiment.model_validate(data).model_dump(mode="json")


def example_experiment() -> dict[str, Any]:
    """The EXAMPLE experiment shipped with the package (illustrative values only)."""
    return validate_experiment(json.loads(_package_text(EXAMPLE_EXPERIMENT_FILE)))


def experiment_json_schema() -> dict[str, Any]:
    """The JSON Schema shipped as ``experiment.schema.json``."""
    schema = MaterialsExperiment.model_json_schema()
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **schema}
