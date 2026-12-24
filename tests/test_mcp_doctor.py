"""The MCP setup doctor: exact codes for each fault, and no secret, endpoint or path in output."""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

import tessera_mcp.client as client_module
from tessera_mcp import doctor

TOKEN = "SENTINEL-TOKEN-VALUE"
ENDPOINT = "http://127.0.0.1:8765"
CHECK_IDS = ["installation", "configuration", "credential", "ca_bundle", "control_probe"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in (*doctor.REQUIRED_ENV, *doctor.OPTIONAL_ENV, "CREDENTIALS_DIRECTORY"):
        monkeypatch.delenv(name, raising=False)
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    token_file.chmod(0o600)
    monkeypatch.setenv("TESSERA_CONTROL_URL", ENDPOINT)
    monkeypatch.setenv("TESSERA_AGENT_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("TESSERA_PROJECT_ID", "project")
    monkeypatch.setenv("TESSERA_AGENT_DESTINATION", "test:destination")
    return monkeypatch


@dataclass(frozen=True)
class Scenario:
    name: str
    arrange: Callable  # (monkeypatch, tmp_path) -> None
    failing: str | None  # the failing check id
    code: str | None = None
    detail: str | None = None
    handler: Callable | None = None  # answers the probe when it is reached


def setenv(name, value):
    return lambda env, tmp_path: env.setenv(name, value)


def unset(name):
    return lambda env, tmp_path: env.delenv(name)


def content(value):
    return lambda env, tmp_path: (tmp_path / "token").write_bytes(value)


def nothing(env, tmp_path):
    pass


def group_readable(env, tmp_path):
    (tmp_path / "token").chmod(0o644)


def absent_token(env, tmp_path):
    env.setenv("TESSERA_AGENT_TOKEN_FILE", str(tmp_path / "absent"))


def symlinked_token(env, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "token")
    env.setenv("TESSERA_AGENT_TOKEN_FILE", str(link))


def fifo_token(env, tmp_path):
    os.mkfifo(tmp_path / "fifo", 0o600)
    env.setenv("TESSERA_AGENT_TOKEN_FILE", str(tmp_path / "fifo"))


def directory_token(env, tmp_path):
    env.setenv("TESSERA_AGENT_TOKEN_FILE", str(tmp_path))


def missing_sdk(env, tmp_path):
    env.setattr(doctor, "find_spec", lambda name: None)


def absent_ca(env, tmp_path):
    env.setenv("TESSERA_CONTROL_CA_FILE", str(tmp_path / "absent.pem"))


def invalid_ca(env, tmp_path):
    path = tmp_path / "ca.pem"
    path.write_text("not a certificate")
    env.setenv("TESSERA_CONTROL_CA_FILE", str(path))


def fifo_ca(env, tmp_path):
    os.mkfifo(tmp_path / "ca-fifo", 0o600)
    env.setenv("TESSERA_CONTROL_CA_FILE", str(tmp_path / "ca-fifo"))


def symlinked_fifo_ca(env, tmp_path):
    fifo_ca(env, tmp_path)
    (tmp_path / "ca-link").symlink_to(tmp_path / "ca-fifo")
    env.setenv("TESSERA_CONTROL_CA_FILE", str(tmp_path / "ca-link"))


def answer(status, body):
    return lambda request: httpx.Response(status, json=body)


def refuse_connection(request):
    raise httpx.ConnectError(f"no route to {request.url}", request=request)


def fail_unexpectedly(request):
    raise RuntimeError(f"unexpected {request.url} {request.headers['authorization']}")


URL = "TESSERA_CONTROL_URL"
DESTINATION = "TESSERA_AGENT_DESTINATION"
OTHER_PROJECT = "SENTINEL-OTHER-PROJECT"
SCOPES = {"actions": ["campaign:read", "budget:read"]}

CONFIG_FAULTS = [
    *(
        Scenario(f"unset-{name}", unset(name), "configuration", "MCP-CFG-001", f"unset: {name}")
        for name in doctor.REQUIRED_ENV
    ),
    Scenario("url-path", setenv(URL, ENDPOINT + "/path"), "configuration", "MCP-CFG-002"),
    Scenario(
        "url-userinfo",
        setenv(URL, f"https://user:{TOKEN}@example.org"),
        "configuration",
        "MCP-CFG-002",
    ),
    Scenario("url-unparsable", setenv(URL, "http://[::1"), "configuration", "MCP-CFG-002"),
    Scenario("remote-http", setenv(URL, "http://example.org"), "configuration", "MCP-CFG-003"),
    Scenario("no-project", setenv("TESSERA_PROJECT_ID", ""), "configuration", "MCP-CFG-004"),
    Scenario("line-break", setenv(DESTINATION, "test:\nx"), "configuration", "MCP-CFG-005"),
]
CREDENTIAL_FAULTS = [
    Scenario(
        "group-readable",
        group_readable,
        "credential",
        "MCP-CRED-001",
        "is accessible by group or others",
    ),
    Scenario(
        "too-large", content(b"x" * 8193), "credential", "MCP-CRED-001", "is larger than 8192 bytes"
    ),
    Scenario("absent", absent_token, "credential", "MCP-CRED-002", "does not exist"),
    Scenario("symlink", symlinked_token, "credential", "MCP-CRED-002", "is a symbolic link"),
    # Opening a FIFO without a writer would block, so these return only if the path is not opened.
    Scenario("fifo", fifo_token, "credential", "MCP-CRED-001", "is not a regular file"),
    Scenario("directory", directory_token, "credential", "MCP-CRED-001", "is not a regular file"),
    Scenario("empty", content(b""), "credential", "MCP-CRED-003"),
    Scenario("two-words", content(b"two words"), "credential", "MCP-CRED-003"),
    Scenario("not-text", content(b"\xff\xfe\xff"), "credential", "MCP-CRED-003"),
]
CA_FAULTS = [
    Scenario("ca-absent", absent_ca, "ca_bundle", "MCP-CFG-006"),
    Scenario("ca-invalid", invalid_ca, "ca_bundle", "MCP-CFG-006"),
    Scenario("ca-fifo", fifo_ca, "ca_bundle", "MCP-CFG-006", "is not a regular file"),
    Scenario(
        "ca-fifo-link", symlinked_fifo_ca, "ca_bundle", "MCP-CFG-006", "is not a regular file"
    ),
]
PROBE_FAULTS = [
    Scenario(
        "denied",
        nothing,
        "control_probe",
        "MCP-NET-002",
        "HTTP 401",
        answer(401, {"detail": f"{TOKEN} {ENDPOINT}"}),
    ),
    Scenario("unreachable", nothing, "control_probe", "MCP-NET-001", None, refuse_connection),
    Scenario("unexpected", nothing, "control_probe", "MCP-NET-001", None, fail_unexpectedly),
    Scenario(
        "malformed", nothing, "control_probe", "MCP-NET-001", None, answer(200, {"actions": "x"})
    ),
    Scenario(
        "other-project",
        nothing,
        "control_probe",
        "MCP-NET-003",
        None,
        answer(200, {**SCOPES, "project_id": OTHER_PROJECT}),
    ),
    Scenario("redirect", nothing, "control_probe", "MCP-NET-002", "HTTP 302", answer(302, {})),
    Scenario("not-object", nothing, "control_probe", "MCP-NET-001", None, answer(200, ["x"])),
    Scenario(
        "unprintable-scope",
        nothing,
        "control_probe",
        "MCP-NET-001",
        None,
        answer(200, {"actions": [f"{ENDPOINT}\n{TOKEN}"]}),
    ),
]
HEALTHY = Scenario("healthy", nothing, None, handler=answer(200, SCOPES))
SDK_FAULTS = [Scenario("no-sdk", missing_sdk, "installation", "MCP-CFG-007")]
SETUP_FAULTS = SDK_FAULTS + CONFIG_FAULTS + CREDENTIAL_FAULTS + CA_FAULTS


def named(scenarios):
    return pytest.mark.parametrize("scenario", scenarios, ids=lambda scenario: scenario.name)


def unexpected_request(request):
    raise AssertionError("a request was made after a failed check")


def statuses(report):
    return {check["id"]: check["status"] for check in report["checks"]}


def failure(report):
    failed = [check for check in report["checks"] if check["status"] == "fail"]
    assert len(failed) == 1
    return failed[0]


def test_healthy_setup_passes_without_a_probe(env, capsys):
    report = doctor.diagnose()
    assert report["schema"] == "tessera.mcp.doctor.v1"
    assert report["ok"] is True
    assert "actions" not in report
    assert [check["id"] for check in report["checks"]] == CHECK_IDS
    assert [check["status"] for check in report["checks"]] == ["pass"] * 4 + ["skipped"]
    assert doctor.main([]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "MCP setup OK"


@named(SETUP_FAULTS)
def test_setup_fault_names_the_failing_check(env, tmp_path, capsys, scenario):
    scenario.arrange(env, tmp_path)
    report = doctor.diagnose(probe=True, transport=httpx.MockTransport(unexpected_request))
    failed = failure(report)
    assert report["ok"] is False
    assert (failed["id"], failed["code"]) == (scenario.failing, scenario.code)
    assert failed["detail"] == scenario.detail
    assert failed["summary"] and failed["hint"]
    assert statuses(report)["control_probe"] == "skipped"
    if scenario.failing == "configuration":
        assert list(statuses(report).values()) == ["pass", "fail"] + ["skipped"] * 3
    assert doctor.main([]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "MCP setup has 1 problem(s)"


def test_a_fifo_ca_bundle_does_not_block_the_command(env, tmp_path):
    fifo_ca(env, tmp_path)
    env.setenv("PYTHONPATH", str(Path(doctor.__file__).parents[1]))
    # A separate process, so that a blocking open fails this test instead of hanging the run.
    result = subprocess.run(
        [sys.executable, "-m", "tessera_mcp.doctor", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, result.stderr
    checks = {check["id"]: check for check in json.loads(result.stdout)["checks"]}
    assert checks["ca_bundle"]["code"] == "MCP-CFG-006"
    assert checks["ca_bundle"]["detail"] == "is not a regular file"


def test_every_unset_variable_is_named(env):
    for name in doctor.REQUIRED_ENV:
        env.delenv(name)
    assert failure(doctor.diagnose())["detail"] == "unset: " + ", ".join(doctor.REQUIRED_ENV)


def test_unknown_config_error_is_reported_without_its_text(env, capsys):
    def refuse():
        raise ValueError(f"new message {TOKEN}")

    env.setattr(doctor.Config, "from_env", refuse)
    failed = failure(doctor.diagnose())
    assert failed["code"] is None
    assert failed["summary"] == "Unrecognised configuration error"
    assert doctor.main([]) == 1
    assert TOKEN not in capsys.readouterr().out


def test_only_the_mcp_sdk_is_looked_for(env):
    looked_for = []
    env.setattr(doctor, "find_spec", lambda name: looked_for.append(name) or object())
    assert doctor.diagnose()["ok"] is True
    assert looked_for == ["mcp"]


def test_unimportable_client_is_a_fixed_failure(env):
    env.setitem(sys.modules, "tessera_mcp.client", None)
    failed = failure(doctor.diagnose(probe=True))
    assert (failed["id"], failed["code"]) == ("control_probe", None)
    assert failed["summary"] == "The Tessera MCP client cannot be imported"
    assert "extra" not in failed["hint"]


@pytest.mark.parametrize(("managed", "detail"), [(False, "is owned by another user"), (True, None)])
def test_owner_detail_allows_for_a_service_manager_credential(env, tmp_path, managed, detail):
    other = os.getuid() + 1
    env.setattr(doctor.os, "getuid", lambda: other)
    if managed:
        env.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    failed = failure(doctor.diagnose())
    assert (failed["code"], failed["detail"]) == ("MCP-CRED-001", detail)


def test_probe_accepts_the_configured_project(env):
    handler = answer(200, {**SCOPES, "project_id": "project"})
    assert doctor.diagnose(probe=True, transport=httpx.MockTransport(handler))["ok"] is True


def test_probe_reads_status_once_and_lists_sorted_scopes(env):
    requests = []

    def receive(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(200, json=SCOPES)

    report = doctor.diagnose(probe=True, transport=httpx.MockTransport(receive))
    assert report["ok"] is True
    assert report["actions"] == ["budget:read", "campaign:read"]
    assert report["checks"][-1]["detail"] == "2 scope(s) granted"
    assert requests == [("GET", "/external-agent/status")]


@named(PROBE_FAULTS)
def test_probe_fault(env, scenario):
    report = doctor.diagnose(probe=True, transport=httpx.MockTransport(scenario.handler))
    failed = failure(report)
    assert (failed["id"], failed["code"]) == ("control_probe", scenario.code)
    assert failed["detail"] == scenario.detail
    assert "actions" not in report


@named([HEALTHY, *SETUP_FAULTS, *PROBE_FAULTS])
@pytest.mark.parametrize("options", [[], ["--json"]], ids=["text", "json"])
def test_output_never_holds_the_token_paths_or_endpoint(env, tmp_path, capsys, scenario, options):
    scenario.arrange(env, tmp_path)
    mocked = httpx.MockTransport(scenario.handler or unexpected_request)
    real = client_module.ControlClient
    env.setattr(client_module, "ControlClient", lambda config, transport=None: real(config, mocked))
    assert doctor.main(["--probe", *options]) == (0 if scenario.failing is None else 1)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    if options:
        assert json.loads(captured.out)["ok"] is (scenario.failing is None)
    elif scenario.failing is None:
        assert "scopes: budget:read, campaign:read" in captured.out
    endpoint = os.environ.get(URL)
    for secret in (TOKEN, str(tmp_path), ENDPOINT, endpoint, OTHER_PROJECT):
        if secret is not None:
            assert secret not in output


@pytest.mark.parametrize(
    "entry",
    [entry for entry in doctor.CATALOG if entry.source in {"client", "server"}],
    ids=lambda entry: entry.code,
)
def test_each_runtime_text_explains_to_its_own_code(entry):
    assert doctor.explain(f"Error: {entry.match} and more") is entry


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (client_module.OutsideDelegation(["cap"]), "MCP-TOOL-003"),
        (client_module.ControlRefusal("x"), "MCP-TOOL-004"),
        (client_module.ControlNotSent("key"), "MCP-TOOL-001"),
        (client_module.ControlOutcomeUnknown("key", 500), "MCP-TOOL-002"),
    ],
    ids=lambda value: value if isinstance(value, str) else type(value).__name__,
)
def test_real_client_errors_are_explained(error, code):
    assert doctor.explain(str(error)).code == code


def test_unknown_argument_text_is_not_confused_with_pydantics():
    ours = 'Extra inputs are not permitted for tessera_status. Unknown arguments: ["x"].'
    pydantics = "spec.x\n  Extra inputs are not permitted [type=extra_forbidden, input_value=1]"
    assert doctor.explain(ours).code == "MCP-TOOL-005"
    assert doctor.explain(pydantics) is None


def test_explain_command(capsys):
    assert doctor.main(["--explain", "Refused (HTTP 409): x"]) == 0
    assert "code: MCP-TOOL-004" in capsys.readouterr().out
    assert doctor.main(["--explain", "Refused (HTTP 409): x", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert set(shown) == {"schema", "code", "source", "meaning", "hint"}
    assert doctor.explain("nope") is None
    assert doctor.main(["--explain", "nope"]) == 1
    assert capsys.readouterr().out == "No known Tessera MCP error matches that text\n"
    assert doctor.main(["--explain", "nope", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"schema": doctor.SCHEMA, "code": None}


def test_list_command(capsys):
    assert doctor.main(["--list", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["entries"]) == len(doctor.CATALOG)
    assert doctor.main(["--list"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == len(doctor.CATALOG)


@pytest.mark.parametrize(
    "arguments",
    [["--explain", "x", "--probe"], ["--list", "--probe"], ["--list", "--explain", "x"]],
    ids=" ".join,
)
def test_conflicting_options_are_a_usage_error(arguments, capsys):
    with pytest.raises(SystemExit) as stopped:
        doctor.main(arguments)
    assert stopped.value.code == 2


def test_codes_are_unique_and_well_formed():
    codes = [entry.code for entry in doctor.CATALOG]
    assert len(codes) == len(set(codes))
    assert all(re.fullmatch(r"MCP-(CFG|CRED|NET|TOOL|START)-\d{3}", code) for code in codes)
