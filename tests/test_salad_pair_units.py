"""The executor/guardian pair template units keep the single units' hardening (ADR 0280)."""

from __future__ import annotations

from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"
# Lines whose value may differ per instance; every other [Service] line must be identical.
PER_INSTANCE = ("EnvironmentFile=", "StateDirectory=", "WorkingDirectory=", "ExecStart=")


def _service_lines(name):
    text = (UNITS / name).read_text()
    section = text.split("[Service]", 1)[1].split("[Install]", 1)[0]
    return [
        line
        for line in section.splitlines()
        if line and not line.startswith("#") and not line.startswith(PER_INSTANCE)
    ]


@pytest.mark.parametrize("program", ["salad-executor", "salad-guardian"])
def test_template_matches_the_single_unit_except_per_instance_paths(program):
    single = f"tessera-{program}.service"
    template = f"tessera-{program}@.service"
    assert _service_lines(template) == _service_lines(single)
    text = (UNITS / template).read_text()
    assert f"--config /etc/tessera/pairs/%i/{program}.json" in text
    assert f"--health-file /var/lib/tessera/health/{program}-%i.json" in text
    assert f"WorkingDirectory=/var/lib/tessera/pairs/%i/{program.split('-')[1]}" in text
    assert "WantedBy=tessera.target" in text


def test_the_pair_executor_starts_after_its_own_guardian():
    text = (UNITS / "tessera-salad-executor@.service").read_text()
    assert "After=network-online.target tessera-salad-guardian@%i.service" in text
