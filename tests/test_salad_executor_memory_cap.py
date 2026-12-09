"""The example Salad executor unit bounds its memory, tunable by the operator in a drop-in."""

import configparser
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy" / "systemd" / "tessera-salad-executor.service"
README = ROOT / "deploy" / "systemd" / "README.md"
UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3}


def _service():
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read(UNIT, encoding="utf-8")
    return parser["Service"]


def _bytes(value: str) -> int:
    match = re.fullmatch(r"(\d+)([KMG])", value)
    assert match, value
    return int(match[1]) * UNITS[match[2]]


def test_the_executor_unit_caps_its_ram_and_its_swap():
    service = _service()
    assert service["MemoryMax"] == "1G"
    assert service["MemorySwapMax"] == "256M"  # without it the RAM cap spills into swap
    assert _bytes(service["MemorySwapMax"]) < _bytes(service["MemoryMax"])


def test_the_unit_does_not_throttle_the_route_children_that_send_heartbeats():
    service = _service()
    assert "MemoryHigh" not in service


def test_the_cap_leaves_the_restart_and_child_survival_settings_as_they_were():
    service = _service()
    assert service["KillMode"] == "process"  # an executor kill spares running route children
    assert service["OOMPolicy"] == "continue"  # one OOM kill does not stop the whole unit
    assert service["Restart"] == "on-failure"


def test_the_readme_documents_the_drop_in_and_what_a_kill_does():
    text = README.read_text(encoding="utf-8")
    section = text.split("## Executor memory", 1)[1].split("\n## ", 1)[0]
    for needle in (
        "MemoryMax",
        "MemorySwapMax",
        "MemoryPeak",
        "MemorySwapPeak",
        "no `MemoryHigh=`",
        "heartbeat",
        "live_check_no_receipt",
        "systemctl edit tessera-salad-executor.service",
        "OOMPolicy=continue",
        "guardian",
    ):
        assert needle in section, needle
