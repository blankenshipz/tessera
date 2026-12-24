"""Fragility of settings, canonical records, and the command line."""

from __future__ import annotations

import argparse
import ast
import copy
import json
import os
import random
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from trading_package import install_trading

import tessera_control as core
from tessera_control import research_modules
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_module_state import validate_module_config
from tessera_control.research_modules import reset_modules
from tessera_control.store import _connect, initialize_state, utc_now
from tessera_control.trading_plugins import run_trading_cli

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-stress" / "src")
)

import tessera_trading_stress  # noqa: E402
from tessera_trading_stress import (  # noqa: E402
    BreakRule,
    StressRefused,
    canonical_bytes,
    check_fragility,
    dated_scenario,
    flash_crash,
    library_digest,
    make_record,
    parse_library,
    pin_library,
    surprise_scenario,
    verify_record,
)
from tessera_trading_stress.cli import add_parser, main, stress_bundle  # noqa: E402

MODULE = "tessera.trading"


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(StressRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _row(report, name: str) -> dict:
    return next(row for row in report.settings if row["setting"] == name)


# -- fragility ----------------------------------------------------------------------------


def test_each_setting_moves_alone_by_a_fifth():
    settings = {"rate": 10.0, "count": 50, "few": 3, "one": 1, "short": -3}
    seen = []

    def evaluate(moved):
        seen.append(dict(moved))
        return 1.0

    report = check_fragility(settings, evaluate)
    assert seen[0] == settings
    assert len(seen) == 1 + 2 * len(settings)
    assert all(sum(moved[k] != settings[k] for k in settings) == 1 for moved in seen[1:])
    values = {row["setting"]: [m["value"] for m in row["moves"]] for row in report.settings}
    assert values["rate"] == [pytest.approx(8.0), pytest.approx(12.0)]
    assert values["count"] == [40, 60]
    # Whole numbers stay whole and always move.
    assert (values["few"], values["one"], values["short"]) == ([2, 4], [0, 2], [-2, -4])
    assert [m["move"] for m in report.settings[0]["moves"]] == ["-20%", "+20%"]
    assert report.fragile == ()


def test_settings_that_cannot_move_are_listed():
    settings = {"flag": True, "mode": "fast", "none": 0, "list": [1.0], "in": {"deep": 2.0}}
    report = check_fragility(settings, lambda moved: 1.0)
    assert {row["setting"]: row["reason"] for row in report.not_perturbed} == {
        "flag": "boolean",
        "mode": "not_numeric",
        "none": "zero",
        "list": "not_numeric",
    }
    assert [row["setting"] for row in report.settings] == ["in.deep"]


def test_an_evaluation_cannot_change_the_settings():
    settings = {"in": {"deep": 2.0}, "x": 1.0}
    before = copy.deepcopy(settings)

    def evaluate(moved):
        moved["in"]["deep"] = 99.0
        return 1.0

    check_fragility(settings, evaluate)
    assert settings == before


def test_the_default_rule_marks_a_steep_response_and_a_sign_flip():
    # -20% costs the first 20% of the metric, which is allowed, and the second 49%.
    assert check_fragility({"x": 10.0}, lambda s: s["x"]).fragile == ()
    steep = check_fragility({"x": 10.0}, lambda s: s["x"] ** 3)
    assert steep.fragile == ("x",)
    assert [m["broken"] for m in _row(steep, "x")["moves"]] == [True, False]
    flip = check_fragility({"x": 10.0}, lambda s: s["x"] - 9.0)
    assert "metric_sign_flip" in _row(flip, "x")["moves"][0]["reasons"]
    lower = check_fragility(
        {"x": 10.0}, lambda s: s["x"] ** 3, break_rule=BreakRule(higher_is_better=False)
    )
    assert [m["broken"] for m in _row(lower, "x")["moves"]] == [False, True]


def test_the_caller_can_supply_the_break_rule():
    report = check_fragility({"x": 10.0}, lambda s: s["x"], break_rule=lambda b, m: m < b)
    assert _row(report, "x")["moves"][0]["reasons"] == ["break_rule"]
    assert _row(report, "x")["moves"][1]["reasons"] == []

    def undecided(baseline, moved):
        raise ArithmeticError

    report = check_fragility({"x": 10.0}, lambda s: s["x"], break_rule=undecided)
    assert report.fragile == ("x",)


def test_an_exception_a_breach_or_a_bad_result_breaks_the_setting():
    def evaluate(moved):
        if moved["cap"] > 1.0:
            raise ValueError("over the cap")
        return {
            "metric": float("nan") if moved["nan"] > 1.0 else 1.0,
            "limit_breaches": ["gross"] if moved["gross"] > 1.0 else [],
            "broken": moved["said"] > 1.0,
        }

    settings = dict.fromkeys(("cap", "nan", "gross", "said", "calm"), 1.0)
    report = check_fragility(settings, evaluate)
    assert set(report.fragile) == {"cap", "nan", "gross", "said"}
    reasons = {row["setting"]: row["moves"][1]["reasons"] for row in report.settings}
    assert reasons["cap"] == ["evaluation_error"]
    assert reasons["nan"] == ["result_invalid"]
    assert reasons["gross"] == ["limit_breached"]
    assert reasons["said"] == ["reported_broken"]


def test_a_broken_baseline_fails_the_report():
    report = check_fragility({"x": 1.0}, lambda s: {"broken": True})
    assert report.outcome == "failed"
    assert report.settings == ()
    assert check_fragility({"x": 1.0}, lambda s: 1 / 0).outcome == "failed"


def test_a_report_is_labelled_and_repeats():
    first, again = (
        check_fragility({"b": 2.0, "a": 1}, lambda s: s["b"], label="resampled").as_dict()
        for _ in range(2)
    )
    assert canonical_bytes(first) == canonical_bytes(again)
    assert (first["label"], first["gate_verdict"]) == ("resampled", False)
    assert _code(check_fragility, {"a": 1}, lambda s: 1.0, label="real") == "label_invalid"
    assert _code(check_fragility, {"a": float("inf")}, lambda s: 1.0) == "not_canonical"


# -- records ------------------------------------------------------------------------------


def test_a_record_verifies_until_it_is_changed():
    record = make_record("demo", "synthetic", {"x": -0.0, "y": (1, 2)})
    assert record["gate_verdict"] is False
    assert record["payload"] == {"x": 0.0, "y": [1, 2]}
    assert b'"x":0.0' in canonical_bytes(record)
    again = json.loads(canonical_bytes(record))
    assert verify_record(again) == record["record_digest"]
    again["payload"]["x"] = 1.0
    assert _code(verify_record, again) == "record_digest_mismatch"


def test_a_record_is_never_unlabelled_or_a_verdict():
    assert _code(make_record, "demo", "real", {}) == "label_invalid"
    nested = {"results": [{"gate_verdict": True}]}
    assert _code(make_record, "demo", "synthetic", nested) == "gate_verdict_refused"
    claimed = {**make_record("demo", "synthetic", {}), "gate_verdict": True}
    assert _code(verify_record, claimed) == "gate_verdict_refused"
    assert _code(make_record, "demo", "synthetic", {"x": float("nan")}) == "not_canonical"
    assert _code(make_record, "demo", "synthetic", {1: "x"}) == "not_canonical"


# -- the command line ---------------------------------------------------------------------


def _bundle(**changes) -> dict:
    rng = random.Random(8)
    day, rows = date(2020, 1, 2), []
    while len(rows) < 90:
        if day.weekday() < 5:
            values = {f"N{i}": rng.gauss(0.0005, 0.01) for i in range(8)}
            rows.append({"session": day.isoformat(), "values": values})
        day += timedelta(days=1)
    library = pin_library([dated_scenario("march_2020"), flash_crash("2020-02-19", "2020-03-23")])
    return {
        "format": "tessera-trading-stress-run-v1",
        "seed": 7,
        "tape": {"kind": "returns", "rows": rows},
        "library": library,
        "library_digest": library["library_digest"],
        "resample": {"paths": 2, "length": 60},
        "faults": [
            {"kind": "stale_data"},
            {"kind": "missing_prices"},
            {"kind": "runaway_trading"},
        ],
        "fragility": True,
        **changes,
    }


class Instance:
    """A real instance state directory. Trading is installed, and off until ``enable``."""

    def __init__(self, tmp_path: Path) -> None:
        self.folder = tmp_path
        self.state = tmp_path / "state"
        self.database, _header = initialize_state(self.state)

    def _execute(self, sql: str, *values) -> None:
        connection = _connect(self.database)
        try:
            connection.execute(sql, values)
            connection.commit()
        finally:
            connection.close()

    def enable(self) -> None:
        """The row an approved ``data_only`` enable leaves behind."""
        item = research_modules.installed_module(MODULE)
        config, config_digest = validate_module_config(item["config_model"], {"mode": "data_only"})
        self._execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, ?, ?, ?, ?, 1, ?, 'test')""",
            MODULE,
            item["manifest"].module_version,
            item["digest"],
            json.dumps(config),
            config_digest,
            utc_now(),
        )

    def disable(self) -> None:
        self._execute("UPDATE research_module_state SET enabled=0 WHERE module_id=?", MODULE)

    def write(self, bundle: dict) -> str:
        path = self.folder / "bundle.json"
        path.write_text(json.dumps(bundle), "utf-8")
        return str(path)


@pytest.fixture
def instance(tmp_path, monkeypatch):
    """The module registry is global to the process, so it is emptied before and after."""
    reset_modules()
    reset_metric_categories()
    install_trading(monkeypatch)
    monkeypatch.delenv("TESSERA_STATE_DIR", raising=False)
    yield Instance(tmp_path)
    reset_modules()
    reset_metric_categories()


_KEPT = object()


def _stress(instance: Instance, capsys, bundle: dict, digest=_KEPT) -> tuple[int, str, str]:
    """Run the command. By default the digest passed is the library's own; ``None`` passes none."""
    argv = ["stress", "run", "--input", instance.write(bundle), "--state-dir", str(instance.state)]
    if digest is _KEPT:
        digest = bundle.get("library", {}).get("library_digest")
    if digest is not None:
        argv += ["--library-digest", digest]
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_command_prints_the_same_canonical_record_twice(instance, capsys):
    instance.enable()
    code, out, _ = _stress(instance, capsys, _bundle())
    assert code == 0
    assert _stress(instance, capsys, _bundle())[1] == out
    record = json.loads(out)
    verify_record(record)
    assert canonical_bytes(record).decode() + "\n" == out
    assert (record["label"], record["gate_verdict"]) == ("synthetic", False)
    payload = record["payload"]
    assert payload["engine"] == "reference"
    assert payload["failed"] == 0
    assert [(r["name"], r["label"], r["outcome"]) for r in payload["results"]] == [
        ("march_2020", "synthetic", "completed"),
        ("flash_crash_triple_cost", "synthetic", "completed"),
        ("resampled_0", "resampled", "completed"),
        ("resampled_1", "resampled", "completed"),
        ("stale_data", "synthetic", "passed"),
        ("missing_prices", "synthetic", "passed"),
        ("runaway_trading", "synthetic", "passed"),
    ]
    assert len(payload["fragility"]["settings"]) == 6


def test_a_run_of_resampled_paths_only_is_labelled_resampled(instance, capsys):
    instance.enable()
    bundle = _bundle(faults=[], fragility=False)
    del bundle["library"], bundle["library_digest"]
    code, out, _ = _stress(instance, capsys, bundle)
    assert (code, json.loads(out)["label"]) == (0, "resampled")


def test_the_command_exits_1_when_the_guard_stays_silent(instance, capsys):
    instance.enable()
    bundle = _bundle(settings={"max_lag_sessions": 100}, faults=[{"kind": "stale_data"}])
    code, out, _ = _stress(instance, capsys, bundle)
    assert code == 1
    result = json.loads(out)["payload"]["results"][-1]
    assert result["reasons"] == ["guard_did_not_fire", "kill_switch_did_not_fire"]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"library_digest": "0" * 64}, "library_digest_mismatch"),
        ({"format": "other"}, "bundle_invalid"),
        ({"extra": 1}, "object_invalid"),
        ({"seed": -1}, "number_invalid"),
        ({"settings": {"unknown": 1}}, "object_invalid"),
        ({"faults": [{"kind": "missing_prices", "names": 5}]}, "fault_invalid"),
        ({"faults": [{"kind": "missing_prices", "names": True}]}, "fault_invalid"),
        ({"faults": [{"kind": "stale_data", "expect_reasons": 5}]}, "fault_invalid"),
        ({"faults": [{"kind": "stale_data", "max_sessions_to_fire": 6}]}, "number_invalid"),
        ({"scored_days": 5}, "bundle_invalid"),
        (
            {"tape": {"kind": "returns", "rows": [{"session": "2023-01-03", "values": {}}]}},
            "holdout_sealed",
        ),
    ],
)
def test_the_command_refuses_bad_input(instance, capsys, changes, reason):
    instance.enable()
    code, out, err = _stress(instance, capsys, _bundle(**changes))
    assert (code, out) == (2, "")
    assert err.startswith(f"stress_run_invalid: {reason}")


def test_the_command_refuses_a_missing_file(instance, capsys):
    instance.enable()
    argv = ["stress", "run", "--input", str(instance.folder / "none.json")]
    assert main([*argv, "--state-dir", str(instance.state)]) == 2
    assert "stress_run_invalid" in capsys.readouterr().err


def test_the_command_needs_a_library_digest_from_outside_the_bundle(instance, capsys):
    instance.enable()
    bundle = _bundle()
    pin = bundle["library_digest"]
    code, out, err = _stress(instance, capsys, bundle, digest=None)
    assert (code, out) == (2, "")
    assert err.startswith("stress_run_invalid: library_digest_required")
    # The bundle's own digest is optional, but it may not disagree.
    del bundle["library_digest"]
    code, out, _ = _stress(instance, capsys, bundle, digest=pin)
    assert (code, json.loads(out)["payload"]["library_digest"]) == (0, pin)
    bundle["library_digest"] = "0" * 64
    code, _, err = _stress(instance, capsys, bundle, digest=pin)
    assert (code, "library_digest_mismatch" in err) == (2, True)
    # A digest without a library means that this is not the bundle that was meant.
    del bundle["library"], bundle["library_digest"]
    code, _, err = _stress(instance, capsys, bundle, digest=pin)
    assert (code, "bundle_invalid" in err) == (2, True)


def test_the_library_digest_may_come_before_the_verb(instance, capsys):
    instance.enable()
    path = instance.write(_bundle())
    pin = _bundle()["library_digest"]
    state = str(instance.state)
    before = ["stress", "--library-digest", pin, "--state-dir", state, "run", "--input", path]
    assert main(before) == 0
    capsys.readouterr()


def _scored_rows() -> list[list]:
    """120 weekdays in one fold. The rule picks the two crisis days."""
    day, rows = date(2020, 1, 2), []
    while len(rows) < 120:
        if day.weekday() < 5:
            rows.append([day.isoformat(), len(rows) / 1000, "f1"])
        day += timedelta(days=1)
    for row in rows:
        if row[0] in ("2020-03-12", "2020-03-16"):
            row[1] = 9.0
    return rows


def _surprise_bundle(edit=None, **changes) -> tuple[dict, str]:
    """A bundle of surprise days and the digest noted when they were pinned. ``edit`` then changes
    the selection, and the file is pinned again, as someone adding a day would do."""
    library = pin_library([surprise_scenario(_scored_rows())])
    kept = library["library_digest"]
    if edit is not None:
        edit(library["scenarios"][0]["selection"])
        library["library_digest"] = library_digest(library)
        parse_library(library)  # nothing inside the file gives the edit away
    bundle = _bundle(library=library, library_digest=library["library_digest"], **changes)
    return {**bundle, "faults": [], "fragility": False}, kept


def _bump_counts(selection: dict) -> None:
    selection["source_counts"]["f1"] = 250  # the rule would now pick three days
    selection["picked"].append({"fold": "f1", "date": "2020-01-02", "score": 0.0})


def _swap_day(selection: dict) -> None:
    selection["picked"][1]["date"] = "2020-03-20"


@pytest.mark.parametrize("edit", [_bump_counts, _swap_day])
def test_a_hand_edited_surprise_day_is_refused(instance, capsys, edit):
    instance.enable()
    bundle, kept = _surprise_bundle(edit)
    code, out, err = _stress(instance, capsys, bundle, digest=kept)
    assert (code, out) == (2, "")
    assert err.startswith("stress_run_invalid: library_digest_mismatch")
    # Even with the edited file's own digest passed, the scored days give it away.
    bundle["scored_days"] = _scored_rows()
    code, out, err = _stress(instance, capsys, bundle, digest=bundle["library_digest"])
    assert (code, out) == (2, "")
    assert err.startswith("stress_run_invalid: selection_not_from_rule")


def test_surprise_days_run_with_the_right_digest_and_rows(instance, capsys):
    instance.enable()
    bundle, kept = _surprise_bundle()
    code, out, _ = _stress(instance, capsys, bundle, digest=kept)
    assert (code, json.loads(out)["payload"]["surprise_check"]) == (0, "library_digest")
    bundle["scored_days"] = _scored_rows()
    code, out, _ = _stress(instance, capsys, bundle, digest=kept)
    payload = json.loads(out)["payload"]
    assert (code, payload["surprise_check"]) == (0, "scored_days")
    days = [day["session"] for day in payload["results"][0]["detail"]["surprise_days"]]
    assert days == ["2020-03-12", "2020-03-16"]
    bundle["scored_days"][0][1] = 0.5
    code, _, err = _stress(instance, capsys, bundle, digest=kept)
    assert (code, "selection_source_mismatch" in err) == (2, True)


def test_scored_days_without_surprise_days_are_refused(instance, capsys):
    instance.enable()
    code, _, err = _stress(instance, capsys, _bundle(scored_days=_scored_rows()))
    assert (code, "bundle_invalid" in err) == (2, True)


def test_a_fault_in_a_bundle_can_demand_a_reason(instance, capsys):
    instance.enable()
    fault = {"kind": "stale_data", "expect_reasons": ["stale_data"], "max_sessions_to_fire": 2}
    code, out, _ = _stress(instance, capsys, _bundle(faults=[fault]))
    assert code == 0
    required = json.loads(out)["payload"]["results"][-1]["detail"]["required"]
    assert required == {"reasons": ["stale_data"], "max_sessions_to_fire": 2}
    fault["expect_reasons"] = ["missing_prices"]
    code, out, _ = _stress(instance, capsys, _bundle(faults=[fault]))
    result = json.loads(out)["payload"]["results"][-1]
    assert (code, result["reasons"]) == (1, ["guard_fired_for_another_reason"])


# -- the module gate ----------------------------------------------------------------------


def _core_parser() -> argparse.ArgumentParser:
    """The command mounted the way core's ``add_trading_cli`` mounts it."""
    root = argparse.ArgumentParser(prog="tessera")
    trading = root.add_subparsers(dest="command", required=True).add_parser("trading")
    add_parser(trading.add_subparsers(dest="trading_area", required=True))
    return root


def test_the_mounted_command_runs_when_trading_is_enabled(instance, capsys):
    instance.enable()
    bundle = _bundle()
    argv = ["stress", "run", "--input", instance.write(bundle)]
    argv += ["--library-digest", bundle["library_digest"], "--state-dir", str(instance.state)]
    assert run_trading_cli(_core_parser().parse_args(["trading", *argv])) == 0
    mounted = capsys.readouterr().out
    assert main(argv) == 0
    assert capsys.readouterr().out == mounted
    verify_record(json.loads(mounted))


def test_the_instance_may_come_from_the_environment(instance, capsys, monkeypatch):
    instance.enable()
    bundle = _bundle()
    argv = ["stress", "run", "--input", instance.write(bundle)]
    argv += ["--library-digest", bundle["library_digest"]]
    monkeypatch.setenv("TESSERA_STATE_DIR", str(instance.state))
    assert main(argv) == 0
    monkeypatch.delenv("TESSERA_STATE_DIR")
    monkeypatch.chdir(instance.state)
    assert main(argv) == 0
    capsys.readouterr()


def _refused_as_disabled(argv: list[str], capsys) -> None:
    for call in (
        lambda: main(argv),
        lambda: run_trading_cli(_core_parser().parse_args(["trading", *argv])),
    ):
        assert call() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith("trading_module_disabled: ")


def test_an_instance_without_trading_enabled_refuses(instance, capsys):
    path, state = instance.write(_bundle()), str(instance.state)
    before = ["stress", "--state-dir", state, "run", "--input", path]
    after = ["stress", "run", "--input", path, "--state-dir", state]
    for argv in (before, after):
        _refused_as_disabled(argv, capsys)  # never enabled
    # Enabled and then switched off. Core never drops a module from a running process here, and the
    # command always starts a new one, so the registry is emptied as a new process would find it.
    instance.enable()
    assert _stress(instance, capsys, _bundle())[0] == 0
    instance.disable()
    reset_modules()
    for argv in (before, after):
        _refused_as_disabled(argv, capsys)


def test_a_missing_instance_refuses_whatever_this_process_has_loaded(instance, capsys):
    instance.enable()
    assert _stress(instance, capsys, _bundle())[0] == 0
    missing = str(instance.state / "no-instance")
    argv = ["stress", "run", "--input", instance.write(_bundle()), "--state-dir", missing]
    _refused_as_disabled(argv, capsys)


# -- a fresh interpreter ------------------------------------------------------------------


def _python(arguments: list[str], cwd: Path, **environment) -> subprocess.CompletedProcess:
    sources = [Path(module.__file__).parents[1] for module in (tessera_trading_stress, core)]
    env = {name: value for name, value in os.environ.items() if name != "TESSERA_STATE_DIR"}
    env["PYTHONPATH"] = os.pathsep.join([*map(str, sources), env.get("PYTHONPATH", "")])
    return subprocess.run(
        [sys.executable, *arguments],
        capture_output=True,
        cwd=cwd,
        env={**env, **environment},
        timeout=120,
    )


def test_python_dash_m_does_not_skip_the_module_check(instance, tmp_path):
    arguments = ["-m", "tessera_trading_stress.cli", "stress", "run"]
    arguments += ["--input", instance.write(_bundle())]
    empty = tmp_path / "empty"
    empty.mkdir()
    instance.enable()
    instance.disable()
    for environment in ({}, {"TESSERA_STATE_DIR": str(instance.state)}):
        done = _python(arguments, empty, **environment)
        assert (done.returncode, done.stdout) == (2, b"")
        assert done.stderr.startswith(b"trading_module_disabled: the trading module is not enabled")
    assert list(empty.iterdir()) == []


def test_the_record_does_not_depend_on_the_hash_seed(tmp_path):
    bundle = _bundle()
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle), "utf-8")
    script = """
import sys
from pathlib import Path
from tessera_trading_stress.cli import stress_bundle
from tessera_trading_stress.record import canonical_bytes, parse_json
bundle = parse_json(Path(sys.argv[1]).read_text("utf-8"))
sys.stdout.buffer.write(canonical_bytes(stress_bundle(bundle, library_digest=sys.argv[2])))
"""
    here = canonical_bytes(stress_bundle(bundle, library_digest=bundle["library_digest"]))
    for seed in ("1", "2"):
        arguments = ["-c", script, str(path), bundle["library_digest"]]
        done = _python(arguments, tmp_path, PYTHONHASHSEED=seed)
        assert done.returncode == 0, done.stderr
        assert done.stdout == here


def test_the_package_imports_only_the_standard_library_and_no_network():
    allowed = set(sys.stdlib_module_names) - {"socket", "ssl", "http", "urllib", "asyncio"}
    for path in Path(tessera_trading_stress.__file__).parent.glob("*.py"):
        for node in ast.parse(path.read_text("utf-8")).body:
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            assert {name.split(".")[0] for name in names} <= allowed, path.name
