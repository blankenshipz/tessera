"""Sandbox guidance: classification, unchanged CLI and API contracts, and no echoed input."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_agent_sandbox import setup
from test_agent_sandbox_repairs import operator_config

from tessera_control import agent_sandbox_cli
from tessera_control import agent_sandbox_guidance as guidance
from tessera_control.agent_sandbox_cli import add_agent_sandbox_commands, run_agent_sandbox
from tessera_control.agent_sandbox_configuration import load_agent_sandbox_backend
from tessera_control.api import create_app
from tessera_worker.agent_sandbox import SandboxUnsafe
from tessera_worker.control_channel import ControlChannelError, HttpControlChannel
from tessera_worker.service import DevelopmentWorkerError

GENERIC = "Sandbox command unavailable or rejected; inspect retained operation state."
SECRET = "do-not-print-this-value"


def parse(*argv):
    parser = argparse.ArgumentParser()
    add_agent_sandbox_commands(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["agent-sandbox", *argv])


@pytest.fixture
def command(tmp_path):
    credential = tmp_path / "credential"
    credential.write_text("synthetic-token")
    credential.chmod(0o600)

    def build(name="status", url="http://127.0.0.1:8765", key="key"):
        tail = (
            ["--manifest-id", "manifest", "--manifest-digest", "a" * 64]
            if name == "cleanup"
            else ["--epoch", "1"]
        )
        base = ["--control-url", url, "--credential-file", str(credential)]
        return parse(name, *base, "--operation-id", "operation", "--idempotency-key", key, *tail)

    build.credential = credential
    return build


def answer(monkeypatch, outcome):
    def post(*_args, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(HttpControlChannel, "post", post)


def assert_refused(capsys, code):
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"{GENERIC}\n{guidance.render(guidance.BY_CODE[code])}\n"


def test_catalog_integrity():
    codes = [entry.code for entry in guidance.CATALOG]
    assert len(codes) == len(set(codes))
    for entry in guidance.CATALOG:
        assert entry.meaning.endswith(".") and entry.next_step.endswith(".")
        assert "|" not in entry.meaning + entry.next_step
        assert "\n" not in guidance.render(entry)
    for field in ("reasons", "messages", "config", "phases", "http"):
        values = [value for entry in guidance.CATALOG for value in getattr(entry, field)]
        assert len(values) == len(set(values)), field
    api = [(s, d) for e in guidance.CATALOG for s in e.statuses for d in e.details or (None,)]
    assert len(api) == len(set(api))


def test_success_prints_only_the_result(command, monkeypatch, capsys):
    answer(monkeypatch, {"phase": "quiescent", "a": 1})
    assert run_agent_sandbox(command()) == 0
    captured = capsys.readouterr()
    assert captured.out == '{"a": 1, "phase": "quiescent"}\n'
    assert captured.err == ""


@pytest.mark.parametrize(
    "name,phase,code",
    [("status", "uncertain", "SBX-PHS-001"), ("cleanup", "cleanup_uncertain", "SBX-PHS-002")],
)
def test_uncertain_phase_keeps_stdout_and_exit_status(
    command, monkeypatch, capsys, name, phase, code
):
    answer(monkeypatch, {"phase": phase})
    assert run_agent_sandbox(command(name)) == 1
    captured = capsys.readouterr()
    assert captured.out == json.dumps({"phase": phase}) + "\n"
    assert captured.err == guidance.render(guidance.BY_CODE[code]) + "\n"


@pytest.mark.parametrize(
    "error,code",
    [
        (ControlChannelError("control rejected request", 400), "SBX-CLI-017"),
        (ControlChannelError("control rejected request", 401), "SBX-AUTH-001"),
        (ControlChannelError("control rejected request", 403), "SBX-CLI-013"),
        (ControlChannelError("control rejected request", 404), "SBX-CLI-014"),
        (ControlChannelError("control rejected request", 409), "SBX-CLI-015"),
        (ControlChannelError("control rejected request", 422), "SBX-REQ-001"),
        (ControlChannelError("control rejected request", 503), "SBX-CLI-016"),
        (ControlChannelError("control rejected request", 418), "SBX-GEN-001"),
        (ControlChannelError("control transport unavailable"), "SBX-CLI-008"),
        (ControlChannelError("control response deadline exceeded"), "SBX-CLI-009"),
        (ControlChannelError("redirect denied", 302), "SBX-CLI-010"),
        (ControlChannelError("control response has an invalid content type", 200), "SBX-CLI-011"),
        (ControlChannelError("control response is not valid JSON", 200), "SBX-CLI-011"),
        (ControlChannelError("control request is still in progress"), "SBX-CLI-012"),
        (SandboxUnsafe(SECRET), "SBX-CLI-007"),
        (ValueError(guidance.REJECTED_CONFIGURATION), "SBX-CFG-001"),
        (ValueError("private existing collector custody directory required"), "SBX-CLI-006"),
        (ValueError("exact package and approved collector image required"), "SBX-CLI-005"),
        (json.JSONDecodeError(SECRET, SECRET, 0), "SBX-CLI-005"),
        (FileNotFoundError(2, SECRET, SECRET), "SBX-CLI-004"),
        (DevelopmentWorkerError(SECRET), "SBX-GEN-001"),
        (RuntimeError(SECRET), "SBX-GEN-001"),
        (OSError(SECRET), "SBX-GEN-001"),
    ],
)
def test_failure_keeps_the_original_line_first(command, monkeypatch, capsys, error, code):
    answer(monkeypatch, error)
    assert run_agent_sandbox(command()) == 1
    # Exact comparison: neither the error text nor the credential can appear.
    assert_refused(capsys, code)


class BrokenStream:
    def write(self, _text):
        raise OSError(28, SECRET)

    def flush(self):
        raise OSError(28, SECRET)


@pytest.mark.parametrize("stream", [None, BrokenStream()])
@pytest.mark.parametrize("phase", ["uncertain", "cleanup_uncertain"])
def test_unusable_stderr_does_not_change_an_uncertain_result(
    command, monkeypatch, capsys, stream, phase
):
    answer(monkeypatch, {"phase": phase})
    monkeypatch.setattr(sys, "stderr", stream)
    assert run_agent_sandbox(command()) == 1
    assert capsys.readouterr().out == json.dumps({"phase": phase}) + "\n"


def test_failing_classifier_does_not_change_the_result(command, monkeypatch, capsys):
    def broken(_value):
        raise LookupError(SECRET)

    monkeypatch.setattr(agent_sandbox_cli, "classify_phase", broken)
    monkeypatch.setattr(agent_sandbox_cli, "classify_cli_failure", broken)
    answer(monkeypatch, {"phase": "uncertain"})
    assert run_agent_sandbox(command()) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('{"phase": "uncertain"}\n', "")
    answer(monkeypatch, RuntimeError(SECRET))
    assert run_agent_sandbox(command()) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", GENERIC + "\n")


UNCERTAIN_PROCESS = """
import sys
from pathlib import Path
from types import SimpleNamespace
from tessera_control import agent_sandbox_cli as cli
cli.read_private_credential = lambda _path: "synthetic"
cli.HttpControlChannel = lambda *_: SimpleNamespace(post=lambda *_: {"phase": "uncertain"})
sys.exit(cli.run_agent_sandbox(SimpleNamespace(
    sandbox_action="status", control_url="", credential_file=Path("unused"),
    operation_id="operation", epoch=1, idempotency_key="key",
)))
"""


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
def test_unwritable_stderr_keeps_the_process_exit_status():
    # In a real process the failed text would be flushed again at exit, giving status 120.
    with open("/dev/full", "w") as full:
        done = subprocess.run(
            [sys.executable, "-c", UNCERTAIN_PROCESS],
            stdout=subprocess.PIPE,
            stderr=full,
            text=True,
            timeout=60,
        )
    assert (done.returncode, done.stdout) == (1, '{"phase": "uncertain"}\n')


def test_real_local_input_failures_are_classified(command, capsys):
    for url in ("http://control.example", "https://control.example/path", "https://bad url"):
        assert run_agent_sandbox(command(url=url)) == 1
        assert_refused(capsys, "SBX-CLI-002")
    for key in ("", "caf\u00e9"):
        assert run_agent_sandbox(command(key=key)) == 1
        assert_refused(capsys, "SBX-CLI-003")
    command.credential.chmod(0o644)
    assert run_agent_sandbox(command()) == 1
    assert_refused(capsys, "SBX-CLI-001")


def test_unknown_guidance_code_on_an_error_is_not_printed():
    error = ValueError(guidance.REJECTED_CONFIGURATION)
    error.guidance_code = SECRET
    assert guidance.classify_cli_failure(error).code == "SBX-CFG-001"


def test_explain_needs_no_control_and_prints_every_entry(monkeypatch, capsys):
    monkeypatch.setattr(
        agent_sandbox_cli, "HttpControlChannel", lambda *_: pytest.fail("contacted control")
    )
    assert run_agent_sandbox(parse("explain")) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [guidance.render(entry) for entry in guidance.CATALOG]
    assert run_agent_sandbox(parse("explain", "--json")) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["schema"] == guidance.GUIDANCE_SCHEMA
    assert [item["code"] for item in document["entries"]] == list(guidance.BY_CODE)


@pytest.mark.parametrize("options", [[], ["--json"]])
def test_explain_tolerates_a_closed_reader(options):
    reader, writer = os.pipe()
    os.close(reader)
    try:
        done = subprocess.run(
            [sys.executable, "-m", "tessera_control.cli", "agent-sandbox", "explain", *options],
            stdout=writer,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
    finally:
        os.close(writer)
    assert (done.returncode, done.stderr) == (0, "")


def rewrite(path, value):
    path.write_bytes(json.dumps(value, sort_keys=True).encode())
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "fault,code",
    [
        ("no-digest", "SBX-CFG-002"),
        ("digest", "SBX-CFG-003"),
        ("mode", "SBX-CFG-004"),
        ("missing", "SBX-CFG-004"),
        ("schema", "SBX-CFG-005"),
        ("token-newline", "SBX-CFG-006"),
        ("token-mode", "SBX-CFG-006"),
        ("report-missing", "SBX-CFG-007"),
        ("report-changed", "SBX-CFG-008"),
        ("key", "SBX-CFG-009"),
        ("kinds", "SBX-CFG-011"),
        ("receipt", "SBX-CFG-014"),
        ("client", "SBX-CFG-015"),
    ],
)
def test_configuration_failure_keeps_message_and_adds_code(tmp_path, monkeypatch, fault, code):
    from tessera_worker import agent_sandbox

    def no_client(*_):
        assert fault == "client"
        raise RuntimeError(SECRET)

    monkeypatch.setattr(agent_sandbox, "authenticated_backend", no_client)
    reference, digest, value = operator_config(tmp_path, setup(tmp_path))
    config, token = tmp_path / "operator.json", tmp_path / "projected-token"
    if fault == "no-digest":
        digest = None
    elif fault == "digest":
        digest = "0" * 64
    elif fault == "mode":
        config.chmod(0o644)
    elif fault == "missing":
        config.unlink()
    elif fault == "schema":
        digest = rewrite(config, {SECRET: True})
    elif fault == "token-newline":
        token.write_bytes(b"synthetic\n")
    elif fault == "token-mode":
        token.chmod(0o644)
    elif fault == "report-missing":
        (tmp_path / "cni.json").unlink()
    elif fault == "report-changed":
        (tmp_path / "cni.json").write_bytes(b"{}")
    elif fault == "key":
        (tmp_path / "cni.key").write_bytes(b"another-synthetic-key-of-32-bytes")
    elif fault == "kinds":
        del value["witnesses"]["quota"]
        digest = rewrite(config, value)
    elif fault == "receipt":
        value["target"]["witness_sha256"] = "0" * 64
        digest = rewrite(config, value)
    with pytest.raises(ValueError) as caught:
        load_agent_sandbox_backend(reference, digest)
    assert type(caught.value) is ValueError
    assert str(caught.value) == guidance.REJECTED_CONFIGURATION
    assert caught.value.__suppress_context__
    assert guidance.classify_cli_failure(caught.value).code == code


def test_failing_configuration_classifier_keeps_the_error_contract(monkeypatch):
    from tessera_control import agent_sandbox_configuration

    def broken(*_):
        raise LookupError(SECRET)

    monkeypatch.setattr(agent_sandbox_configuration, "configuration_code", broken)
    with pytest.raises(ValueError) as caught:
        load_agent_sandbox_backend(None, None)
    assert type(caught.value) is ValueError
    assert str(caught.value) == guidance.REJECTED_CONFIGURATION
    assert caught.value.__suppress_context__
    assert caught.value.guidance_code == "SBX-CFG-001"


def test_every_config_message_maps_to_its_own_entry():
    for entry in guidance.CATALOG:
        for message in entry.config:
            if not message.startswith("stage:"):
                code = guidance.configuration_code("witness", ValueError(message))
                assert code == entry.code


def test_unknown_api_answers_are_not_guessed():
    assert guidance.classify_api_response(409, "something else") is None
    assert guidance.classify_api_response(403, guidance.EVIDENCE_UNRESOLVED) is None
    assert guidance.classify_api_response(409, ["not", "text"]) is None
    assert guidance.classify_api_response(200, None) is None


def test_api_bodies_are_unchanged_without_a_backend(tmp_path):
    f = setup(tmp_path)
    client = TestClient(create_app(f.state))

    def post(path, key, body=f.body, token="worker-token"):
        headers = {"Authorization": f"Bearer {token}"} | ({"Idempotency-Key": key} if key else {})
        response = client.post(path, json=body, headers=headers)
        return SimpleNamespace(status=response.status_code, body=response.json())

    def refused(response, status, detail, code):
        assert (response.status, response.body) == (status, {"detail": detail})
        assert guidance.classify_api_response(status, detail).code == code

    lease = f"/worker/agent-sandbox/leases/{f.lease['id']}"
    refused(post(lease, "a", token="unknown"), 401, "Unauthorized", "SBX-AUTH-001")
    refused(post(lease, "b", body={}), 422, "Invalid request.", "SBX-REQ-001")
    refused(post(lease, None), 400, "A valid Idempotency-Key is required.", "SBX-REQ-002")
    refused(
        post("/worker/agent-sandboxes/absent/run", "c"),
        404,
        "Sandbox operation was not found.",
        "SBX-REF-001",
    )
    refused(
        post(lease, "d"),
        409,
        "Sandbox prerequisites unavailable; create remains unclaimed.",
        "SBX-RDY-002",
    )
    # The refused create still recorded its intent, so the later actions can be tried.
    from tessera_control.store import _connect

    with _connect(f.state / "tessera.sqlite3") as connection:
        operation = connection.execute(
            "SELECT operation_id FROM agent_sandbox_bindings"
        ).fetchone()[0]
    base = f"/worker/agent-sandboxes/{operation}"
    for action in ("release", "collection-handoff"):
        refused(post(f"{base}/{action}", action), 409, "sandbox_evidence_unresolved", "SBX-RDY-003")
    uncertain = post(f"{base}/run", "e")
    assert (uncertain.status, uncertain.body["phase"]) == (200, "uncertain")
