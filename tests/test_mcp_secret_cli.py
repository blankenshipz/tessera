"""The owner command line, run as a real process where argv and stdin matter."""

import json
import os
import secrets
import subprocess
import sys

import pytest

from tessera_control import mcp_secret_cli as cli
from tessera_control.secret_envelope import CONFIG_FILE

TOKEN = b"synthetic-static-token-NEVER-REAL"
BINDING = ["--org-id", "org_a", "--connection-id", "conn_a", "--secret-version", "1"]


@pytest.fixture
def host(tmp_path):
    state, credentials = tmp_path / "state", tmp_path / "credentials"
    state.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    for name in ("kek-one", "kek-two"):
        private(credentials / name, secrets.token_hex(32).encode())
    configure(state, "k1")
    return state, credentials


def private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def configure(state, active):
    keks = {
        "k1": {"source": "systemd", "name": "kek-one"},
        "k2": {"source": "systemd", "name": "kek-two"},
    }
    private(state / CONFIG_FILE, json.dumps({"active_kek": active, "keks": keks}).encode())


def run(host, command, *arguments, stdin=b""):
    state, credentials = host
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    environment |= {"CREDENTIALS_DIRECTORY": str(credentials), "PYTHONPATH": ":".join(sys.path)}
    result = subprocess.run(
        [sys.executable, "-m", "tessera_control.mcp_secret_cli", command]
        + ["--state-dir", str(state), *arguments],
        input=stdin,
        capture_output=True,
        env=environment,
        timeout=60,
        check=False,
    )
    assert TOKEN not in result.stdout + result.stderr
    return result


def ok(host, command, *arguments, stdin=b"", code=0):
    result = run(host, command, *arguments, stdin=stdin)
    assert result.returncode == code, result.stderr
    return json.loads(result.stdout)


def error(host, command, *arguments, stdin=b""):
    result = run(host, command, *arguments, stdin=stdin)
    assert result.returncode == 2 and not result.stdout
    return json.loads(result.stderr)["error"]


def test_enrol_verify_rotate_and_destroy_print_metadata_only(host):
    state, _ = host
    sealed = ok(host, "enroll", *BINDING, "--stdin", stdin=TOKEN + b"\n")
    assert sealed["owner"] == "service" and sealed["kek_id"] == "k1"
    assert ok(host, "inspect", *BINDING) == sealed
    assert ok(host, "verify", *BINDING) == {**sealed, "opens": True}
    assert error(host, "enroll", *BINDING, "--stdin", stdin=TOKEN) == "version_exists"
    configure(state, "k2")
    assert len(ok(host, "rotate-kek")["rewrapped"]) == 1
    rotated = ok(host, "verify", *BINDING)
    assert rotated["kek_id"] == "k2" and rotated["blob_sha256"] != sealed["blob_sha256"]
    assert not any(TOKEN in p.read_bytes() for p in state.rglob("*") if p.is_file())
    assert ok(host, "destroy", *BINDING)["destroyed"]
    assert ok(host, "list") == {"secrets": []}
    assert error(host, "inspect", *BINDING) == "blob_missing"


def test_secret_file_must_be_private_and_unlinked(host, tmp_path):
    path = private(tmp_path / "token", TOKEN)
    link = tmp_path / "link"
    link.symlink_to(path)
    path.chmod(0o644)
    assert error(host, "enroll", *BINDING, "--secret-file", str(path)) == "secret_file_unsafe"
    path.chmod(0o600)
    assert error(host, "enroll", *BINDING, "--secret-file", str(link)) == "secret_file_unsafe"
    owned = [*BINDING, "--owner-principal-id", "user_a"]
    assert ok(host, "enroll", *owned, "--secret-file", str(path))["owner"] == "user_a"
    assert error(host, "inspect", *BINDING) == "blob_missing"


def test_argument_secrets_are_rejected_without_echo(host):
    for extra in (["--token", TOKEN.decode()], [TOKEN.decode()]):
        result = run(host, "enroll", *BINDING, "--stdin", *extra, stdin=TOKEN)
        assert result.returncode == 2 and b"never accepted as arguments" in result.stderr


def test_kek_sources_and_malformed_tokens_are_refused(host):
    state, _ = host

    def attempt(kek, stdin=TOKEN):
        options = ["--kek", kek, "--active-kek", "k9"]
        return error(host, "enroll", *BINDING, "--stdin", *options, stdin=stdin)

    assert attempt("k9=env:SOME_VARIABLE") == "kek_source_env_refused"
    assert attempt("k9=memory") == "non_production_backend_refused"
    assert attempt("k9=file:relative") == "kek_config_invalid"
    for bad in (b"", b"short", TOKEN + b"\nsecond line", b"x" * 20000):
        assert attempt("k9=systemd:kek-one", stdin=bad) == "secret_invalid"
    (state / CONFIG_FILE).unlink()
    assert error(host, "enroll", *BINDING, "--stdin", stdin=TOKEN) == "custody_unavailable"


def test_unexpected_errors_do_not_print_their_text(host, monkeypatch, capsys):
    def fail(args):
        raise RuntimeError(TOKEN.decode())

    monkeypatch.setattr(cli, "_run", fail)
    assert cli.main(["list", "--state-dir", str(host[0])]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.err)["error"] == "custody_failed"
    assert TOKEN.decode() not in captured.out + captured.err
