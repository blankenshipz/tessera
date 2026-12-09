"""The declared vCPU count reaches the Salad container, and its real CPU quota can be checked.

A profile with ``require_declared_vcpus`` puts ``TESSERA_DECLARED_VCPUS=<its vCPUs>`` into the
reviewed workload environment (and so into the container group's create body) when the stage did
not declare it; a different declared count is refused. With ``verify_cpu_quota`` it also sets the
reviewed runtime's quota check switch, and only an image the operator declared with
``cpu_quota_check`` may run. The runtime reads the container's cgroup CPU quota before it fetches,
claims or runs anything and fails early with a closed reason when the quota is unreadable or not
the declared count. The cgroup here is a fake directory; no Salad call is made.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from test_salad_campaign_profiles import IMAGE, contract_data, profile_data
from test_salad_http import ID, MARKER, Factory, group
from test_salad_machine_size import RATE, derive

from tessera_control.salad_campaign_profiles import (
    CPU_QUOTA_CHECK,
    DECLARED_VCPUS_ENV,
    VERIFY_CPU_QUOTA_ENV,
    SaladCampaignProfile,
    cpu_quota_image_refusal,
    platform_vcpu_env,
    vcpu_declaration_refusal,
    with_platform_vcpu_env,
)
from tessera_control.salad_http import SaladHTTPTransport
from tessera_control.salad_secrets import SecretBuffer
from tessera_control.salad_workload_contract import WorkloadContractV1

DIGEST = "sha256:" + "1" * 64


def contract(**over):
    return WorkloadContractV1.model_validate(contract_data(**over))


def cpu_profile(**over):
    data = profile_data(cpu_rate=RATE, cpu_millicores=8000, memory_mb=16384, **over)
    data.pop("gpu_class")
    return SaladCampaignProfile.model_validate(data)


# -- the create body always carries the profile's vCPUs -----------------------------------------


def created_body(selection):
    data = group()
    data["container"]["resources"] = dict(
        cpu=selection.resources.cpu_millicores // 1000,
        memory=selection.resources.memory_mb,
        storage_amount=selection.resources.disk_mb * 1024 * 1024,
        gpu_classes=[],
    )
    data["container"]["environment_variables"] = dict(selection.salad.execution.env)
    data["container"]["command"] = [
        selection.salad.execution.command,
        *selection.salad.execution.argv,
    ]
    data["container"]["image"] = selection.manifests.image
    factory = Factory((201, data))
    with SecretBuffer(bytearray(MARKER)) as secret:
        SaladHTTPTransport(selection, connection_factory=factory).send(
            "create_stopped", selection, None, secret
        )
    return json.loads(factory.calls[0][2])


def test_the_create_body_carries_the_profile_cpu_and_the_injected_declaration():
    profile = cpu_profile(require_declared_vcpus=True)
    chosen = derive(profile, contract())
    body = created_body(chosen)
    assert body["container"]["resources"]["cpu"] == 8
    assert body["container"]["resources"]["memory"] == 16384
    assert body["container"]["environment_variables"][DECLARED_VCPUS_ENV] == "8"
    assert chosen.salad.execution.workload.env[DECLARED_VCPUS_ENV] == "8"
    assert ID  # the fixture's provider id is unused for a create


def test_without_the_opt_in_nothing_is_added():
    profile = cpu_profile()
    assert platform_vcpu_env(profile) == {}
    plain = contract()
    assert with_platform_vcpu_env(profile, plain) is plain
    assert DECLARED_VCPUS_ENV not in derive(profile, plain).salad.execution.env


def test_injection_equals_declaring_it_and_rederiving_is_identical():
    profile = cpu_profile(require_declared_vcpus=True)
    injected = derive(profile, contract())
    declared = derive(profile, contract(env={"OMP_NUM_THREADS": "4", DECLARED_VCPUS_ENV: "8"}))
    assert injected.model_dump(mode="json") == declared.model_dump(mode="json")
    # The executor re-derives from the proposed route's own contract: same bytes.
    again = derive(profile, injected.salad.execution.workload)
    assert again.model_dump(mode="json") == injected.model_dump(mode="json")


def test_a_different_declared_count_is_still_refused():
    profile = cpu_profile(require_declared_vcpus=True)
    with pytest.raises(ValueError, match="has 8 vCPUs"):
        derive(profile, contract(env={DECLARED_VCPUS_ENV: "2"}))


def test_a_full_environment_has_no_room_and_is_refused():
    profile = cpu_profile(require_declared_vcpus=True)
    full = contract(env={f"VAR_{i}": "1" for i in range(32)})
    assert "no room" in vcpu_declaration_refusal(profile, full)


# -- the runtime quota check switch ----------------------------------------------------------------


def quota_profile(**over):
    values = dict(
        require_declared_vcpus=True,
        verify_cpu_quota=True,
        image_capabilities={DIGEST: [CPU_QUOTA_CHECK]},
    )
    return cpu_profile(**(values | over))


def test_verify_cpu_quota_needs_the_declaration_rule():
    with pytest.raises(ValidationError, match="needs require_declared_vcpus"):
        cpu_profile(verify_cpu_quota=True)
    assert "verify_cpu_quota" not in cpu_profile().model_dump(mode="json")


def test_verify_cpu_quota_sets_the_switch_and_needs_a_declared_image():
    profile = quota_profile()
    assert platform_vcpu_env(profile) == {DECLARED_VCPUS_ENV: "8", VERIFY_CPU_QUOTA_ENV: "1"}
    chosen = derive(profile, contract())
    assert chosen.salad.execution.env[VERIFY_CPU_QUOTA_ENV] == "1"
    assert cpu_quota_image_refusal(profile, IMAGE) is None
    undeclared = quota_profile(image_capabilities={})
    assert "cpu_quota_check" in cpu_quota_image_refusal(undeclared, IMAGE)
    with pytest.raises(ValueError, match="cpu_quota_check"):
        derive(undeclared, contract())
    with pytest.raises(ValueError, match="may not change"):
        derive(profile, contract(env={VERIFY_CPU_QUOTA_ENV: "0"}))


# -- the runtime's check against a fake cgroup -----------------------------------------------


@pytest.fixture
def rt():
    pytest.importorskip("cryptography")
    from test_gpu_runtime_v1 import rt as runtime

    return runtime


def v2(tmp_path, text):
    (tmp_path / "cpu.max").write_text(text)
    return str(tmp_path)


def v1(tmp_path, quota, period, folder="cpu"):
    base = tmp_path / folder
    base.mkdir()
    (base / "cpu.cfs_quota_us").write_text(quota)
    (base / "cpu.cfs_period_us").write_text(period)
    return str(tmp_path)


ON = {VERIFY_CPU_QUOTA_ENV: "1", DECLARED_VCPUS_ENV: "8"}


def test_switch_off_checks_nothing(rt, tmp_path):
    assert rt.check_cpu_quota({}, str(tmp_path)) is None
    assert rt.check_cpu_quota({DECLARED_VCPUS_ENV: "8"}, str(tmp_path)) is None
    assert rt.check_cpu_quota({VERIFY_CPU_QUOTA_ENV: "0", **{DECLARED_VCPUS_ENV: "8"}}) is None


def test_a_matching_quota_passes(rt, tmp_path):
    assert rt.check_cpu_quota(ON, v2(tmp_path, "800000 100000\n")) == 8


def test_a_matching_cgroup_v1_quota_passes(rt, tmp_path):
    assert rt.check_cpu_quota(ON, v1(tmp_path, "400000\n", "50000\n", "cpu,cpuacct")) == 8


@pytest.mark.parametrize(
    "text", ["200000 100000", "850000 100000", "800000 200000", "1600000 100000"]
)
def test_a_different_quota_fails_early(rt, tmp_path, text):
    with pytest.raises(rt.Failure) as caught:
        rt.check_cpu_quota(ON, v2(tmp_path, text))
    assert caught.value.code == "cpu_quota_mismatch"


@pytest.mark.parametrize("text", ["max 100000", "", "garbage", "0 100000", "-1 100000", "1 2 3"])
def test_no_limit_or_a_malformed_one_is_unreadable(rt, tmp_path, text):
    with pytest.raises(rt.Failure) as caught:
        rt.check_cpu_quota(ON, v2(tmp_path, text))
    assert caught.value.code == "cpu_quota_unreadable"


def test_a_missing_cgroup_is_unreadable(rt, tmp_path):
    with pytest.raises(rt.Failure) as caught:
        rt.check_cpu_quota(ON, str(tmp_path / "absent"))
    assert caught.value.code == "cpu_quota_unreadable"
    with pytest.raises(rt.Failure) as caught:
        rt.check_cpu_quota(ON, v1(tmp_path, "-1", "100000"))
    assert caught.value.code == "cpu_quota_unreadable"


@pytest.mark.parametrize("declared", ["", "0", "08", "eight", "2.0"])
def test_a_malformed_declaration_fails(rt, tmp_path, declared):
    env = {VERIFY_CPU_QUOTA_ENV: "1", DECLARED_VCPUS_ENV: declared}
    with pytest.raises(rt.Failure) as caught:
        rt.check_cpu_quota(env, v2(tmp_path, "800000 100000"))
    assert caught.value.code == "cpu_quota_declaration"


def test_the_run_stops_before_any_fetch_or_claim_with_a_closed_status_line(
    rt, tmp_path, monkeypatch, capsys
):
    from test_gpu_runtime_failure_custody import OUTPUTS, main_argv

    for key, value in ON.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(rt, "CGROUP_ROOT", v2(tmp_path, "200000 100000"))
    monkeypatch.setattr(rt, "WORK_ROOT", str(tmp_path / "work"))

    def no_network(*args, **kwargs):
        raise AssertionError("nothing may be fetched or claimed")

    monkeypatch.setattr(rt, "HTTPSCustody", no_network)
    monkeypatch.setattr(rt, "fetch_all", no_network)
    assert rt.main(main_argv(OUTPUTS)) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert lines[-1] == {
        "schema": rt.STATUS_SCHEMA,
        "status": "failed",
        "reason": "cpu_quota_mismatch",
    }
