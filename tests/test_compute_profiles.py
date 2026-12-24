"""Compute profile placement, lease budgeting, settlement and external receipt contracts."""

import random
from dataclasses import fields, replace
from fractions import Fraction
from math import ceil
from pathlib import Path

import pytest

from tessera_control.compute_profiles import (
    EXTERNAL_JOB_KINDS,
    KIND_REQUIREMENTS,
    NO_ACCELERATOR,
    ComputeProfile,
    ComputeProfileError,
    ExecutionTopology,
    ExternalJobReceipt,
    HardwareProvenance,
    LeaseBudgetReservation,
    LeaseSettlement,
    NumericPrecision,
    ProfileKind,
    ProviderCapabilities,
    SettlementStatus,
    reserve_lease_budget,
    settle_lease_partial_loss,
    validate_external_job_receipt,
    validate_profile_placement,
)

COLOCATED = ExecutionTopology.COLOCATED_SIMULATION
LEASE = ExecutionTopology.PRIVATE_SERVICE_LEASE
EXTERNAL = ExecutionTopology.EXTERNAL_MULTINODE_JOB


HEX = "1" * 64
KIND_CAPABILITIES = {
    ProfileKind.BATCH_GPU: {"gpu-memory:24gb", "checkpointing"},
    ProfileKind.XLA_BATCH: {"precision:fp32", "compile-cache:cold", "memory-preallocation:off"},
    ProfileKind.SIM_GPU: {
        "driver:570",
        "headless-rendering",
        f"simulator-digest:{HEX}",
        "parallel-environments:64",
    },
    ProfileKind.CPU_HPC: {
        "cpu-cores:64",
        "memory:256gb",
        "scratch:1tb",
        "license:site",
        "scheduler:batch",
    },
    ProfileKind.INFERENCE_SERVICE: {"latency-target:50ms", "warm-up:120s", "concurrency:8"},
    ProfileKind.MULTI_GPU_TRAIN: {"interconnect:all-to-all"},
    ProfileKind.CLUSTER_TRAIN: {
        "nodes:4",
        "rank-contract:one-per-gpu",
        "rendezvous:static",
        "all-or-nothing-start",
    },
}
CHECKPOINTED_KINDS = {ProfileKind.MULTI_GPU_TRAIN, ProfileKind.CLUSTER_TRAIN}
BASE_CAPABILITIES = frozenset({"cuda", "egress-control"})


def make_profile(**changes):
    """Build an approved profile with the declarations its kind requires."""
    kind = ProfileKind(changes.get("kind", ProfileKind.BATCH_GPU))
    values = {
        "profile_id": "profile-1",
        "kind": ProfileKind.BATCH_GPU,
        "topology": COLOCATED,
        "required_capabilities": BASE_CAPABILITIES | KIND_CAPABILITIES[kind],
        "allowed_gpu_classes": frozenset({"gpu-a", "gpu-b"}),
        "min_gpu_count": 1,
        "max_gpu_count": 4,
        "requires_low_latency": False,
        "max_lifetime_seconds": 7200,
        "rate_cents_per_hour": 250,
        "checkpoint_interval_seconds": 600 if kind in CHECKPOINTED_KINDS else None,
        "operator_approved": True,
    }
    return ComputeProfile(**{**values, **changes})


def make_external_profile(**changes):
    return make_profile(**{"kind": ProfileKind.CLUSTER_TRAIN, "topology": EXTERNAL, **changes})


def make_provider(**changes):
    values = {
        "provider_id": "provider-1",
        "reported_capabilities": BASE_CAPABILITIES.union({"extra"}, *KIND_CAPABILITIES.values()),
        "supports_interruptible": True,
        "supports_dedicated": True,
        "gpu_classes": frozenset({"gpu-a", "gpu-c"}),
        "max_gpus_per_host": 2,
    }
    return ProviderCapabilities(**{**values, **changes})


def place(profile=None, provider=None, *, interruptible=False, gpu_class="gpu-a", gpus=1):
    return validate_profile_placement(
        profile or make_profile(),
        provider or make_provider(),
        requested_interruptible=interruptible,
        requested_gpu_class=gpu_class,
        requested_gpu_count=gpus,
    )


def make_hardware(**changes):
    values = {
        "gpu_class": "gpu-a",
        "driver_version": "570.10",
        "numeric_precision": NumericPrecision.BF16,
        "container_digest": "sha256:" + "a" * 64,
        "accelerator_count": 2,
    }
    return HardwareProvenance(**{**values, **changes})


def make_receipt(**changes):
    values = {
        "profile_id": "profile-1",
        "profile_digest": make_external_profile().profile_digest(),
        "kind": ProfileKind.CLUSTER_TRAIN,
        "approved_input_digest": "b" * 64,
        "spend_limit_cents": 1000,
        "external_job_id": "job-1",
        "checkpoint_digests": ("c" * 64, "d" * 64),
        "final_receipt_digest": "e" * 64,
        "actual_spend_cents": 900,
        "hardware_provenance": make_hardware(),
        "external_request_digest": "a" * 64,
    }
    return ExternalJobReceipt(**{**values, **changes})


def make_reservation(seconds=7200, rate=250):
    profile = make_profile(max_lifetime_seconds=seconds, rate_cents_per_hour=rate)
    return reserve_lease_budget(profile, available_budget_cents=10**15)


def settle(reservation=None, **changes):
    values = {
        "billable_lease_seconds": 3600,
        "completed_episodes": 10,
        "total_planned_episodes": 10,
        "lost_episodes": 0,
        "service_lost": False,
    }
    return settle_lease_partial_loss(reservation or make_reservation(), **{**values, **changes})


# --- Topologies and kinds ------------------------------------------------------------


@pytest.mark.parametrize("topology", list(ExecutionTopology))
@pytest.mark.parametrize("kind", list(ProfileKind))
def test_only_cluster_kinds_use_the_external_topology(kind, topology):
    external_kind = kind in {ProfileKind.CPU_HPC, ProfileKind.CLUSTER_TRAIN}
    if external_kind == (topology is EXTERNAL):
        profile = make_profile(kind=kind.value, topology=topology.value)
        assert profile.kind is kind and profile.topology is topology
        decision = place(profile)
        assert decision.accepted is (topology is not EXTERNAL)
    else:
        with pytest.raises(ComputeProfileError) as error:
            make_profile(kind=kind, topology=topology)
        assert error.value.code == "topology_mismatch"


def test_closed_sets_match_the_documented_contract():
    assert {item.value for item in ExecutionTopology} == {
        "colocated_simulation",
        "private_service_lease",
        "external_multinode_job",
    }
    assert {item.value for item in ProfileKind} == {
        "batch_gpu",
        "xla_batch",
        "sim_gpu",
        "cpu_hpc",
        "inference_service",
        "multi_gpu_train",
        "cluster_train",
    }
    assert EXTERNAL_JOB_KINDS == {ProfileKind.CPU_HPC, ProfileKind.CLUSTER_TRAIN}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"topology": "anywhere"}, "invalid_choice"),
        ({"min_gpu_count": 5}, "invalid_gpu_range"),
        ({"min_gpu_count": 0}, "invalid_gpu_range"),
        ({"allowed_gpu_classes": frozenset()}, "invalid_gpu_classes"),
        ({"required_capabilities": {"cuda"}}, "invalid_type"),
        ({"max_lifetime_seconds": 0}, "invalid_integer"),
        ({"max_lifetime_seconds": True}, "invalid_integer"),
        ({"rate_cents_per_hour": -1}, "invalid_integer"),
        ({"rate_cents_per_hour": 2.5}, "invalid_integer"),
        ({"checkpoint_interval_seconds": 0}, "invalid_integer"),
        ({"operator_approved": 1}, "invalid_boolean"),
    ],
    ids=str,
)
def test_malformed_profile_is_rejected(changes, code):
    with pytest.raises(ComputeProfileError) as error:
        make_profile(**changes)
    assert error.value.code == code


def test_unknown_profile_kind_is_rejected():
    with pytest.raises(ComputeProfileError) as error:
        replace(make_profile(), kind="quantum")
    assert error.value.code == "invalid_choice"


def test_cpu_cluster_profile_declares_no_gpu_classes():
    cpu = {"kind": ProfileKind.CPU_HPC, "min_gpu_count": 0, "max_gpu_count": 0}
    assert make_external_profile(**cpu, allowed_gpu_classes=frozenset()).max_gpu_count == 0
    with pytest.raises(ComputeProfileError) as error:
        make_external_profile(**cpu)
    assert error.value.code == "invalid_gpu_classes"


@pytest.mark.parametrize(
    "changes",
    [
        {"profile_id": "profile-2"},
        {"kind": "sim_gpu"},
        {"topology": LEASE},
        {"required_capabilities": frozenset(KIND_CAPABILITIES[ProfileKind.BATCH_GPU])},
        {"allowed_gpu_classes": frozenset({"gpu-a"})},
        {"min_gpu_count": 2},
        {"max_gpu_count": 3},
        {"requires_low_latency": True},
        {"max_lifetime_seconds": 7201},
        {"rate_cents_per_hour": 251},
        {"allow_interruptible": True},
        {"checkpoint_interval_seconds": 60},
        {"operator_approved": False},
    ],
    ids=str,
)
def test_profile_digest_is_stable_and_covers_every_field(changes):
    assert make_profile().profile_digest() == make_profile().profile_digest()
    assert make_profile(**changes).profile_digest() != make_profile().profile_digest()


# --- Declarations required by each kind ----------------------------------------------


def profile_for(kind, **changes):
    topology = EXTERNAL if kind in EXTERNAL_JOB_KINDS else COLOCATED
    return make_profile(**{"kind": kind, "topology": topology, **changes})


def test_requirements_match_the_documented_contract():
    assert set(KIND_REQUIREMENTS) == set(ProfileKind) == set(KIND_CAPABILITIES)
    for kind, needed in KIND_REQUIREMENTS.items():
        names = {item.partition(":")[0] for item in KIND_CAPABILITIES[kind]}
        assert names == {*needed.flags, *needed.valued}
        assert needed.checkpoint_interval is (kind in CHECKPOINTED_KINDS)


@pytest.mark.parametrize("kind", list(ProfileKind))
def test_each_kind_accepts_exactly_its_minimum_declarations(kind):
    minimum = frozenset(KIND_CAPABILITIES[kind])
    assert profile_for(kind, required_capabilities=minimum).required_capabilities == minimum


@pytest.mark.parametrize("kind", list(ProfileKind))
def test_each_kind_refuses_empty_or_unrelated_declarations(kind):
    for capabilities in (frozenset(), BASE_CAPABILITIES):
        with pytest.raises(ComputeProfileError) as error:
            profile_for(kind, required_capabilities=capabilities)
        assert error.value.reason_codes == ("capability_declaration_missing",)


@pytest.mark.parametrize(
    ("kind", "capability"),
    [(kind, item) for kind, items in KIND_CAPABILITIES.items() for item in sorted(items)],
)
def test_each_required_declaration_is_needed_and_named(kind, capability):
    name, has_value, _ = capability.partition(":")
    others = frozenset(KIND_CAPABILITIES[kind] - {capability})
    incomplete = [others] + ([others | {name}, others | {f"{name}:"}] if has_value else [])
    for capabilities in incomplete:
        with pytest.raises(ComputeProfileError, match=name) as error:
            profile_for(kind, required_capabilities=capabilities)
        assert error.value.code == "capability_declaration_missing"


@pytest.mark.parametrize("kind", list(ProfileKind))
def test_only_training_kinds_need_a_checkpoint_interval(kind):
    if kind not in CHECKPOINTED_KINDS:
        assert profile_for(kind, checkpoint_interval_seconds=None).kind is kind
        return
    with pytest.raises(ComputeProfileError) as error:
        profile_for(kind, checkpoint_interval_seconds=None)
    assert error.value.reason_codes == ("checkpoint_interval_required",)
    with pytest.raises(ComputeProfileError) as error:
        profile_for(kind, checkpoint_interval_seconds=None, required_capabilities=frozenset())
    assert error.value.reason_codes == (
        "capability_declaration_missing",
        "checkpoint_interval_required",
    )


# --- Hardware provenance -------------------------------------------------------------


@pytest.mark.parametrize("precision", [p for p in NumericPrecision if p != "cpu_fp64"])
def test_each_accelerator_precision_is_accepted_by_value(precision):
    assert make_hardware(numeric_precision=precision.value).numeric_precision is precision


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"gpu_class": ""}, "invalid_text"),
        ({"gpu_class": " gpu-a"}, "invalid_text"),
        ({"driver_version": ""}, "invalid_text"),
        ({"driver_version": None}, "invalid_text"),
        ({"numeric_precision": "fp12"}, "invalid_choice"),
        ({"container_digest": "a" * 64}, "invalid_digest"),
        ({"container_digest": "sha256:" + "A" * 64}, "invalid_digest"),
        ({"container_digest": "sha256:" + "a" * 63}, "invalid_digest"),
        ({"container_digest": "sha256:" + "a" * 64 + "\n"}, "invalid_digest"),
        ({"container_digest": "sha512:" + "a" * 64}, "invalid_digest"),
        ({"container_digest": "image:latest"}, "invalid_digest"),
        ({"simulator_digest": "simulator"}, "invalid_digest"),
        ({"accelerator_count": -1}, "invalid_integer"),
        ({"accelerator_count": True}, "invalid_integer"),
        ({"accelerator_count": 0}, "inconsistent_hardware"),
        ({"gpu_class": NO_ACCELERATOR}, "inconsistent_hardware"),
        ({"numeric_precision": "cpu_fp64"}, "inconsistent_hardware"),
    ],
    ids=str,
)
def test_malformed_hardware_provenance_is_rejected(changes, code):
    with pytest.raises(ComputeProfileError) as error:
        make_hardware(**changes)
    assert error.value.code == code


def test_cpu_work_records_no_accelerator():
    hardware = make_hardware(
        gpu_class=NO_ACCELERATOR, accelerator_count=0, numeric_precision="cpu_fp64"
    )
    assert hardware.to_payload()["accelerator_count"] == 0


@pytest.mark.parametrize("precision", list(NumericPrecision))
def test_precision_must_suit_the_hardware(precision):
    cpu_only = precision == "cpu_fp64"
    gpu_only = precision in {"tf32", "bf16", "fp16", "fp8"}
    cpu = {"gpu_class": NO_ACCELERATOR, "accelerator_count": 0}
    for hardware, contradictory in (({}, cpu_only), (cpu, gpu_only)):
        if contradictory:
            with pytest.raises(ComputeProfileError) as error:
                make_hardware(numeric_precision=precision, **hardware)
            assert error.value.code == "inconsistent_hardware"
        else:
            assert make_hardware(numeric_precision=precision, **hardware)


@pytest.mark.parametrize(
    "changes",
    [
        {"gpu_class": "gpu-b"},
        {"driver_version": "570.11"},
        {"numeric_precision": "fp32"},
        {"container_digest": "sha256:" + "b" * 64},
        {"accelerator_count": 3},
        {"compile_cache_policy": "cold"},
        {"simulator_digest": "f" * 64},
        {"host_id": "host-1"},
    ],
    ids=str,
)
def test_provenance_digest_is_canonical_and_covers_every_field(changes):
    digest = make_hardware().provenance_digest()
    assert digest == make_hardware(numeric_precision="bf16").provenance_digest()
    assert len(digest) == 64
    assert make_hardware(**changes).provenance_digest() != digest


# --- Placement -----------------------------------------------------------------------


def test_supported_request_is_placed():
    decision = place(gpus=2)
    decision.raise_for_refusal()
    assert decision.accepted and decision.missing_capabilities == ()


@pytest.mark.parametrize(
    "reported",
    [
        frozenset(),
        frozenset({"cuda"}),
        frozenset({"CUDA"}),
        frozenset({"gpu-memory", "gpu-memory:48gb"}),
    ],
)
def test_unreported_capability_is_refused_and_named(reported):
    decision = place(provider=make_provider(reported_capabilities=reported))
    assert decision.reason_codes == ("capability_not_reported",)
    expected = make_profile().required_capabilities - reported
    assert decision.missing_capabilities == tuple(sorted(expected))


@pytest.mark.parametrize(
    ("gpu_class", "codes"),
    [
        ("gpu-b", ("gpu_class_not_reported",)),
        ("gpu-c", ("gpu_class_not_allowed",)),
        ("gpu-z", ("gpu_class_not_allowed", "gpu_class_not_reported")),
    ],
)
def test_gpu_class_needs_both_profile_and_provider_support(gpu_class, codes):
    assert place(gpu_class=gpu_class).reason_codes == codes


@pytest.mark.parametrize(
    ("gpus", "codes"),
    [
        (0, ("gpu_count_not_allowed",)),
        (1, ()),
        (2, ()),
        (3, ("gpu_count_not_supported",)),
        (4, ("gpu_count_not_supported",)),
        (5, ("gpu_count_not_allowed", "gpu_count_not_supported")),
    ],
)
def test_gpu_count_needs_both_profile_and_host_support(gpus, codes):
    assert place(gpus=gpus).reason_codes == codes


def without_approval(profile):
    """Rebuild a profile while leaving the approval flag at its default."""
    values = {item.name: getattr(profile, item.name) for item in fields(profile)}
    del values["operator_approved"]
    return ComputeProfile(**values)


@pytest.mark.parametrize("deny", [without_approval, lambda p: replace(p, operator_approved=False)])
def test_profile_without_explicit_approval_cannot_be_used(deny):
    draft, external = deny(make_profile()), deny(make_external_profile())
    assert draft.operator_approved is external.operator_approved is False
    decision = place(draft)
    assert decision.reason_codes == ("profile_not_approved",)
    receipt = make_receipt(profile_digest=external.profile_digest())
    for use in (
        decision.raise_for_refusal,
        lambda: reserve_lease_budget(draft, available_budget_cents=10**9),
        lambda: validate_external_job_receipt(external, receipt),
    ):
        with pytest.raises(ComputeProfileError) as error:
            use()
        assert error.value.code == "profile_not_approved"


def test_all_placement_refusals_are_reported_together():
    provider = make_provider(reported_capabilities=frozenset(), supports_dedicated=False)
    with pytest.raises(ComputeProfileError) as error:
        place(provider=provider, gpu_class="gpu-z", gpus=9).raise_for_refusal()
    assert set(error.value.reason_codes) == {
        "capability_not_reported",
        "gpu_class_not_allowed",
        "gpu_class_not_reported",
        "gpu_count_not_allowed",
        "gpu_count_not_supported",
        "dedicated_not_supported",
    }


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("low_latency", [False, True])
@pytest.mark.parametrize("topology", [COLOCATED, LEASE])
def test_interruptible_capacity_needs_acceptance_only_for_low_latency(
    topology, low_latency, allowed
):
    profile = make_profile(
        topology=topology, requires_low_latency=low_latency, allow_interruptible=allowed
    )
    refused = (topology is LEASE or low_latency) and not allowed
    expected = ("interruptible_not_accepted",) if refused else ()
    assert place(profile, interruptible=True).reason_codes == expected
    assert place(profile, interruptible=False).accepted


@pytest.mark.parametrize("kind", [ProfileKind.BATCH_GPU, ProfileKind.XLA_BATCH])
def test_batch_kinds_may_use_interruptible_capacity(kind):
    assert place(make_profile(kind=kind), interruptible=True).accepted


@pytest.mark.parametrize(
    ("interruptible", "missing", "code"),
    [
        (True, "supports_interruptible", "interruptible_not_supported"),
        (False, "supports_dedicated", "dedicated_not_supported"),
    ],
)
def test_requested_capacity_type_must_be_reported(interruptible, missing, code):
    provider = make_provider(**{missing: False})
    assert place(provider=provider, interruptible=interruptible).reason_codes == (code,)
    assert place(provider=provider, interruptible=not interruptible).accepted


# --- Budget reservation --------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "rate", "cents"),
    [
        (1, 1, 1),
        (1, 3600, 1),
        (1, 3601, 2),
        (3599, 100, 100),
        (3600, 100, 100),
        (3601, 100, 101),
        (3599, 3600, 3599),
        (3601, 3600, 3601),
        (5400, 25, 38),
        (7200, 250, 500),
        (86400, 0, 0),
        # Binary floating point cannot represent this product exactly.
        (3601, 10**18 + 1, 1_000_277_777_777_777_779),
    ],
)
def test_reservation_rounds_the_full_lifetime_up_to_a_cent(seconds, rate, cents):
    profile = make_profile(max_lifetime_seconds=seconds, rate_cents_per_hour=rate)
    reservation = reserve_lease_budget(profile, available_budget_cents=cents)
    assert reservation.reserved_cents == cents
    assert reservation.profile_digest == profile.profile_digest()
    if cents:
        with pytest.raises(ComputeProfileError) as error:
            reserve_lease_budget(profile, available_budget_cents=cents - 1)
        assert error.value.code == "insufficient_budget"


def test_reservation_matches_exact_rational_ceiling():
    rng = random.Random(17)
    for _ in range(500):
        seconds, rate = rng.randint(1, 10**6), rng.randint(0, 10**6)
        expected = ceil(Fraction(seconds * rate, 3600))
        assert make_reservation(seconds, rate).reserved_cents == expected


def test_reservation_cannot_be_forged_below_the_maximum_cost():
    reservation = make_reservation()
    with pytest.raises(ComputeProfileError) as error:
        replace(reservation, reserved_cents=reservation.reserved_cents - 1)
    assert error.value.code == "reservation_mismatch"
    assert isinstance(reservation, LeaseBudgetReservation)


@pytest.mark.parametrize("budget", [-1, True, 500.0])
def test_available_budget_must_be_whole_cents(budget):
    with pytest.raises(ComputeProfileError) as error:
        reserve_lease_budget(make_profile(), available_budget_cents=budget)
    assert error.value.code == "invalid_integer"


# --- Settlement ----------------------------------------------------------------------


def test_full_completion_refunds_unused_time():
    result = settle()
    assert result.status is SettlementStatus.COMPLETED
    assert (result.reserved_cents, result.billed_cents, result.refund_cents) == (500, 250, 250)
    assert (result.incomplete_episodes, result.lost_episodes, result.overrun_seconds) == (0, 0, 0)


def test_partial_loss_separates_lost_from_never_started_episodes():
    result = settle(completed_episodes=4, lost_episodes=2, service_lost=True)
    assert result.status is SettlementStatus.PARTIAL_LOSS
    assert result.service_lost
    assert (result.completed_episodes, result.incomplete_episodes, result.lost_episodes) == (
        4,
        6,
        2,
    )
    assert (result.billed_cents, result.refund_cents) == (250, 250)


@pytest.mark.parametrize(("active", "billed"), [(0, 0), (1, 1), (3600, 250)])
def test_no_progress_still_bills_lease_time(active, billed):
    result = settle(
        billable_lease_seconds=active, completed_episodes=0, lost_episodes=1, service_lost=True
    )
    assert result.status is SettlementStatus.ABORTED_NO_PROGRESS
    assert (result.billed_cents, result.refund_cents) == (billed, 500 - billed)


@pytest.mark.parametrize("completed", [0, 10])
def test_negative_lease_time_is_refused(completed):
    with pytest.raises(ValueError, match="invalid_integer"):
        settle(billable_lease_seconds=-1, completed_episodes=completed)


@pytest.mark.parametrize("completed", [1, 10])
def test_episodes_cannot_complete_in_a_zero_second_lease(completed):
    with pytest.raises(ComputeProfileError) as error:
        settle(billable_lease_seconds=0, completed_episodes=completed)
    assert error.value.code == "completed_without_lease_time"


def test_lost_episodes_need_a_lost_service_but_unfinished_ones_do_not():
    with pytest.raises(ComputeProfileError) as error:
        settle(completed_episodes=4, lost_episodes=1, service_lost=False)
    assert error.value.code == "lost_episodes_without_service_loss"
    expired = settle(completed_episodes=4, lost_episodes=0, service_lost=False)
    assert expired.status is SettlementStatus.PARTIAL_LOSS


def test_service_lost_after_all_work_is_complete_but_remains_visible():
    result = settle(service_lost=True)
    assert result.status is SettlementStatus.COMPLETED
    assert result.service_lost


@pytest.mark.parametrize(("active", "overrun"), [(7199, 0), (7200, 0), (7201, 1), (9000, 1800)])
def test_overrun_is_reported_and_not_billed(active, overrun):
    result = settle(billable_lease_seconds=active)
    assert result.overrun_seconds == overrun
    assert result.billable_lease_seconds == active
    assert result.billed_seconds == min(active, 7200)
    assert (result.billed_cents, result.refund_cents) == (500, 0)


def test_settlement_conserves_money_and_episodes():
    rng = random.Random(23)
    for _ in range(500):
        reservation = make_reservation(rng.randint(1, 10**5), rng.randint(0, 10**5))
        planned = rng.randint(1, 50)
        completed = rng.randint(0, planned)
        lost = rng.randint(0, planned - completed)
        active = rng.randint(1, 2 * reservation.max_lifetime_seconds)
        result = settle(
            reservation,
            billable_lease_seconds=active,
            completed_episodes=completed,
            total_planned_episodes=planned,
            lost_episodes=lost,
            service_lost=lost > 0,
        )
        assert result.billed_cents + result.refund_cents == reservation.reserved_cents
        assert result.billed_cents >= 0 and result.refund_cents >= 0
        assert result.completed_episodes + result.incomplete_episodes == planned
        assert result.billed_seconds + result.overrun_seconds == active


def test_settlement_and_reservation_name_the_exact_profile_terms():
    profile = make_profile()
    reservation = reserve_lease_budget(profile, available_budget_cents=500)
    result = settle(reservation)
    assert result.profile_digest == reservation.profile_digest == profile.profile_digest()
    assert (result.max_lifetime_seconds, result.rate_cents_per_hour) == (7200, 250)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"profile_id": ""}, "invalid_text"),
        ({"profile_digest": "profile"}, "invalid_digest"),
        ({"status": "finished"}, "invalid_choice"),
        ({"status": "completed"}, "settlement_status_mismatch"),
        ({"status": "aborted_no_progress"}, "settlement_status_mismatch"),
        ({"service_lost": 1}, "invalid_boolean"),
        ({"service_lost": None}, "invalid_boolean"),
        ({"service_lost": False}, "lost_episodes_without_service_loss"),
        ({"billable_lease_seconds": -1}, "invalid_integer"),
        ({"billable_lease_seconds": 3600.0}, "invalid_integer"),
        ({"billable_lease_seconds": True}, "invalid_integer"),
        ({"billable_lease_seconds": 3601}, "billing_mismatch"),
        ({"billable_lease_seconds": 0}, "billing_mismatch"),
        ({"billed_seconds": 3599}, "billing_mismatch"),
        ({"overrun_seconds": 1}, "billing_mismatch"),
        ({"billed_cents": 251, "refund_cents": 249}, "billing_mismatch"),
        ({"rate_cents_per_hour": 251}, "reservation_mismatch"),
        ({"max_lifetime_seconds": 7300}, "reservation_mismatch"),
        ({"max_lifetime_seconds": 0}, "invalid_integer"),
        (
            {
                "billable_lease_seconds": 0,
                "billed_seconds": 0,
                "billed_cents": 0,
                "refund_cents": 500,
            },
            "completed_without_lease_time",
        ),
        (
            {
                "total_planned_episodes": 0,
                "completed_episodes": 0,
                "incomplete_episodes": 0,
                "lost_episodes": 0,
            },
            "invalid_integer",
        ),
    ],
    ids=str,
)
def test_settlement_cannot_be_constructed_with_contradictory_facts(changes, code):
    result = settle(completed_episodes=4, lost_episodes=2, service_lost=True)
    with pytest.raises(ComputeProfileError) as error:
        replace(result, **changes)
    assert error.value.code == code


def test_settlement_status_accepts_its_text_value():
    assert replace(settle(), status="completed").status is SettlementStatus.COMPLETED


def test_settlement_type_rejects_unbalanced_values():
    result = settle(completed_episodes=4, lost_episodes=2, service_lost=True)
    assert isinstance(result, LeaseSettlement)
    for changes, code in (
        ({"refund_cents": 251}, "settlement_not_conserved"),
        ({"billed_cents": 249}, "settlement_not_conserved"),
        ({"billed_cents": 501, "refund_cents": -1}, "invalid_integer"),
        ({"completed_episodes": 5}, "episode_count_mismatch"),
        ({"lost_episodes": 7}, "episode_count_mismatch"),
    ):
        with pytest.raises(ComputeProfileError) as error:
            replace(result, **changes)
        assert error.value.code == code


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"lost_episodes": 1}, "episode_count_mismatch"),
        ({"completed_episodes": 11}, "episode_count_mismatch"),
        ({"completed_episodes": -1}, "invalid_integer"),
        ({"total_planned_episodes": 0, "completed_episodes": 0}, "invalid_integer"),
        ({"billable_lease_seconds": 1.5}, "invalid_integer"),
        ({"service_lost": 1}, "invalid_boolean"),
    ],
    ids=str,
)
def test_inconsistent_settlement_input_is_rejected(changes, code):
    with pytest.raises(ComputeProfileError) as error:
        settle(**changes)
    assert error.value.code == code


# --- External jobs -------------------------------------------------------------------


def test_external_job_cannot_be_placed_or_leased():
    profile = make_external_profile()
    assert place(profile).reason_codes == ("external_job_not_placeable",)
    with pytest.raises(ComputeProfileError) as error:
        reserve_lease_budget(profile, available_budget_cents=10**9)
    assert error.value.code == "external_job_not_leasable"


def test_external_receipt_records_the_approved_job():
    receipt = make_receipt()
    validate_external_job_receipt(make_external_profile(), receipt)
    assert receipt.topology is EXTERNAL
    assert receipt.approved_input_digest == "b" * 64
    assert receipt.spend_limit_cents == 1000
    assert receipt.checkpoint_digests == ("c" * 64, "d" * 64)
    assert receipt.final_receipt_digest == "e" * 64


@pytest.mark.parametrize(("spend", "exceeded"), [(999, False), (1000, False), (1001, True)])
def test_overspend_is_recorded_and_flagged(spend, exceeded):
    receipt = make_receipt(actual_spend_cents=spend)
    validate_external_job_receipt(make_external_profile(), receipt)
    assert receipt.spend_limit_exceeded is exceeded
    assert receipt.actual_spend_cents == spend


@pytest.mark.parametrize("kind", [kind for kind in ProfileKind if kind not in EXTERNAL_JOB_KINDS])
def test_local_kinds_cannot_claim_an_external_receipt(kind):
    with pytest.raises(ComputeProfileError) as error:
        make_receipt(kind=kind)
    assert error.value.code == "not_an_external_job"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"approved_input_digest": "input"}, "invalid_digest"),
        ({"external_request_digest": None}, "invalid_digest"),
        ({"profile_digest": "profile"}, "invalid_digest"),
        ({"final_receipt_digest": None}, "invalid_digest"),
        ({"checkpoint_digests": ("c" * 64, "bad")}, "invalid_digest"),
        ({"checkpoint_digests": ["c" * 64]}, "invalid_type"),
        ({"spend_limit_cents": -1}, "invalid_integer"),
        ({"actual_spend_cents": 1.5}, "invalid_integer"),
        ({"external_job_id": ""}, "invalid_text"),
        ({"hardware_provenance": None}, "invalid_type"),
    ],
    ids=str,
)
def test_malformed_external_receipt_is_rejected(changes, code):
    with pytest.raises(ComputeProfileError) as error:
        make_receipt(**changes)
    assert error.value.code == code


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"profile_id": "profile-2"}, "profile_mismatch"),
        ({"profile_digest": "f" * 64}, "profile_digest_mismatch"),
        ({"kind": ProfileKind.CPU_HPC}, "profile_mismatch"),
        ({"hardware_provenance": make_hardware(gpu_class="gpu-c")}, "gpu_class_not_allowed"),
        ({"hardware_provenance": make_hardware(accelerator_count=5)}, "gpu_count_not_allowed"),
        (
            {
                "hardware_provenance": make_hardware(
                    gpu_class=NO_ACCELERATOR, accelerator_count=0, numeric_precision="fp64"
                )
            },
            "gpu_count_not_allowed",
        ),
    ],
)
def test_external_receipt_must_match_its_profile(changes, code):
    with pytest.raises(ComputeProfileError) as error:
        validate_external_job_receipt(make_external_profile(), make_receipt(**changes))
    assert error.value.code == code


@pytest.mark.parametrize(
    "changes",
    [
        {"profile_id": "profile-2"},
        {"profile_digest": "f" * 64},
        {"kind": "cpu_hpc"},
        {"approved_input_digest": "f" * 64},
        {"external_request_digest": "f" * 64},
        {"spend_limit_cents": 1001},
        {"external_job_id": "job-2"},
        {"checkpoint_digests": ("d" * 64, "c" * 64)},
        {"final_receipt_digest": "f" * 64},
        {"actual_spend_cents": 901},
        {"hardware_provenance": make_hardware(host_id="host-1")},
    ],
    ids=lambda changes: next(iter(changes)),
)
def test_receipt_digest_is_stable_and_covers_every_field(changes):
    assert make_receipt().receipt_digest() == make_receipt().receipt_digest()
    assert make_receipt(**changes).receipt_digest() != make_receipt().receipt_digest()


# --- Canonical form ------------------------------------------------------------------


def test_golden_digests():
    """Pinned values: a change here changes the identity of every profile and receipt."""
    assert make_profile().profile_digest() == (
        "8dfba6e9f2cdf47c862c5d33568442fdf91e8c9e7b2f5579186cede8b52a15ab"
    )
    assert make_hardware().provenance_digest() == (
        "9cfa9e81da152bf1e7708909af5c26989cc54be1566692528f4f4d6daa2bb1db"
    )
    assert make_receipt().receipt_digest() == (
        "5d6c88816bf573c059b26f6d8262c97c44bca5a33360d36f762bf4ac0a97a5c3"
    )


def test_profile_digest_ignores_the_order_of_its_sets():
    names = sorted(make_profile().required_capabilities)
    digests = {
        make_profile(required_capabilities=frozenset(order)).profile_digest()
        for order in (names, names[::-1])
    }
    assert digests == {make_profile().profile_digest()}


def test_a_value_json_cannot_write_raises_a_typed_error():
    huge = 10**5000
    for build in (
        lambda: make_profile(rate_cents_per_hour=huge).profile_digest(),
        lambda: make_hardware(accelerator_count=huge).provenance_digest(),
        lambda: make_receipt(actual_spend_cents=huge).receipt_digest(),
    ):
        with pytest.raises(ComputeProfileError) as error:
            build()
        assert error.value.code == "invalid_canonical_value"


def test_profiles_define_no_table():
    from tessera_control import compute_profiles

    source = Path(compute_profiles.__file__).read_text()
    assert "sqlite3" not in source
    assert "CREATE TABLE" not in source
