"""Bigger Salad machines chosen by profile: GPU priority, declared vCPUs and receipt resources.

A stage picks an operator profile by name (the operator file stays the allow-list). These tests
cover what a bigger or GPU profile adds: an opt-in ``batch`` priority that is reviewed with the
route, sent, checked on readback and priced at its own published rate (absent keeps today's
``high`` and every digest); an opt-in rule that the stage's declared vCPU count equals the
container's CPU count; and the receipt section naming the machine each attempt asked for.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_salad_campaign_profiles import DATA, IMAGE, OPERATION, contract_data, profile_data
from test_salad_http import GPU, ID, MARKER, Factory, gpu_class, group, selection

from tessera_control.remote_execution_models import ExecutionSelection
from tessera_control.salad_attempt_resources import CPU_PRIORITY, attempt_resources
from tessera_control.salad_campaign_profiles import (
    DECLARED_VCPUS_ENV,
    SaladCampaignProfile,
    SaladCampaignProfiles,
    declared_vcpus,
    derive_selection,
    vcpu_declaration_refusal,
)
from tessera_control.salad_http import SaladHTTPTransport
from tessera_control.salad_secrets import SecretBuffer
from tessera_control.salad_workload_contract import WorkloadContractV1

RATE = {"vcpu_hour_usd": "0.005", "memory_gb_hour_usd": "0.001"}
EXAMPLE = Path(__file__).parents[1] / "docs/examples/salad-machine-profiles.example.json"


def derive(profile, contract=None):
    return derive_selection(
        profile,
        contract or WorkloadContractV1.model_validate(contract_data()),
        operation_id=OPERATION,
        epoch=1,
        snapshot_digest=DATA,
        image=IMAGE,
        max_cost_cents=100,
        plan_max_seconds=600,
    )


def cpu_profile(**over):
    data = profile_data(cpu_rate=RATE, cpu_millicores=16000, memory_mb=32768, **over)
    data.pop("gpu_class")
    return SaladCampaignProfile.model_validate(data)


# -- priority -------------------------------------------------------------------------------


def test_profile_without_priority_keeps_its_serialized_shape_and_route_digests():
    plain = SaladCampaignProfile.model_validate(profile_data())
    high = SaladCampaignProfile.model_validate(profile_data(priority="high"))
    assert "priority" not in plain.model_dump(mode="json")
    # An explicit ``high`` serializes exactly like an absent one.
    assert high.model_dump(mode="json") == plain.model_dump(mode="json")
    assert high.salad_priority == plain.salad_priority == "high"
    batch = SaladCampaignProfile.model_validate(profile_data(priority="batch"))
    assert batch.model_dump(mode="json")["priority"] == "batch"
    assert "require_declared_vcpus" not in plain.model_dump(mode="json")
    # An explicit ``high`` is today's route exactly: same selection bytes and digests.
    assert derive(high).model_dump(mode="json") == derive(plain).model_dump(mode="json")
    assert "priority" not in derive(plain).model_dump(mode="json")["salad"]


def test_batch_priority_is_reviewed_with_the_route_and_is_a_different_target():
    plain = derive(SaladCampaignProfile.model_validate(profile_data()))
    batch = derive(SaladCampaignProfile.model_validate(profile_data(priority="batch")))
    assert batch.salad.priority == "batch"
    assert batch.model_dump(mode="json")["salad"]["priority"] == "batch"
    assert batch.target_digest != plain.target_digest


def test_priority_applies_to_gpu_profiles_only():
    with pytest.raises(ValidationError, match="GPU profile only"):
        cpu_profile(priority="batch")
    with pytest.raises(ValidationError):
        SaladCampaignProfile.model_validate(profile_data(priority="medium"))


def test_selection_refuses_a_priority_on_a_cpu_route():
    raw = selection().model_dump(mode="json")
    raw["resources"] |= {"gpu_count": 0, "gpu_class": None}
    raw["salad"]["execution"]["cpu_rate"] = RATE
    raw["salad"]["priority"] = "batch"
    with pytest.raises(ValidationError, match="GPU route"):
        ExecutionSelection.model_validate(raw)


def batch_selection():
    raw = selection().model_dump(mode="json")
    raw["salad"]["priority"] = "batch"
    return ExecutionSelection.model_validate(raw)


def send(chosen, operation, *responses, provider_id=ID):
    factory = Factory(*responses)
    with SecretBuffer(bytearray(MARKER)) as secret:
        result = SaladHTTPTransport(chosen, connection_factory=factory).send(
            operation, chosen, provider_id, secret
        )
    return result, factory


def test_create_body_sends_the_reviewed_priority():
    created = group()
    created["priority"] = "batch"
    result, factory = send(batch_selection(), "create_stopped", (201, created), provider_id=None)
    assert result.status == "observed", result.reason
    assert json.loads(factory.calls[0][2])["container"]["priority"] == "batch"
    # Today's routes still send ``high``.
    result, factory = send(selection(), "create_stopped", (201, group()), provider_id=None)
    assert json.loads(factory.calls[0][2])["container"]["priority"] == "high"


@pytest.mark.parametrize("level", ["high", None, "low"])
def test_batch_readback_requires_batch(level):
    data = group()
    data["priority"] = level
    result, _ = send(batch_selection(), "read_group", (200, data))
    assert result.reason == "identity_mismatch"


def test_batch_readback_accepts_batch():
    data = group()
    data["priority"] = "batch"
    result, _ = send(batch_selection(), "read_group", (200, data))
    assert result.status == "observed", result.reason


def gpu_rate(chosen, prices):
    data = gpu_class()
    data["prices"] = prices
    factory = Factory((200, {"items": [data]}))
    with SecretBuffer(bytearray(MARKER)) as secret:
        return SaladHTTPTransport(chosen, connection_factory=factory).gpu_class(chosen, secret)


def test_published_rate_is_the_route_priority_rate():
    prices = [dict(priority="high", price="0.44"), dict(priority="batch", price="0.16")]
    assert gpu_rate(batch_selection(), prices).observation["hourly_price_usd"] == "0.16"
    assert gpu_rate(selection(), prices).observation["hourly_price_usd"] == "0.44"


def test_missing_batch_rate_fails_closed():
    result = gpu_rate(batch_selection(), [dict(priority="high", price="0.44")])
    assert result.status != "observed"
    assert result.reason == "malformed_response"


# -- declared vCPUs -------------------------------------------------------------------------


def contract(**over):
    return WorkloadContractV1.model_validate(contract_data(**over))


def test_declared_vcpus_reads_env_and_argv_tokens():
    assert declared_vcpus(contract()) == set()
    assert declared_vcpus(contract(env={DECLARED_VCPUS_ENV: "16"})) == {"16"}
    argv = ["env", f"{DECLARED_VCPUS_ENV}=8", "train", "{operation}"]
    assert declared_vcpus(contract(argv_template=argv)) == {"8"}


def test_profile_without_the_rule_checks_nothing():
    profile = cpu_profile()
    assert vcpu_declaration_refusal(profile, contract()) is None
    assert vcpu_declaration_refusal(profile, contract(env={DECLARED_VCPUS_ENV: "2"})) is None
    derive(profile, contract(env={DECLARED_VCPUS_ENV: "2"}))  # today's behaviour


def test_required_declaration_must_equal_the_container_vcpus():
    profile = cpu_profile(require_declared_vcpus=True)
    assert profile.vcpus == 16
    # A stage that declares nothing is not refused: the platform adds the profile's count.
    assert vcpu_declaration_refusal(profile, contract()) is None
    wrong = contract(env={DECLARED_VCPUS_ENV: "2"})
    assert "has 16 vCPUs" in vcpu_declaration_refusal(profile, wrong)
    both = contract(
        env={DECLARED_VCPUS_ENV: "16"},
        argv_template=["env", f"{DECLARED_VCPUS_ENV}=2", "train"],
    )
    assert vcpu_declaration_refusal(profile, both) is not None
    good = contract(env={DECLARED_VCPUS_ENV: "16"})
    assert vcpu_declaration_refusal(profile, good) is None
    chosen = derive(profile, good)
    assert chosen.resources.cpu_millicores == 16000
    # The derivation itself fails closed, so neither the runner nor the executor can build
    # a route whose declared count differs from the container's CPU count.
    with pytest.raises(ValueError, match="has 16 vCPUs"):
        derive(profile, wrong)


# -- example operator file ------------------------------------------------------------------


def test_example_operator_profiles_parse_and_cover_big_cpu_and_gpu_machines():
    document = json.loads(EXAMPLE.read_text())
    profiles = SaladCampaignProfiles.model_validate(document)
    by_name = {p.name: p for p in profiles.profiles}
    big_gpu = [p for p in profiles.profiles if p.gpu and p.salad_priority == "high"]
    assert big_gpu and all(8 <= p.vcpus <= 16 and 16384 <= p.memory_mb <= 32768 for p in big_gpu)
    assert by_name["gpu-3090-8c-16g-batch"].route_priority == "batch"
    assert by_name["cpu-2c-4g"].vcpus == 2 and by_name["cpu-2c-4g"].memory_mb == 4096
    text = EXAMPLE.read_text()
    assert "/home/" not in text and "/Users/" not in text


# -- receipt section ------------------------------------------------------------------------


def receipts_db(selection_json):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """CREATE TABLE campaign_salad_attempts (attempt_id TEXT PRIMARY KEY, route_id TEXT);
        CREATE TABLE campaign_salad_stages (campaign_id TEXT, stage_key TEXT, profile TEXT);
        CREATE TABLE campaign_stage_attempts (id TEXT, campaign_id TEXT, stage_key TEXT);
        CREATE TABLE events (cursor INTEGER PRIMARY KEY, event_type TEXT, payload_json TEXT);"""
    )
    connection.execute("INSERT INTO campaign_salad_attempts VALUES ('a1','route-1')")
    connection.execute("INSERT INTO campaign_salad_attempts VALUES ('a2', NULL)")
    connection.execute("INSERT INTO campaign_salad_stages VALUES ('c1','train','gpu-4090')")
    connection.execute("INSERT INTO campaign_stage_attempts VALUES ('a1','c1','train')")
    old = dict(selection_json, resources=dict(selection_json["resources"], memory_mb=1024))
    for payload in (old, selection_json):  # the latest state is the one read
        connection.execute(
            "INSERT INTO events (event_type, payload_json) VALUES ('remote_execution.state', ?)",
            (json.dumps({"id": "route-1", "proposal": {"selection": payload}}),),
        )
    return connection


def test_receipt_section_records_the_machine_from_the_route_selection():
    chosen = batch_selection().model_dump(mode="json")
    section = attempt_resources(receipts_db(chosen), "a1")
    assert section == {
        "profile": "gpu-4090",
        "vcpus": 2,
        "memory_mb": 2048,
        "disk_mb": 2048,
        "gpu_class": GPU,
        "gpu_count": 1,
        "priority": "batch",
    }


def test_receipt_section_names_high_and_the_cpu_rule_and_is_absent_without_a_route():
    connection = receipts_db(selection().model_dump(mode="json"))
    assert attempt_resources(connection, "a1")["priority"] == "high"
    assert attempt_resources(connection, "a2") is None
    assert attempt_resources(connection, "missing") is None
    raw = selection().model_dump(mode="json")
    raw["resources"] |= {"gpu_count": 0, "gpu_class": None}
    section = attempt_resources(receipts_db(raw), "a1")
    assert section["priority"] == CPU_PRIORITY and section["gpu_class"] is None


def test_unreadable_route_state_gives_no_section():
    connection = receipts_db(selection().model_dump(mode="json"))
    connection.execute(
        "INSERT INTO events (event_type, payload_json) VALUES ('remote_execution.state', ?)",
        (json.dumps({"id": "route-1", "proposal": None}),),
    )
    assert attempt_resources(connection, "a1") is None
