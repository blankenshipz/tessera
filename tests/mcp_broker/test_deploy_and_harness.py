"""The broker's systemd units, its operations page and the opt-in live harness."""

from __future__ import annotations

import ast
import configparser
import importlib.util
import io
import json
import re
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

from mcp_required import require_mcp

require_mcp()

import pytest  # noqa: E402

from tessera_mcp_broker import REFUSAL_CODES, LocalProxy  # noqa: E402
from tessera_mcp_broker import __main__ as broker_cli  # noqa: E402
from tessera_worker import egress_proxy  # noqa: E402

from .conftest import CONNECTOR, CONNECTOR_ID, ECHO, TOKEN, URL, run, text_result  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BROKER = ROOT / "deploy/systemd/tessera-mcp-broker.service"
PROXY = ROOT / "deploy/systemd/tessera-mcp-egress-proxy.service"
HARNESS = ROOT / "dev/mcp_broker_live_harness.py"
PAGE = ROOT / "docs/mcp-broker.md"
HARDENING = {
    "NoNewPrivileges": "yes",
    "PrivateTmp": "yes",
    "PrivateDevices": "yes",
    "ProtectSystem": "strict",
    "ProtectHome": "yes",
    "ProtectKernelTunables": "yes",
    "ProtectKernelModules": "yes",
    "ProtectControlGroups": "yes",
    "RestrictSUIDSGID": "yes",
    "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6",
    "CapabilityBoundingSet": "",
    "StateDirectoryMode": "0700",
    "UMask": "0077",
}
SECRET = "synthetic-value-never-printed"


def unit(path: Path) -> configparser.ConfigParser:
    # strict: a directive given twice would hide its first value from these checks.
    parser = configparser.ConfigParser(strict=True, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def command(path: Path) -> list[str]:
    """ExecStart with the unit's own environment filled in."""
    service = unit(path)["Service"]
    name, value = service["Environment"].split("=", 1)
    words = [word.replace(f"${{{name}}}", value) for word in shlex.split(service["ExecStart"])]
    assert "$" not in " ".join(words)
    return words


# --- Units -------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [BROKER, PROXY], ids=lambda path: path.name)
def test_units_are_hardened_and_get_no_database_or_secret(path):
    parsed = unit(path)
    service = parsed["Service"]
    assert {key: service.get(key) for key in HARDENING} == HARDENING
    assert set(parsed.sections()) == {"Unit", "Service", "Install"}
    assert service["User"] not in {"root", "tessera", "tessera-control"}
    assert not {"EnvironmentFile", "LoadCredential", "LoadCredentialEncrypted"} & set(service)
    assert not {"BindPaths", "BindReadOnlyPaths", "ReadWritePaths"} & set(service)
    hidden = service["InaccessiblePaths"].split()
    assert {"-/var/lib/tessera", "-/var/lib/tessera-control"} <= set(hidden)
    # Apart from hiding them, no directive names the control plane's state or a database.
    rest = " ".join(value for key, value in service.items() if key != "InaccessiblePaths")
    assert not re.search(r"/var/lib/tessera(-control)?(?![\w-])|sqlite|\.db\b|STATE_DIR", rest)


def test_the_broker_unit_reaches_loopback_only_and_matches_the_cli():
    service = unit(BROKER)["Service"]
    assert service["IPAddressDeny"] == "any"
    assert service["IPAddressAllow"] == "localhost"
    assert (service["RuntimeDirectory"], service["RuntimeDirectoryMode"]) == (
        "tessera-mcp-broker",
        "0750",
    )
    words = command(BROKER)
    assert words[:3] == ["/opt/tessera/venv/bin/python", "-m", "tessera_mcp_broker"]
    options = broker_cli._parser().parse_args(words[3:])
    assert options.socket == Path("/run/tessera-mcp-broker/broker.sock")
    proxy = LocalProxy.parse(options.proxy_url.removeprefix("http://"))
    assert proxy == LocalProxy("127.0.0.1", 8118)
    # The key delivery is documented, and is not presented as something that works.
    assert "#   LoadCredentialEncrypted=mcp-broker-kek:" in BROKER.read_text(encoding="utf-8")


def test_the_proxy_unit_matches_the_cli_and_listens_on_ipv4_loopback_only(monkeypatch):
    words = command(PROXY)
    assert words[:3] == ["/opt/tessera/venv/bin/python", "-m", "tessera_worker.egress_proxy"]
    given = []

    async def record(*arguments):
        given.extend(arguments)

    monkeypatch.setattr(egress_proxy, "_serve", record)
    monkeypatch.setattr(sys, "argv", ["egress_proxy", *words[3:]])
    assert egress_proxy.main() == 0
    config, config_b64, journal, listen = given
    assert config == unit(PROXY)["Unit"]["ConditionPathExists"]
    assert config_b64 is None
    assert journal == "/var/lib/tessera-mcp-egress-proxy/egress.jsonl"
    host, _, port = listen.rpartition(":")
    assert port == "8118"

    async def bound():
        server = await egress_proxy.EgressProxy([], 1, SimpleNamespace()).start(host, 0)
        names = [item.getsockname()[0] for item in server.sockets]
        server.close()
        return names

    assert run(bound()) == ["127.0.0.1"]
    # It needs an outside route, so it cannot deny every address as the broker does.
    assert unit(PROXY)["Service"]["IPAddressDeny"] == "link-local multicast fc00::/7"


# --- Operations page ---------------------------------------------------------------------------


def test_the_page_lists_exactly_the_brokers_refusal_codes():
    table = PAGE.read_text(encoding="utf-8").split("\n## Refusal codes\n")[1]
    listed = re.findall(r"^\| `([a-z_]+)` \|", table, re.M)
    assert sorted(listed) == sorted(REFUSAL_CODES)


def test_the_pages_example_allowlist_is_valid_for_the_proxy():
    text = PAGE.read_text(encoding="utf-8")
    example = re.search(r"```json\n(\s*\{\n\s*\"destinations\".*?)```", text, re.S)[1]
    assert egress_proxy.parse_config(json.loads(example))[0] == [("mcp.example.com", 443)]


# --- Harness -----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def harness():
    spec = importlib.util.spec_from_file_location("mcp_broker_live_harness", HARNESS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "token"
    path.touch(mode=0o600)
    path.write_text(TOKEN + "\n")
    return path


BASE = ["--endpoint", URL, "--connector-id", CONNECTOR_ID, "--connector-slug", CONNECTOR]


def test_the_harness_parses_and_pytest_cannot_collect_it():
    ast.parse(HARNESS.read_text(encoding="utf-8"))
    assert not HARNESS.is_relative_to(ROOT / "tests")
    assert not re.search(r"^test_|_test$", HARNESS.stem)


@pytest.mark.parametrize(
    "extra",
    [
        ["--token", SECRET],
        [f"--token={SECRET}"],
        ["--bearer", SECRET],
        [f"--token-stdin={SECRET}"],
        ["--timeout", SECRET],
        ["--call-tool", ECHO, "--args-json", SECRET],
        ["--args-json", "{}"],
        [SECRET],
    ],
)
def test_a_token_on_the_command_line_is_refused_and_not_repeated(harness, capsys, extra):
    with pytest.raises(SystemExit) as stopped:
        harness.main([*BASE, *extra])
    assert stopped.value.code == 2
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert "--token-file or --token-stdin" in output.err


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://mcp.example.com/mcp",
        "https://mcp.example.com:8443/mcp",
        "https://127.0.0.1/mcp",
        f"https://user:{SECRET}@mcp.example.com/mcp",
        f"https://mcp.example.com/mcp?key={SECRET}",
        "https://[broken/mcp",
    ],
)
def test_an_unsafe_endpoint_is_refused_before_the_token_is_read(harness, capsys, endpoint):
    # The token file does not exist: reading it first would end with exit code 2.
    options = ["--endpoint", endpoint, "--connector-id", "example", "--token-file", "/nonexistent"]
    assert harness.main(options) == 1
    output = capsys.readouterr()
    summary = json.loads(output.out)
    assert summary["status"] == "refused"
    assert summary["error"]["code"] == "invalid_endpoint"
    assert summary["error"]["request_sent"] is False
    assert SECRET not in output.out + output.err


@pytest.mark.parametrize(
    "proxy", ["http://192.0.2.1:8118", "https://127.0.0.1:8118", "127.0.0.1:8118"]
)
def test_only_a_loopback_http_proxy_is_accepted(harness, capsys, proxy):
    assert harness.main([*BASE, "--proxy-url", proxy]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_endpoint"


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "61"])
def test_the_timeout_is_bounded(harness, value):
    with pytest.raises(SystemExit):
        harness.build_parser().parse_args([*BASE, "--timeout", value])


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o602])
def test_a_token_file_open_to_others_is_refused(harness, capsys, token_file, mode):
    token_file.chmod(mode)
    assert harness.main([*BASE, "--token-file", str(token_file)]) == 2
    output = capsys.readouterr()
    assert "0600" in output.err
    assert TOKEN not in output.out + output.err


def test_a_linked_empty_or_oversized_token_file_is_refused(harness, token_file, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(token_file)
    with pytest.raises(harness.UsageError):
        harness.read_token_file(link)
    for content in ("", "two words", "x" * (harness.MAX_TOKEN_BYTES + 1)):
        token_file.write_text(content)
        with pytest.raises(harness.UsageError):
            harness.read_token_file(token_file)


def test_a_token_is_read_from_a_pipe_but_not_from_a_terminal(harness, monkeypatch):
    options = harness.build_parser().parse_args([*BASE, "--token-stdin"])
    pipe = io.TextIOWrapper(io.BytesIO(TOKEN.encode() + b"\n"))
    monkeypatch.setattr(sys, "stdin", pipe)
    assert harness.read_token(options).reveal() == TOKEN
    monkeypatch.setattr(pipe, "isatty", lambda: True)
    with pytest.raises(harness.UsageError):
        harness.read_token(options)


def attempt(harness, fake, *extra):
    """The harness's own steps against the fake server, with the broker's real transport."""
    options = harness.build_parser().parse_args([*BASE, *extra])
    summary = {"status": "ok"}

    async def scenario():
        async with fake:
            await harness.run(
                options,
                harness.parse_endpoint(options.endpoint),
                None,
                harness.read_token(options),
                summary,
                transport=fake.transport(),
            )

    return scenario, summary


def test_the_default_run_lists_the_tools_and_calls_none(harness, fake, token_file):
    scenario, summary = attempt(harness, fake, "--token-file", str(token_file))
    run(scenario())
    assert fake.methods == ["initialize", "notifications/initialized", "tools/list"]
    assert fake.received[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "call" not in summary
    assert ECHO in {tool["exposed_name"] for tool in summary["snapshot"]["tools"]}
    text = json.dumps(summary)
    assert TOKEN not in text
    assert "Return the text." not in text  # a description is untrusted text


def test_a_named_tool_is_called_once_and_its_text_is_not_reported(harness, fake):
    arguments = json.dumps({"text": "UNTRUSTED-ANSWER"})
    scenario, summary = attempt(harness, fake, "--call-tool", ECHO, "--args-json", arguments)
    run(scenario())
    assert fake.count("tools/call") == 1
    assert summary["status"] == "ok"
    assert summary["call"]["content_bytes"] == len("UNTRUSTED-ANSWER")
    assert "UNTRUSTED-ANSWER" not in json.dumps(summary)


def test_an_error_from_the_tool_is_not_reported_as_success(harness, fake):
    fake.handlers["tools/call"] = lambda _message: text_result("no", isError=True)
    scenario, summary = attempt(harness, fake, "--call-tool", ECHO, "--args-json", '{"text": "x"}')
    run(scenario())
    assert summary["status"] == "tool_error"


def test_a_refusal_keeps_the_snapshot_that_came_before_it(harness, capsys, monkeypatch):
    async def refused(_options, _endpoint, _proxy, _token, summary, **_transport):
        summary["snapshot"] = {"tools": []}
        raise harness.BrokerError("refused", request_sent=True)

    monkeypatch.setattr(harness, "run", refused)
    assert harness.main(BASE) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "refused"
    assert summary["snapshot"] == {"tools": []}
    assert summary["error"]["request_sent"] is True
