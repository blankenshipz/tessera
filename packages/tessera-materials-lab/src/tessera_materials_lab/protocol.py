"""Synthesis and characterization protocols, and the batch request a laboratory receives.

These are documents for people. No field addresses an instrument, and a field that looks like a
command is refused by name. A batch request cannot be built without a passing hazard screen for
every item and an owner release of exactly that batch.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, field_validator, model_validator
from tessera_materials import (
    HazardScreenPolicy,
    HazardScreenResult,
    HazardSubject,
    require_passing_hazard_screen,
)
from tessera_materials.hazard import (
    HAZARD_RESTRICTED_SUBSTANCE,
    HAZARD_SCREEN_FAILED,
    HAZARD_SCREEN_MISSING,
    Instant,
)
from tessera_materials.plan import HazardScreenPin
from tessera_materials.types import PLACEHOLDER_DIGEST, Name, Sha256, Text
from tessera_materials.vocabulary import is_chemical_system
from tessera_materials_structures.errors import coded
from tessera_materials_structures.schema import Record

from .errors import (
    HAZARD_SUBJECT_INCOMPLETE,
    INSTRUMENT_COMMAND,
    ITEM_REPEATED,
    OWNER_RELEASE_EXPIRED,
    OWNER_RELEASE_MISMATCH,
    OWNER_RELEASE_NOT_YET_VALID,
    OWNER_RELEASE_REQUIRED,
    PROTOCOL_MISMATCH,
    RECORD_MALFORMED,
    LabRefused,
    validated,
)

MAX_BATCH_ITEMS = 1_000
_COMMAND_WORDS = frozenset(
    "actuate actuator actuators command commands driver endpoint execute gcode instrument"
    " instruments motion motor robot scpi setpoint setpoints".split()
)


def _not_placeholder(value: str) -> str:
    if value == PLACEHOLDER_DIGEST:
        raise coded(RECORD_MALFORMED, "the placeholder digest identifies nothing")
    return value


RealSha256 = Annotated[Sha256, AfterValidator(_not_placeholder)]
PositiveFloat = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class LabRecord(Record):
    """An immutable record. Unknown fields are refused; command-like ones with their own code."""

    @model_validator(mode="before")
    @classmethod
    def _no_commands(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            for key in value:
                if key in cls.model_fields:
                    continue
                spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key))
                words = re.split(r"[^a-z0-9]+", spaced.lower())
                if _COMMAND_WORDS.intersection(words):
                    raise coded(
                        INSTRUMENT_COMMAND, f"{str(key)[:80]!r}: these records carry no commands"
                    )
        return value

    def canonical_bytes(self) -> bytes:
        """The file to store and deliver; its sha256 is ``digest``."""
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


class PhaseRef(LabRecord):
    """A crystalline phase. ``structure_digest`` is ``structure_digest()`` of its structure."""

    phase_id: Name
    chemical_system: str
    structure_digest: RealSha256 | None = None

    @field_validator("chemical_system")
    @classmethod
    def _system(cls, value: str) -> str:
        if not is_chemical_system(value):
            raise coded(RECORD_MALFORMED, "chemical_system is not sorted element symbols")
        return value

    def same_phase(self, other: PhaseRef) -> bool:
        """The same id, or the same structure under two ids."""
        return self.phase_id == other.phase_id or (
            self.structure_digest is not None and self.structure_digest == other.structure_digest
        )


class ProtocolStep(LabRecord):
    """One instruction for a person. The stated conditions are a plan, not a setpoint."""

    step_id: Name
    kind: Literal["prepare", "react", "heat", "cool", "separate", "wash", "dry", "activate"]
    instruction: Text
    temperature_k: PositiveFloat | None = None
    duration_h: PositiveFloat | None = None
    atmosphere: Text | None = None


class CharacterizationStep(LabRecord):
    step_id: Name
    method: Literal[
        "powder_xrd",
        "single_crystal_xrd",
        "gas_sorption",
        "thermogravimetry",
        "elemental_analysis",
        "electron_microscopy",
        "spectroscopy",
    ]
    instruction: Text


class LabProtocol(LabRecord):
    """How every item of a batch is made and characterized. A batch pins it by ``digest``."""

    schema_version: Literal["1"] = "1"
    protocol_id: Name
    protocol_version: Name
    lab_id: Name
    hazard_screen: HazardScreenPin
    synthesis: Annotated[tuple[ProtocolStep, ...], Field(min_length=1, max_length=200)]
    characterization: Annotated[
        tuple[CharacterizationStep, ...], Field(min_length=1, max_length=100)
    ]

    @model_validator(mode="after")
    def _coherent(self) -> LabProtocol:
        ids = [step.step_id for step in (*self.synthesis, *self.characterization)]
        if len(set(ids)) != len(ids):
            raise coded(ITEM_REPEATED, "step ids must be unique")
        if not any(step.method.endswith("_xrd") for step in self.characterization):
            raise coded(RECORD_MALFORMED, "a protocol needs an XRD step to identify the phase")
        if self.hazard_screen.policy_digest == PLACEHOLDER_DIGEST:
            raise coded(RECORD_MALFORMED, "hazard_screen pins the placeholder digest")
        return self


class PlannedItem(LabRecord):
    """One synthesis attempt. ``hazard_subject`` covers the target, every precursor and every
    expected by-product."""

    item_id: Name
    candidate_id: Name
    target_phase: PhaseRef
    hazard_subject: HazardSubject
    hazard_screen: HazardScreenResult

    @model_validator(mode="before")
    @classmethod
    def _screen_attached(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and value.get("hazard_screen") is None:
            raise coded(HAZARD_SCREEN_MISSING, "no hazard screen is attached")
        return value

    @model_validator(mode="after")
    def _screened(self) -> PlannedItem:
        screen, subject = self.hazard_screen, self.hazard_subject
        if screen.outcome != "passed":
            restricted = screen.outcome == "restricted"
            raise coded(
                HAZARD_RESTRICTED_SUBSTANCE if restricted else HAZARD_SCREEN_FAILED,
                f"the hazard screen of {self.item_id} is {screen.outcome}",
            )
        if {screen.candidate_id, subject.candidate_id} != {self.candidate_id}:
            raise coded(HAZARD_SUBJECT_INCOMPLETE, "the screen covers another candidate")
        missing = set(self.target_phase.chemical_system.split("-")) - set(subject.elements)
        if missing:
            raise coded(
                HAZARD_SUBJECT_INCOMPLETE,
                f"the hazard subject of {self.item_id} omits {', '.join(sorted(missing))}",
            )
        return self


class SynthesisBatch(LabRecord):
    """What would be done. The owner releases this content, by its ``digest``."""

    batch_id: Name
    lab_id: Name
    protocol_digest: RealSha256
    items: Annotated[tuple[PlannedItem, ...], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]

    @model_validator(mode="after")
    def _unique_items(self) -> SynthesisBatch:
        ids = [item.item_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise coded(ITEM_REPEATED, "planned item ids must be unique")
        return self


class OwnerReleaseRecord(LabRecord):
    """The owner's decision to release one batch, needed at every involvement level.

    This record does not authenticate anyone: the instance must establish that ``released_by``
    is the owner.
    """

    release_id: Name
    role: Literal["owner"]
    decision: Literal["released"]
    released_by: Name
    batch_digest: RealSha256
    released_at: Instant
    expires_at: Instant

    @model_validator(mode="after")
    def _ordered(self) -> OwnerReleaseRecord:
        if self.released_at >= self.expires_at:
            raise coded(OWNER_RELEASE_MISMATCH, "released_at must be before expires_at")
        return self


class SynthesisBatchRequest(LabRecord):
    """A batch with the owner release that covers it. Check it with ``require_released_batch``
    before it goes to the laboratory: expiry and the policy itself need a clock and the policy."""

    schema_version: Literal["1"] = "1"
    batch: SynthesisBatch
    owner_release: OwnerReleaseRecord

    @model_validator(mode="before")
    @classmethod
    def _release_attached(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and value.get("owner_release") is None:
            raise coded(OWNER_RELEASE_REQUIRED, "a physical request needs an owner release")
        return value

    @model_validator(mode="after")
    def _release_covers_batch(self) -> SynthesisBatchRequest:
        if self.owner_release.batch_digest != self.batch.digest:
            raise coded(OWNER_RELEASE_MISMATCH, "the owner release covers another batch")
        return self


def check_protocol(request: SynthesisBatchRequest, protocol: LabProtocol) -> None:
    """Refuse a request that does not run under exactly this protocol."""
    batch = request.batch
    if (batch.protocol_digest, batch.lab_id) != (protocol.digest, protocol.lab_id):
        raise LabRefused(PROTOCOL_MISMATCH, "the batch pins another protocol or laboratory")


def require_released_batch(
    request: Any,
    *,
    protocol: LabProtocol,
    policy: HazardScreenPolicy,
    now: datetime | None = None,
) -> SynthesisBatchRequest:
    """Return the validated request, or refuse it. Call this before sending any request.

    Every item's screen is reproduced under the policy the protocol pins. Refusals are
    ``LabRefused``, or ``HazardScreenRefused`` from the hazard gate. The receiving laboratory's
    own safety review still applies.
    """
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    request = validated(SynthesisBatchRequest, request)
    protocol = validated(LabProtocol, protocol)
    check_protocol(request, protocol)
    pin = protocol.hazard_screen
    if (policy.policy_id, policy.policy_version) != (pin.policy_id, pin.policy_version):
        raise LabRefused(PROTOCOL_MISMATCH, "the protocol pins another hazard policy")
    for item in request.batch.items:
        require_passing_hazard_screen(
            item.hazard_screen,
            subject=item.hazard_subject,
            policy=policy,
            policy_digest=pin.policy_digest,
            now=now,
        )
    release = request.owner_release
    if now < datetime.fromisoformat(release.released_at):
        raise LabRefused(OWNER_RELEASE_NOT_YET_VALID, "the owner release is dated in the future")
    if now >= datetime.fromisoformat(release.expires_at):
        raise LabRefused(
            OWNER_RELEASE_EXPIRED, f"the owner release expired at {release.expires_at}"
        )
    return request
