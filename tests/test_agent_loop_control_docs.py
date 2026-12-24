"""docs/agent-loop-troubleshooting.md lists exactly the codes the loop control routes answer."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

from tessera_control.agent_loop_control_api import router
from tessera_control.agent_loop_control_errors import CATALOG

ROOT = Path(__file__).parents[1]
NAME = "docs/agent-loop-troubleshooting.md"
TEXT = (ROOT / NAME).read_text(encoding="utf-8")


def _dev(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "dev" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_code_table_matches_the_catalog():
    rows = re.findall(r"^\| `([a-z_]+)` \| (\d{3}) \| (.+?) \| (.+?) \|$", TEXT, re.MULTILINE)
    assert rows == [(e.code, str(e.status), e.meaning, e.guidance) for e in CATALOG.values()]


def test_example_is_a_real_refusal():
    example = json.loads(re.search(r"```json\n(.*?)```", TEXT, re.DOTALL).group(1))
    entry = CATALOG[example["code"]]
    assert example["detail"] in entry.details
    assert example["guidance"] == entry.guidance


def test_every_route_is_listed():
    listed = set(re.findall(r"^\| `((?:GET|POST) /[^`]+)` \|", TEXT, re.MULTILINE))
    assert listed == {f"{method} {r.path}" for r in router.routes for method in r.methods}


def test_guide_is_public_safe():
    checker = _dev("check_private_details")
    assert checker.scan_text(NAME, TEXT, checker.load_denylist()) == []
    assert not re.search(r"https?://|\b\d{1,3}(?:\.\d{1,3}){3}\b|localhost|/workspace|/home/", TEXT)
    assert not re.search(r"Bearer [A-Za-z0-9_-]{8,}", TEXT)


def test_guide_links_resolve():
    checker = _dev("check_docs")
    assert checker.check(ROOT, [ROOT / NAME]) == []
