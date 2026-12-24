"""Trading evaluation: the record, its digest and labels, the CLI and the package's imports."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import random
import sys
import tomllib
import types
from datetime import date, timedelta
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-evaluation"
sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-evaluation" / "src"),
)

from tessera_trading_evaluation import (  # noqa: E402
    EVIDENCE_CLASSES,
    MIXED_EVIDENCE,
    REPORT_ORDER,
    EvaluationRefused,
    build_record,
    build_section,
    canonical_bytes,
    digest,
    evaluation_views,
    seal,
)
from tessera_trading_evaluation import cli as evaluation_cli  # noqa: E402

from tessera_control import research_modules, scoring_harness, trading_plugins  # noqa: E402
from tessera_control.store import initialize_state  # noqa: E402

VERDICT_WORDS = ("verdict", "passed", "pass", "gate", "decision", "approved")


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(EvaluationRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _day(index: int) -> str:
    return (date(2024, 1, 1) + timedelta(days=index)).isoformat()


def _view_rows(sessions=60, names=12, **extra):
    rng = random.Random(5)
    return [
        {
            "date": _day(t),
            "return_date": _day(t + 1),
            "instrument": f"N{i:02d}",
            "score": rng.random(),
            "forward_return": rng.gauss(0, 0.01),
            "market_cap": 100 + i,
            "dollar_volume": 10 + i,
            **extra,
        }
        for t in range(sessions)
        for i in range(names)
    ]


def _factor_rows(sessions=62, names=12):
    rng = random.Random(6)
    return [
        {
            "date": _day(t),
            "instrument": f"N{i:02d}",
            "return": rng.gauss(0, 0.01),
            "market_cap": rng.uniform(50, 150),
            "known_at": f"{_day(t)}T22:00:00Z",
        }
        for t in range(sessions)
        for i in range(names)
    ]


def _payload():
    losses = [{"date": _day(0), "instrument": "A", "loss": 1.0}]
    return {
        "evidence_class": "replay",
        "views": {"rows": _view_rows(), "quantile": 0.25},
        "controls": {
            "factor_rows": _factor_rows(),
            "decision_time": "2025-01-01T00:00:00Z",
            "windows": {
                "momentum_lookback": 5,
                "momentum_skip": 2,
                "reversal_lookback": 2,
                "volatility_lookback": 3,
            },
        },
        "cohorts": {"rows": _view_rows(), "returns": [0.1, -0.1], "ic": [0.01, 0.03]},
        "relative_skill": {"contestants": {"a": losses, "b": losses}, "traded": {"a": losses}},
    }


def _keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


@pytest.fixture(scope="module")
def views():
    return evaluation_views(_view_rows(sessions=3), quantile=0.25)


# -- record -------------------------------------------------------------------------------


def test_the_vocabulary_is_cores():
    assert EVIDENCE_CLASSES == scoring_harness.EVIDENCE_CLASSES
    assert MIXED_EVIDENCE == scoring_harness.MIXED_EVIDENCE


def test_canonical_bytes_and_digest():
    assert canonical_bytes({"b": [1.5, None], "a": "é"}) == b'{"a":"\\u00e9","b":[1.5,null]}'
    assert canonical_bytes({"x": 1, "y": {"p": 1, "q": 2}}) == canonical_bytes(
        {"y": {"q": 2, "p": 1}, "x": 1}
    )
    assert digest({"a": 1}) == hashlib.sha256(b'{"a":1}').hexdigest()
    for bad in (float("nan"), float("inf"), object(), {1: "a"}, {"a": [{2: 3}]}):
        assert _code(canonical_bytes, bad) == "not_canonical"


def test_the_record_is_sealed_labelled_and_deterministic(views):
    record = build_record({"views": views}, evidence_class="replay")
    assert record["kind"] == "evaluation_record" and record["descriptive"] is True
    assert record["evidence_class"] == "replay"
    assert record["synthetic"] is False and "label" not in record
    assert record["report_order"] == list(REPORT_ORDER)
    assert record["sections_absent"] == ["controls", "cohorts", "relative_skill"]
    sealed = seal(record)
    assert sealed["sha256"] == hashlib.sha256(canonical_bytes(record)).hexdigest()

    rows = _view_rows(sessions=3)
    random.Random(1).shuffle(rows)
    rows = [dict(reversed(row.items())) for row in rows]
    again = {"views": evaluation_views(rows, quantile=0.25)}
    assert seal(build_record(again, evidence_class="replay")) == sealed
    other = build_record({"views": views}, evidence_class="live")
    assert digest(other) != sealed["sha256"]


def test_a_record_cannot_be_built_without_the_views_in_order(views):
    ordered = views["views"]
    for changed, code in (
        ([ordered[1], ordered[0], ordered[2]], "report_order_violated"),
        (ordered[1:], "report_view_missing"),
        (None, "report_view_missing"),
    ):
        sections = {"views": {**views, "views": changed}}
        assert _code(build_record, sections, evidence_class="live") == code
        assert _code(build_section, "views", sections["views"], evidence_class="live") == code
    assert _code(build_record, {"cohorts": {}}, evidence_class="live") == "report_view_missing"


def test_evidence_classes_are_required_and_never_mixed(views):
    def code(sections, evidence_class="live"):
        return _code(build_record, sections, evidence_class=evidence_class)

    assert code({"views": views}, None) == "evidence_class_missing"
    assert code({"views": views}, "paper") == "evidence_class_invalid"
    assert code({"views": {**views, "evidence_class": "replay"}}) == "mixed_evidence_class"
    nested = {"ic_stability": {"evidence_class": "revised"}}
    assert code({"views": views, "cohorts": nested}) == "mixed_evidence_class"
    same = {"views": {**views, "evidence_class": "live"}}
    assert build_record(same, evidence_class="live")["evidence_class"] == "live"


def test_synthetic_input_labels_the_whole_record(views):
    flagged = build_record({"views": views}, evidence_class="replay", synthetic=True)
    assert flagged["synthetic"] is True and flagged["label"] == "synthetic"
    inside = evaluation_views(_view_rows(sessions=3, synthetic=True), quantile=0.25)
    record = build_record({"views": inside}, evidence_class="replay")
    assert record["synthetic"] is True and record["label"] == "synthetic"


def test_verdicts_and_unknown_sections_are_refused(views):
    for word in VERDICT_WORDS:
        sections = {"views": views, "controls": {"alpha": {word: True}}}
        assert _code(build_record, sections, evidence_class="live") == "verdict_refused"
    extra = {"views": views, "gate_card": {}}
    assert _code(build_record, extra, evidence_class="live") == "section_unknown"


def test_a_full_record_carries_no_verdict_field():
    record = evaluation_cli.evaluate("record", _payload())["record"]
    assert record["sections_absent"] == []
    assert not set(_keys(record)) & set(VERDICT_WORDS)
    controls = record["controls"]
    assert controls["strategy_source"] == REPORT_ORDER[0]
    assert controls["controls"]["sector"]["status"] == "control_unavailable"
    assert controls["controls_complete"] is False


# -- CLI ----------------------------------------------------------------------------------


@pytest.fixture
def enabled(monkeypatch):
    """The trading module on this instance; tests switch it off with ``enabled["on"] = False``."""
    state = {"on": True}
    monkeypatch.setattr(trading_plugins, "configure_for_state", lambda *a, **k: None)
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: state["on"])
    return state


def _run(action: str, path: Path) -> int:
    parser = argparse.ArgumentParser()
    evaluation_cli.add_parser(parser.add_subparsers(required=True))
    arguments = parser.parse_args(["evaluation", action, "--input", str(path)])
    return trading_plugins.run_trading_cli(arguments)


def _write(path: Path, payload) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_the_entry_point_names_the_parser():
    project = tomllib.loads((PKG / "pyproject.toml").read_text("utf-8"))["project"]
    assert project["name"] == "tessera-trading-evaluation"
    assert project["dependencies"] == []
    assert project["optional-dependencies"] == {
        "probabilistic": ["tessera-control", "tessera-trading-forecast"]
    }
    assert project["entry-points"] == {
        "tessera.trading.cli": {"evaluation": "tessera_trading_evaluation.cli:add_parser"}
    }


@pytest.mark.parametrize("action", ["views", "controls", "cohorts", "relative-skill", "record"])
def test_each_verb_prints_a_sealed_result(action, enabled, tmp_path, capsys):
    payload = _payload()
    if action != "record":
        payload = {"evidence_class": "replay", **payload[action.replace("-", "_")]}
    if action == "controls":
        payload["strategy"] = [{"date": _day(t), "value": t % 5 / 100} for t in range(1, 60)]
    path = _write(tmp_path / "input.json", payload)
    assert _run(action, path) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sha256"] == digest(out["record"])
    assert out["record"]["evidence_class"] == "replay"
    full = action == "record"
    assert out["record"]["kind"] == ("evaluation_record" if full else "evaluation_section")
    assert out["record"].get("complete_report") is (None if full else False)


@pytest.mark.parametrize("action", ["views", "controls", "cohorts", "relative-skill", "record"])
def test_every_verb_refuses_while_the_module_is_disabled(action, enabled, tmp_path, capsys):
    enabled["on"] = False
    # Refused before the input is read: the file does not exist.
    assert _run(action, tmp_path / "absent.json") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("trading_module_disabled:")


def _refused_for_state(state: Path, tmp_path: Path, capsys) -> str:
    """The refusal of a valid request on ``state``, which nothing here patches."""
    path = _write(tmp_path / "input.json", {"evidence_class": "live", "returns": [0.1]})
    arguments = ["evaluation", "--state-dir", str(state), "cohorts", "--input", str(path)]
    assert evaluation_cli.main(arguments) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("trading_module_disabled:")
    return captured.err


def test_a_real_instance_without_the_module_is_refused(tmp_path, capsys):
    research_modules.reset_modules()  # whatever another test registered in this process
    database, _ = initialize_state(tmp_path / "state")
    before = database.read_bytes()
    assert "is not enabled" in _refused_for_state(tmp_path / "state", tmp_path, capsys)
    assert database.read_bytes() == before
    assert "is not enabled" in _refused_for_state(tmp_path / "absent", tmp_path, capsys)
    assert not (tmp_path / "absent").exists()


def test_an_unreadable_instance_is_refused(tmp_path, capsys):
    research_modules.reset_modules()
    database, _ = initialize_state(tmp_path / "state")
    database.write_bytes(b"not a database" * 1000)
    assert "cannot be read" in _refused_for_state(tmp_path / "state", tmp_path, capsys)


def test_a_control_plane_that_fails_to_import_is_refused(tmp_path, capsys, monkeypatch):
    def broken(name):
        raise RuntimeError(name)

    module = types.ModuleType("tessera_control.trading_plugins")
    module.__getattr__ = broken  # not an ImportError
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert "is unavailable" in _refused_for_state(tmp_path, tmp_path, capsys)


def test_cli_refusals_exit_2_with_a_code(enabled, tmp_path, capsys):
    def refused(payload, action="cohorts") -> str:
        path = tmp_path / "input.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            _write(path, payload)
        assert _run(action, path) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        return captured.err.split(":")[0]

    live = {"evidence_class": "live"}
    assert refused({"returns": [0.1]}) == "evidence_class_missing"
    assert refused(live) == "input_invalid"
    assert refused({**live, "returns": [0.1], "windw": 3}) == "input_invalid"
    assert refused({**live, "returns": [0.1], "equity": [1]}) == "input_invalid"
    assert refused({**live, "returns": [0.1], "ic_window": 3}) == "input_invalid"
    assert refused({**live, "synthetic": "no", "returns": [0.1]}) == "input_invalid"
    assert refused("[]") == "input_invalid"
    assert refused("{") == "input_invalid"
    assert refused('{"ic": [1], "ic": [2]}') == "input_invalid"
    assert refused('{"evidence_class": "live", "returns": [NaN]}') == "value_invalid"
    huge = "1" + "0" * 400  # valid JSON, too large for a float
    assert refused(f'{{"evidence_class": "live", "returns": [{huge}]}}') == "value_invalid"
    assert refused(live, "record") == "input_invalid"
    tagged = _view_rows(sessions=2, evidence_class="replay")
    assert refused({**live, "rows": tagged, "quantile": 0.25}, "views") == "mixed_evidence_class"
    assert _run("views", tmp_path / "absent.json") == 2
    assert capsys.readouterr().err.startswith("input_unreadable:")


# -- imports ------------------------------------------------------------------------------


def _imports(nodes) -> set[tuple[str, str | None]]:
    found = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            found |= {(item.name, None) for item in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            found |= {(node.module, item.name) for item in node.names}
    return found


def _import_time(tree):
    """Every node that runs on import: all but the bodies of functions."""
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))


def test_the_package_imports_only_the_standard_library_and_public_core_names():
    allowed = {*sys.stdlib_module_names, "tessera_stats", "tessera_trading_evaluation"}
    # The optional peer of the "probabilistic" extra, for the one module that needs it.
    peers = {"probabilistic.py": {"tessera_trading_forecast"}}
    files = sorted((PKG / "src").rglob("*.py"))
    assert {"views.py", "factors.py", "controls.py", "cohorts.py"} <= {f.name for f in files}
    core = {}
    for path in files:
        tree = ast.parse(path.read_text("utf-8"))
        for module, _ in _imports(_import_time(tree)):
            root = module.split(".")[0]
            assert root in allowed | peers.get(path.name, set()), f"{path.name} imports {module}"
        for module, name in _imports(ast.walk(tree)):
            if module.split(".")[0] not in allowed | peers.get(path.name, set()):
                core.setdefault(path.name, set()).add((module, name))
    assert core == {
        "cli.py": {
            ("tessera_control.trading_plugins", "configure_for_state"),
            ("tessera_control.trading_plugins", "trading_enabled"),
        }
    }
