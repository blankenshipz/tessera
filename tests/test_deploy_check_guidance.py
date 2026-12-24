"""Next-step guidance for every deploy-check finding: the registry, the report and the text."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from tessera_control import deploy_check, deploy_check_cli, startup_checks
from tessera_control.deploy_check import Finding, Fix
from tessera_control.deploy_check_guidance import DOC, FALLBACK, GUIDANCE, canonical_id, lookup

SOURCE = Path(deploy_check.__file__).parent
CHECK_MODULES = (
    "deploy_state",
    "deploy_config",
    "deploy_smoke",
    "deploy_stored_state",
    "disk_guard",
    "startup_checks",
    "storage_backends",
    "research_data_config",
    "deploy_check_api",
)
CHECK_ID = re.compile(
    r'(?:Finding\(\s*|check_id\s*=\s*|CHECK_ID\s*=\s*)f?"([a-z_]+\.[^"]+)"',
)
CHECK_IDS = re.compile(r"CHECK_IDS\s*=\s*\(([^)]*)\)")


def _source_ids() -> set[str]:
    """Every check id literal in the check modules, before its placeholders are filled."""
    found: set[str] = set()
    for module in CHECK_MODULES:
        text = (SOURCE / f"{module}.py").read_text(encoding="utf-8")
        found.update(CHECK_ID.findall(text))
        for group in CHECK_IDS.findall(text):
            found.update(re.findall(r'"([^"]+)"', group))
    return found


def _report() -> dict:
    return deploy_check.build_report(
        [
            Finding("state.schema", "migrations", "fail", "pending"),
            Finding("disk.state", "disk", "warn", "low"),
            Finding("providers.file", "providers", "ok", "valid"),
            Finding("smoke.cpu", "smoke", "skipped", "not requested"),
        ]
    )


def test_every_check_id_in_the_source_has_guidance():
    found = _source_ids()
    assert len(found) >= 20  # a broken pattern must not pass
    expected: set[str] = set()
    for check_id in found:
        if check_id == "startup.{check.program}.{label}":
            expected.update(f"startup.{program}.N" for program in startup_checks.PROGRAMS)
        else:
            expected.add(re.sub(r"\{[^}]+\}", "N", check_id))
    assert expected == {item.key for item in GUIDANCE}


def test_keys_and_anchors_are_unique_and_text_is_public_safe():
    assert len({item.key for item in GUIDANCE}) == len(GUIDANCE)
    assert len({item.anchor for item in (*GUIDANCE, FALLBACK)}) == len(GUIDANCE) + 1
    for item in GUIDANCE:
        assert item.anchor == item.key.lower().replace(".", "")
    for item in (*GUIDANCE, FALLBACK):
        assert 0 < len(item.next_step) <= 240, item.key
        assert item.next_step.endswith("."), item.key
        assert "/" not in item.next_step, item.key


@pytest.mark.parametrize(
    ("check_id", "key"),
    [
        ("config.1.keys", "config.N.keys"),
        ("config.12.source_pin", "config.N.source_pin"),
        ("config.2.valid", "config.N.valid"),
        ("startup.serve.1", "startup.serve.N"),
        ("startup.salad-guardian.3", "startup.salad-guardian.N"),
        ("config.storage_backends", "config.storage_backends"),
        ("state.schema", "state.schema"),
        ("x.fail", "x.fail"),
    ],
)
def test_canonical_id(check_id, key):
    assert canonical_id(check_id) == key
    if check_id == "x.fail":
        assert lookup(check_id) is FALLBACK
    else:
        assert lookup(check_id).key == key


def test_report_lists_a_next_step_for_each_fail_and_warn_only():
    report = _report()
    assert [entry["id"] for entry in report["next_steps"]] == ["state.schema", "disk.state"]
    assert [entry["status"] for entry in report["next_steps"]] == ["fail", "warn"]
    for entry in report["next_steps"]:
        assert set(entry) == {"id", "status", "next_step", "doc"}
        assert entry["next_step"] == lookup(entry["id"]).next_step
        assert entry["doc"].startswith(f"{DOC}#")
    assert {"schema", "generated_at", "ready", "counts", "checks", "applied"} <= set(report)
    for check in report["checks"]:
        assert set(check) == {"id", "area", "status", "summary", "detail", "fix"}


def test_text_prints_next_under_failures_and_keeps_the_footer_last():
    lines = deploy_check.render_text(_report()).splitlines()
    assert lines[0] == "[FAIL] state.schema: pending"
    assert lines[1].startswith("       next: ") and f"{DOC}#stateschema" in lines[1]
    assert lines[2] == "[warn] disk.state: low"
    assert lines[3].startswith("       next: ")
    assert lines[4] == "[ok  ] providers.file: valid"
    assert lines[5] == "[skip] smoke.cpu: not requested"
    assert lines[6].startswith("NOT ready:") and len(lines) == 7

    fix = Fix("migrate", "run the migrations", automatic=True)
    fixed = deploy_check.build_report(
        [Finding("state.schema", "migrations", "fail", "pending", fix=fix)]
    )
    lines = deploy_check.render_text(fixed).splitlines()
    assert lines[1] == "       fix: run the migrations (--apply migrate)"
    assert lines[2].startswith("       next: ")
    assert lines[3].startswith("NOT ready:") and len(lines) == 4


def test_an_all_ok_report_has_no_next_steps_and_unchanged_text():
    report = deploy_check.build_report([Finding("state.schema", "migrations", "ok", "current")])
    assert report["next_steps"] == []
    assert deploy_check.render_text(report) == (
        "[ok  ] state.schema: current\nready: 1 ok, 0 warn, 0 fail, 0 skipped"
    )


def test_help_states_the_exit_statuses(capsys):
    parser = argparse.ArgumentParser()
    deploy_check_cli.add_parser(parser.add_subparsers(dest="command"))
    with pytest.raises(SystemExit) as stopped:
        parser.parse_args(["deploy-check", "--help"])
    assert stopped.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "Exit status: 0 when no check failed" in text
    assert "1 when at least one check failed" in text
    assert "2 when the command was refused before reporting" in text
