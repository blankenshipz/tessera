"""The agent platform's units and drop-ins agree on the port and set bounded, honored limits.

Static checks of the files an operator installs. They do not show how systemd enforces them.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "remote-agent-platform"
README = (DEPLOY / "README.md").read_text()
UNITS = ("control", "agents", "approver", "reasoning", "a2a-peer")
BOUNDED = ("agents", "approver", "reasoning", "a2a-peer")
PORT_DROP_IN = DEPLOY / "tessera-.service.d" / "10-control-port.conf"
SECONDS = {"": 1, "s": 1, "min": 60}
SUFFIX = {"K": 2**10, "M": 2**20, "G": 2**30}
# Directives of [Unit] and [Service] that systemd ignores, with a warning, in the other section.
UNIT_ONLY = {"StartLimitIntervalSec", "StartLimitBurst", "ConditionPathExists", "After", "Wants"}


def parse(path):
    """[(section, key, value)] of one unit file, comments and blank lines dropped."""
    section, found = None, []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        assert not line.endswith("\\"), "no continuation lines: this parser does not join them"
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, separator, value = line.partition("=")
        assert separator and section, f"{path.name}: {line}"
        found.append((section, key.strip(), value.strip()))
    return found


def drop_ins(unit):
    """The drop-ins systemd applies, in its order: by file name across both directories."""
    directories = ("tessera-.service.d", f"tessera-{unit}.service.d")
    paths = [p for name in directories for p in (DEPLOY / name).glob("*.conf")]
    return sorted(paths, key=lambda path: path.name)


def effective(unit):
    """{(section, key): [values]} of the unit with its drop-ins; an empty value resets a list."""
    merged = {}
    for path in (DEPLOY / f"tessera-{unit}.service", *drop_ins(unit)):
        for section, key, value in parse(path):
            values = merged.setdefault((section, key), [])
            if value:
                values.append(value)
            else:
                values.clear()
    return merged


def last(unit, key, section="Service"):
    return effective(unit)[section, key][-1]


def environment(unit):
    pairs = effective(unit).get(("Service", "Environment"), [])
    return dict(pair.strip('"').split("=", 1) for pair in pairs)


def command(unit):
    """ExecStart with ``${NAME}`` expanded as systemd does: inside a word, unset is empty."""
    (start,) = effective(unit)["Service", "ExecStart"]
    values = environment(unit)
    return re.sub(r"\$\{(\w+)\}", lambda match: values.get(match[1], ""), start).split()


def argument(unit, option):
    words = command(unit)
    return words[words.index(option) + 1]


def size(value):
    return int(value[:-1]) * SUFFIX[value[-1]]


def seconds(value):
    number, unit = re.fullmatch(r"(\d+)([a-z]*)", value).groups()
    return int(number) * SECONDS[unit]


# -- the control port ----------------------------------------------------------------------------


def test_control_agents_and_approver_use_one_port():
    port = argument("control", "--port")
    assert port.isdigit() and 1024 <= int(port) <= 65535
    assert argument("control", "--bind-host") == "127.0.0.1"
    for unit in ("agents", "approver"):
        assert argument(unit, "--control-url") == f"http://127.0.0.1:{port}"
    # The peer's profile is JSON, so it repeats the value; the example must match.
    peer = json.loads((DEPLOY / "a2a-peer.example.json").read_text())
    assert peer["control_url"] == f"http://127.0.0.1:{port}"
    assert peer["listen_port"] != int(port)


def test_the_port_is_set_once_and_never_written_into_a_unit():
    assert parse(PORT_DROP_IN) == [("Service", "Environment", "TESSERA_CONTROL_PORT=8765")]
    setters = [
        path.relative_to(DEPLOY).as_posix()
        for path in [*DEPLOY.glob("*.service"), *DEPLOY.glob("*.service.d/*")]
        if any("TESSERA_CONTROL_PORT=" in value for _, _, value in parse(path))
    ]
    assert setters == ["tessera-.service.d/10-control-port.conf"]
    for unit in UNITS:
        for _, key, value in parse(DEPLOY / f"tessera-{unit}.service"):
            assert not (key.startswith("Exec") and re.search(r"\b(8000|8765)\b", value)), unit
            # `$NAME` alone is split into words and is not expanded inside one; `${NAME}` is.
            assert not re.search(r"\$(?!\{TESSERA_CONTROL_PORT\})", value), unit


@pytest.mark.parametrize("unit", UNITS)
def test_every_unit_gets_the_shared_port_drop_in(unit):
    assert PORT_DROP_IN in drop_ins(unit)
    assert environment(unit)["TESSERA_CONTROL_PORT"] == "8765"


# -- memory --------------------------------------------------------------------------------------


@pytest.mark.parametrize("unit", BOUNDED)
def test_memory_is_bounded_and_high_is_below_max(unit):
    high, maximum = size(last(unit, "MemoryHigh")), size(last(unit, "MemoryMax"))
    assert 128 * 2**20 <= high < maximum <= 2**30
    assert 0 < size(last(unit, "MemorySwapMax")) < high


@pytest.mark.parametrize("unit", BOUNDED)
def test_the_readme_states_the_shipped_memory_values(unit):
    label = {"a2a-peer": "A2A peer"}.get(unit, unit)
    values = [last(unit, key) for key in ("MemoryHigh", "MemoryMax", "MemorySwapMax")]
    assert f"| {label} | {' | '.join(values)} |" in README


# -- start limits --------------------------------------------------------------------------------


def test_every_directive_is_in_the_section_systemd_reads_it_from():
    for path in [*DEPLOY.glob("*.service"), *DEPLOY.glob("*.service.d/*")]:
        for section, key, _ in parse(path):
            assert (section == "Unit") or key not in UNIT_ONLY, f"{path.name}: {key}"
            if key.startswith(("Memory", "IPAddress", "Restart", "Environment", "LoadCredential")):
                assert section == "Service", f"{path.name}: {key}"


@pytest.mark.parametrize("unit", ["agents", "approver", "reasoning"])
def test_the_start_limit_can_trip(unit):
    interval = seconds(last(unit, "StartLimitIntervalSec", "Unit"))
    burst = int(last(unit, "StartLimitBurst", "Unit"))
    # Otherwise `burst` starts never fit in the interval and the limit does nothing.
    assert 1 < burst and burst * seconds(last(unit, "RestartSec")) < interval


def test_the_approver_waits_out_a_control_plane_upgrade():
    burst = int(last("approver", "StartLimitBurst", "Unit"))
    assert (burst - 1) * seconds(last("approver", "RestartSec")) >= 5 * 60
    assert last("approver", "RestartPreventExitStatus") == "78"  # 75 (unreachable) restarts


# -- network -------------------------------------------------------------------------------------


@pytest.mark.parametrize("unit", BOUNDED)
def test_addresses_are_denied_except_loopback_and_the_model_provider(unit):
    assert effective(unit)["Service", "IPAddressDeny"] == ["any"]
    allowed = effective(unit)["Service", "IPAddressAllow"]
    assert allowed[0] == "localhost"
    networks = [ipaddress.ip_network(value) for value in allowed[1:]]  # raises on host bits
    if unit in {"approver", "a2a-peer"}:
        assert networks == []
    else:
        assert {network.version for network in networks} == {4, 6}
        # Narrow public ranges only: never a private network, never close to everything.
        assert all(network.is_global for network in networks)
        assert all(n.prefixlen >= (20 if n.version == 4 else 32) for n in networks)


def test_agents_and_reasoning_reach_the_same_provider_ranges():
    key = ("Service", "IPAddressAllow")
    assert effective("agents")[key] == effective("reasoning")[key]


def test_control_is_documented_as_unfiltered():
    assert not any(key.startswith("IPAddress") for _, key in effective("control"))
    assert "**Control has no address filter.**" in README


def test_drop_ins_only_tighten():
    """No drop-in can start, enable, re-credential or loosen a unit."""
    allowed = {"MemoryHigh", "MemoryMax", "MemorySwapMax", "IPAddressDeny", "IPAddressAllow"}
    for unit in UNITS:
        for path in drop_ins(unit):
            if path == PORT_DROP_IN:
                continue
            assert {(s, k) for s, k, _ in parse(path)} <= {("Service", k) for k in allowed}


# -- the README ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase",
    [
        "during this implementation",
        "not executed",
        "macOS worker",
        "macOS environment",
        "The parent retains",
        "The root owns",
        "integration acceptance",
        "live/install gates",
        "**Follow-ups.**",
        "a decision for the owner",
        "127.0.0.1:8000",
    ],
)
def test_the_readme_has_no_development_process_language(phrase):
    flat = " ".join(README.replace("**not executed**", "not executed").split())
    assert phrase not in flat


def test_the_readme_has_the_rollout_checklist_in_order():
    checklist = README.split("## Host cleanup and rollout checklist\n", 1)[1].split("\n## ", 1)[0]
    assert re.findall(r"^### (.+)$", checklist, re.MULTILINE) == [
        "1. Retire or label any legacy control plane",
        "2. Provision the model credential and the admission marker",
        "3. Create the delegation and the approver credential",
        "4. Install the port, memory and network drop-ins",
        "5. Check limits and sizing with the probe",
        "6. Verify a clean start",
    ]
    for section in re.split(r"^### ", checklist, flags=re.MULTILINE)[1:]:
        assert "- [ ] " in section
    for needed in (
        "tessera-service-credential install",
        "tessera reasoning admit",
        "10-control-port.conf",
        "dev/agent_host_probe.py",
        "`idle`",
        "/health/ready",
        "instance_id",
        "schema_version",
        "state_dir_digest",
        "systemctl show -p",
        "MemoryHigh,MemoryMax",
        "**Roll back:**",
    ):
        assert needed in checklist, needed
