"""``docs/campaign-status.md`` says what ``campaign_status_guide`` says (no app, no DB).

Every block between ``status-guide`` markers is rendered here from the module's own tables and
compared, so a code or a sentence that changes in the module must change in the document. To
update the document, put ``blocks()[name]`` between that block's markers."""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

from tessera_control import campaign_status_guide as guide
from tessera_control.campaign_status_guide import Guide
from tessera_control.research_experiment_commands import STATUSES as EXPERIMENT_STATUSES

ROOT = Path(__file__).parents[1]
DOC = ROOT / "docs/campaign-status.md"
STUCK = ROOT / "docs/campaign-stuck.md"
BLOCK = re.compile(
    r"<!-- status-guide:begin ([a-z-]+) -->\n(.*?)\n<!-- status-guide:end -->", re.DOTALL
)
COMMAND = re.compile(r"tessera campaign .*")
# Three steps that many codes share: the document gives them once, in a section of their own.
SETTLE = guide._RECONCILE
SETTLE_LINK = "[Settle the unknown outcome](#settle-an-unknown-outcome)."

TABLES: dict[str, Iterable[tuple[str, Guide]]] = {
    "campaign-status": guide.CAMPAIGN_STATUS.items(),
    "needs-you": guide.PENDING_KIND.items(),
    "stage-status": guide.STAGE_STATUS.items(),
    "attempt-status": guide.ATTEMPT_STATUS.items(),
    "stage-waits": guide.STAGE_WAIT.items(),
    "held-codes": guide.HELD_CODE.items(),
    "stop-reasons": guide.STOP_REASON_PREFIX,
    "failures": guide.FAILURE_FAMILY,
    "failures-settled": guide.FAILURE_SETTLED.items(),
}

# The campaign of the document's example.
EXAMPLE_CAMPAIGN = {
    "id": "cmp_example",
    "project_id": "project_example",
    "status": "blocked",
    "revision": 14,
    "budget_cap_cents": 500,
    "held_cents": 100,
    "settled_cents": 25,
    "spec": {
        "stages": [
            {"key": "train", "inputs": []},
            {"key": "eval", "inputs": [{"kind": "stage", "stage": "train"}]},
        ]
    },
}
EXAMPLE_STAGES = {
    "campaign_id": "cmp_example",
    "paused": False,
    "as_of": "2026-01-02T10:02:11Z",
    "stages": [
        {
            "stage_key": "train",
            "status": "blocked_unknown",
            "latest_attempt": {
                "attempt": 2,
                "status": "unknown",
                "failure_class": "observed_unknown",
            },
        },
        {"stage_key": "eval", "status": "pending", "latest_attempt": None},
    ],
}


def every_guide() -> Iterator[Guide]:
    """Every guide a summary can take a next step from."""
    for rows in TABLES.values():
        yield from (found for _, found in rows)
    for reason in (*guide._STAGE_REASONS, "holdout_spent:not_started"):
        yield guide.explain_stop_reason(f"stage_failed:train:{reason}")
    yield guide.explain_failure("not_a_known_class")
    yield guide._UNEXPLAINED_BLOCK
    yield from (Guide("unknown", "", steps) for steps in guide.OTHER_STEPS)


def commands() -> list[str]:
    """Every command template in any next step, as written in the module."""
    steps = (step for found in every_guide() for step in found.next_step.split("\n"))
    return sorted({match[0] for step in steps if (match := COMMAND.search(step))})


def filled(text: str) -> str:
    """The text with every value left for the operator: ``{campaign_id}`` is ``<campaign-id>``."""
    return text.format_map(guide._Values())


def _prose(text: str) -> str:
    # A bare <placeholder> would be read as an HTML tag.
    return re.sub(r"(<[a-z-]+>)", r"`\1`", filled(text)).replace("|", "\\|")


def _sentence(text: str) -> str:
    text = text[:1].upper() + text[1:]
    return text if text.endswith(".") else text + "."


def _next(steps: str) -> str:
    """The steps in one cell; a command is named only, its options are in ``commands``."""
    cell = []
    for step in steps.replace(SETTLE, SETTLE_LINK).split("\n"):
        match = COMMAND.search(step)
        if match:
            verb = " ".join(match[0].split()[:3])
            step = f"{_prose(step[: match.start()])}`{verb}`"
        elif step != SETTLE_LINK:
            step = _prose(step)
        cell.append(_sentence(step))
    return " ".join(cell)


def _table(rows: Iterable[tuple[str, Guide]]) -> str:
    """One row per guide, in the table's order; codes with the same guide share a row."""
    codes: dict[Guide, list[str]] = {}
    for code, found in rows:
        codes.setdefault(found, []).append(f"`{code}`")
    lines = ["| code | state | meaning | next step |", "|---|---|---|---|"]
    for found, names in codes.items():
        meaning = _sentence(_prose(found.summary))
        cells = (", ".join(names), f"`{found.state}`", meaning, _next(found.next_step))
        lines.append(f"| {' | '.join(cells)} |")
    return "\n".join(lines)


def _settle() -> str:
    lines = []
    for number, step in enumerate(filled(SETTLE).split("\n"), 1):
        match = COMMAND.search(step)
        shown = step if match is None else f"{step[: match.start()]}`{match[0]}`"
        lines.append(f"{number}. {shown}")
    return "\n".join(lines)


def blocks() -> dict[str, str]:
    example = guide.render_text(guide.summarize_campaign(EXAMPLE_CAMPAIGN, EXAMPLE_STAGES))
    return {
        "example": f"```text\n{example}\n```",
        **{name: _table(rows) for name, rows in TABLES.items()},
        "settle": _settle(),
        "commands": "```text\n" + "\n".join(map(filled, commands())) + "\n```",
    }


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "dev" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_document_has_each_block_once():
    names = [name for name, _ in BLOCK.findall(DOC.read_text())]
    assert sorted(names) == sorted(blocks())
    assert DOC.read_text().count("status-guide:") == 2 * len(names)


@pytest.mark.parametrize("name", blocks())
def test_each_block_is_the_modules(name):
    assert dict(BLOCK.findall(DOC.read_text()))[name] == blocks()[name]


def test_every_state_is_listed():
    text = DOC.read_text()
    for state in guide.STATES:
        assert f"`{state}`" in text, state


def test_the_experiment_table_covers_each_version_status():
    section = DOC.read_text().split("\n## Experiment versions\n")[1].split("\n## ")[0]
    assert set(re.findall(r"^\| `([a-z]+)` \|", section, re.MULTILINE)) == EXPERIMENT_STATUSES


def test_the_document_is_linked_and_its_links_resolve():
    checker = _load("check_docs")
    assert "campaign-status.md" in checker.links(STUCK.read_text())
    assert checker.check(ROOT, [DOC, STUCK]) == []


def test_the_document_holds_no_private_detail():
    text = DOC.read_text()
    assert _load("check_private_details").scan_text("docs/campaign-status.md", text) == []
    assert not re.search(r"/(?:home|Users|root|workspace|tmp)/", text)
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
    # Synthetic ids only: no generated id or digest.
    assert not re.search(r"[0-9a-f]{16,}", text)
    assert set(re.findall(r"\b(?:cmp|project|grant)_\w+", text)) <= {
        "cmp_example",
        "project_example",
        "grant_id",  # the field's name, not an id
    }
