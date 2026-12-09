"""Strict worker lifecycle command bodies."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .route_width import ROUTE_WIDTH_HARD_CAP

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# The highest route width (concurrent paid routes) an operator may configure for a Salad
# executor; control, the providers file, the executor and the slot reader all share it.
# ADR 0254's installation hard cap, raised to 64 by ADR 0275 (one constant for both names).
SALAD_ROUTE_WIDTH_MAX = ROUTE_WIDTH_HARD_CAP
# The highest ``max_open_billable_frames`` one Salad guardian accepts
# (``salad_safety_service.MAX_OPEN_BILLABLE_FRAMES_LIMIT``; a test keeps the two equal). Control
# reads it for the operator's recorded guardian frame count without importing the guardian.
SALAD_GUARDIAN_FRAMES_MAX = 16

Metadata = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class WorkerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RegisterWorker(WorkerRequest):
    worker_principal_id: Identifier
    approved_build_identifier: Metadata
    approved_build_digest: Digest
    trust_class: Metadata
    region: Metadata


class WorkerLifecycle(WorkerRequest):
    expected_revision: Annotated[int, Field(strict=True, ge=1)]


class SaladRouteCapacity(WorkerRequest):
    """What a Salad executor reports about its paid-route slots (ADR 0241): information for
    operators and the capacity view only; control never trusts it for any decision."""

    max_concurrent_paid_routes: Annotated[int, Field(strict=True, ge=1, le=SALAD_ROUTE_WIDTH_MAX)]
    in_flight: Annotated[int, Field(strict=True, ge=0, le=64)]
    leased_pending: Annotated[int, Field(strict=True, ge=0, le=64)]
    guardian_open_frames: Annotated[int, Field(strict=True, ge=0, le=10_000)] | None = None
    guardian_max_open_frames: Annotated[int, Field(strict=True, ge=0, le=10_000)] | None = None
    # When the guardian figures were sampled (ISO-8601 UTC, ``2026-11-28T12:00:00Z``); None
    # exactly when both figures are None.
    guardian_sampled_at: (
        Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")] | None
    ) = None
    lease_at_admission: bool

    @model_validator(mode="after")
    def _sample_time_matches_figures(self) -> "SaladRouteCapacity":
        figures = self.guardian_open_frames is not None or self.guardian_max_open_frames is not None
        if figures != (self.guardian_sampled_at is not None):
            raise ValueError("guardian_sampled_at is set exactly when a guardian figure is")
        if self.guardian_sampled_at is not None:
            try:
                datetime.strptime(self.guardian_sampled_at, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                raise ValueError("guardian_sampled_at is not a UTC timestamp") from None
        return self


class WorkerHeartbeat(WorkerRequest):
    """A liveness beat. The memory figures are optional and, when sent, are what the worker
    host reports about itself (ADR 0067): memory available now, and the memory limit its
    stage containers run with. They feed placement and retry decisions and nothing else."""

    memory_available_bytes: Annotated[int, Field(strict=True, ge=0, le=2**50)] | None = None
    container_memory_bytes: Annotated[int, Field(strict=True, ge=1_048_576, le=2**50)] | None = None
    salad_route_capacity: SaladRouteCapacity | None = None
