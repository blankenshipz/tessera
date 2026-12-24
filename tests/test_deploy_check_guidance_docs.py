"""The deploy-check docs state the same guidance the command prints, and nothing it does not."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

from tessera_control.cli import main
from tessera_control.deploy_check_guidance import DOC, FALLBACK, GUIDANCE, next_steps

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location("check_docs", ROOT / "dev/check_docs.py")
docs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(docs)

PAGE = (ROOT / DOC).read_text(encoding="utf-8")
REFERENCE = (ROOT / "docs/deploy-check.md").read_text(encoding="utf-8")


def _norm(text: str) -> str:
    return " ".join(text.split())


def _sections() -> dict[str, str]:
    """Each heading's own text, by heading title without backticks."""
    parts = re.split(r"^#{1,6} (.+)$", PAGE, flags=re.MULTILINE)
    return {title.strip("`"): body for title, body in zip(parts[1::2], parts[2::2], strict=True)}


def test_every_guidance_anchor_is_a_heading_in_the_troubleshooting_page():
    found = docs.anchors(PAGE)
    assert {item.anchor for item in (*GUIDANCE, FALLBACK)} <= found


def test_the_page_states_each_next_step_verbatim():
    sections = _sections()
    for item in GUIDANCE:
        assert _norm(item.next_step) in _norm(sections[item.key]), item.key
    assert _norm(FALLBACK.next_step) in _norm(sections["Unlisted checks"])
    # The JSON example is what the report really holds.
    example = json.loads(re.search(r"```json\n(.*?)```", PAGE, re.DOTALL)[1])
    assert example == next_steps(example)


def test_the_page_lists_no_check_the_code_does_not_report():
    headings = re.findall(r"^### `([^`]+)`$", PAGE, re.MULTILINE)
    assert headings == [item.key for item in GUIDANCE]


def test_the_reference_table_names_every_check_id():
    rows = "\n".join(line for line in REFERENCE.splitlines() if line.startswith("| `"))
    for item in GUIDANCE:
        assert f"`{item.key}`" in rows, item.key


def test_the_reference_page_links_the_troubleshooting_page_and_names_next_steps():
    assert "deploy-check-troubleshooting.md" in docs.links(REFERENCE)
    assert "`next_steps`" in REFERENCE


def test_the_command_reports_next_steps_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tessera", "deploy-check", "--format", "json"])
    assert main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["next_steps"] == []
    assert {check["id"]: check["status"] for check in report["checks"]} == {"smoke.cpu": "skipped"}

    argv = ["tessera", "deploy-check", "--providers-file", str(tmp_path / "missing.json")]
    monkeypatch.setattr("sys.argv", [*argv, "--format", "json"])
    assert main() == 1
    report = json.loads(capsys.readouterr().out)
    assert [entry["id"] for entry in report["next_steps"]] == ["providers.file"]
    assert report["next_steps"][0]["doc"] == f"{DOC}#providersfile"

    monkeypatch.setattr("sys.argv", argv)
    assert main() == 1
    lines = capsys.readouterr().out.splitlines()
    assert sum(line.startswith("       next: ") for line in lines) == 1
