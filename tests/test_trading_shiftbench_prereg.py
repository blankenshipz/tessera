"""Trading shift benchmark: the pre-registration has no defaults and is pinned by digest."""

from __future__ import annotations

import argparse
import copy
import dataclasses
import hashlib
import json
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packages" / "tessera-trading-shiftbench"
for _name in ("tessera-trading-shiftbench", "tessera-trading-panel"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel import PanelRefused, Shift, SynthSpec  # noqa: E402
from tessera_trading_panel.synth import ARMS  # noqa: E402
from tessera_trading_shiftbench import (  # noqa: E402
    D_PAIR_CHOICES,
    D_TYPE_CHOICES,
    PREREG_FORMAT,
    Prereg,
    ShiftBenchRefused,
    canonical_bytes,
    load_pinned,
    parse_prereg,
    prereg_digest,
    write_pinned,
)
from tessera_trading_shiftbench.cli import add_parser  # noqa: E402
from tessera_trading_shiftbench.runlog import GENESIS, RunLog  # noqa: E402

# Test values only: none is a proposal for the real pre-registration.
VALID = {
    "format": PREREG_FORMAT,
    "seed": 7,
    "sessions": 120,
    "names": 16,
    "panel_ic": 0.1,
    "panel_half_life": 6.0,
    "panel_phi": 0.8,
    "panel_reducible_share": 0.7,
    "panel_log_vol_sd": 0.3,
    "panel_universe_size": 9,
    "shift_grid": [
        {"type": "volatility", "onset": 60, "magnitudes": [0.5, 1.0], "duration": 20},
        {"type": "signal_loading", "onset": 70, "magnitudes": [2.0], "duration": None},
        # Before the first scored session: it makes the first entry a recurring shift.
        {"type": "volatility", "onset": 15, "magnitudes": [0.5, 1.0], "duration": 15},
    ],
    "b_minimum_detectable_difference": 0.01,
    "b_no_shift_margin": 0.02,
    "c_crps_margin": 0.03,
    "c_qlike_margin": 0.04,
    "c_tail_threshold": 0.05,
    "c_pit_tail_tolerance": 0.02,
    "d_crps_threshold": 0.06,
    "d_coverage_tolerance": 0.07,
    "d_no_shift_margin": 0.08,
    "d_state_shift_tie_strength": 0.6,
    "d_fallback_day_share": 0.4,
    "d_shift_type_rule": "all_types_must_pass",
    "nominal_coverage": 0.9,
    "d_pair_when_b_cut_no_shift": "replay_if_pair_no_shift_within_margin",
    "rollback_cusum_threshold": 5.0,
    "rollback_cusum_scale": 1.5,
    "rollback_cusum_allowance": 0.25,
    "b_rls_forgetting": 0.99,
    "b_rls_ridge": 1.25,
    "b_daily_move_cap": 0.15,
    "a_frozen_sessions": 40,
    "long_window_sessions": 55,
    "d_recent_window": 10,
}
FIELDS = [name for name in VALID if name != "format"]
NUMERIC = [name for name in FIELDS if isinstance(VALID[name], int | float)]


def changed(**values):
    return {**copy.deepcopy(VALID), **values}


def refused(raw) -> ShiftBenchRefused:
    with pytest.raises(ShiftBenchRefused) as caught:
        Prereg.from_mapping(raw)
    return caught.value


def with_shift(**values):
    return changed(shift_grid=[{**VALID["shift_grid"][0], **values}, VALID["shift_grid"][2]])


def test_a_complete_prereg_loads():
    prereg = parse_prereg(json.dumps(VALID))
    assert prereg.to_mapping() == VALID
    assert prereg.shift_grid[0].magnitudes == (0.5, 1.0)
    assert prereg.shift_grid[1].duration is None


def test_the_field_list_is_complete_and_nothing_has_a_default():
    found = dataclasses.fields(Prereg)
    assert [field.name for field in found] == FIELDS
    for field in found:
        assert field.default is dataclasses.MISSING, field.name
        assert field.default_factory is dataclasses.MISSING, field.name


@pytest.mark.parametrize("name", ["format", *FIELDS])
def test_a_missing_field_is_refused_by_name(name):
    raw = changed()
    del raw[name]
    error = refused(raw)
    assert error.code == "prereg_field_missing"
    assert error.detail.endswith(f": {name}")


@pytest.mark.parametrize("name", FIELDS)
def test_the_constructor_supplies_no_default(name):
    values = {key: value for key, value in VALID.items() if key not in ("format", name)}
    with pytest.raises(TypeError, match=name):
        Prereg(**values)


@pytest.mark.parametrize("name", ["type", "onset", "magnitudes", "duration"])
def test_a_missing_shift_field_is_refused_by_name(name):
    raw = changed()
    del raw["shift_grid"][1][name]
    error = refused(raw)
    assert error.code == "prereg_field_missing"
    assert error.detail == f"shift_grid[1]: {name}"


def test_unknown_fields_are_refused_by_name():
    error = refused(changed(b_margin_guess=0.1))
    assert (error.code, "b_margin_guess" in error.detail) == ("prereg_field_unknown", True)
    error = refused(with_shift(arm="favourable"))
    assert (error.code, "arm" in error.detail) == ("prereg_field_unknown", True)


@pytest.mark.parametrize("bad", [True, None, "0.1", float("nan"), float("inf")])
@pytest.mark.parametrize("name", NUMERIC)
def test_only_finite_numbers_are_numbers(name, bad):
    assert refused(changed(**{name: bad})).code == "prereg_invalid"


@pytest.mark.parametrize("name", [name for name in NUMERIC if isinstance(VALID[name], float)])
def test_a_whole_number_too_large_for_a_float_is_refused(name):
    assert refused(changed(**{name: 10**400})).code == "prereg_invalid"


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        *((name, -0.001) for name in NUMERIC if name not in ("seed", "panel_phi")),
        ("sessions", 79),
        ("names", 13),
        ("sessions", 120.0),
        ("panel_ic", 0.51),
        ("c_pit_tail_tolerance", 0.1),  # the nominal mass of both tails
        ("panel_half_life", 0),
        ("panel_phi", 1.0),
        ("panel_phi", -0.6),
        ("panel_reducible_share", 1.1),
        ("panel_log_vol_sd", 1.1),
        ("panel_universe_size", 0),
        ("panel_universe_size", 9.0),
        ("d_state_shift_tie_strength", 1.1),
        ("d_fallback_day_share", 0),
        ("d_fallback_day_share", 1.1),
        ("nominal_coverage", 0),
        ("nominal_coverage", 1),
        ("rollback_cusum_threshold", 0),
        ("rollback_cusum_scale", 0),
        ("b_rls_forgetting", 0),
        ("b_rls_forgetting", 1.1),
        ("b_rls_ridge", 0),
        ("b_daily_move_cap", 0),
        ("a_frozen_sessions", 0),
        ("a_frozen_sessions", 17),  # less than the recent window, the purge and a week
        ("d_recent_window", 0),
        ("d_recent_window", 33),
        ("d_recent_window", 120),
        ("long_window_sessions", 40),
        ("long_window_sessions", 120),
        ("format", "tessera-trading-shiftbench-prereg-v2"),
    ],
)
def test_out_of_range_values_are_refused(name, bad):
    assert refused(changed(**{name: bad})).code == "prereg_invalid"


@pytest.mark.parametrize(
    "raw",
    [
        changed(shift_grid=[]),
        changed(shift_grid=[VALID["shift_grid"][0]] * 2),
        with_shift(type="ic_decay"),
        with_shift(type=["volatility"]),
        with_shift(magnitudes=[]),
        with_shift(magnitudes=0.5),
        with_shift(magnitudes=[1.0, 0.5]),
        with_shift(magnitudes=[0.5, 0.5]),
        with_shift(magnitudes=[True]),
        with_shift(magnitudes=[0.0]),
        with_shift(type="signal_loading", magnitudes=[2.5]),
        with_shift(onset=True),
        with_shift(onset=-1),
        with_shift(onset=120),
        with_shift(duration=0),
    ],
)
def test_a_grid_the_panel_cannot_plant_is_refused(raw):
    error = refused(raw)
    assert error.code == "prereg_invalid"
    assert "recurring" not in error.detail


VOLATILITY, LOADING, PRIMER = VALID["shift_grid"]


@pytest.mark.parametrize(
    "grid",
    [
        [VOLATILITY],
        [PRIMER],
        [VOLATILITY, LOADING],
        [LOADING, PRIMER],  # an earlier episode of the other type
        [VOLATILITY, {**PRIMER, "duration": None}],
        [VOLATILITY, {**PRIMER, "duration": 46}],  # still active at the onset
        [PRIMER, {**PRIMER, "onset": 35, "duration": 5}],  # nobody is scored at 35
        [PRIMER, {**PRIMER, "onset": 118, "duration": 2}],  # labels end at 117
    ],
)
def test_a_grid_without_a_recurring_scored_shift_is_refused(grid):
    error = refused(changed(shift_grid=grid))
    assert (error.code, "recurring" in error.detail) == ("prereg_invalid", True)


def test_a_shift_recurs_from_the_session_the_earlier_one_ends():
    Prereg.from_mapping(changed(shift_grid=[VOLATILITY, {**PRIMER, "duration": 45}]))


def test_the_least_history_and_the_strictest_tolerance_are_accepted():
    Prereg.from_mapping(changed(a_frozen_sessions=18, c_pit_tail_tolerance=0))


@pytest.mark.parametrize(
    "text",
    [
        json.dumps(VALID).replace('"seed": 7', '"seed": 7, "seed": 8'),
        json.dumps(VALID).replace('"seed": 7', '"seed": NaN'),
        json.dumps(VALID).replace("0.01", "1e999"),
        "{",
        b"\xff\xfe\xff",
        "[]",
    ],
)
def test_text_that_is_not_strict_json_is_refused(text):
    with pytest.raises(ShiftBenchRefused) as caught:
        parse_prereg(text)
    assert caught.value.code == "prereg_invalid"


def test_the_shift_type_rule_is_one_of_two():
    assert D_TYPE_CHOICES == ("all_types_must_pass", "any_type_passes")
    for choice in D_TYPE_CHOICES:
        assert Prereg.from_mapping(changed(d_shift_type_rule=choice)).d_shift_type_rule == choice
    for bad in ("", "cut", None, True, ["any_type_passes"]):
        assert refused(changed(d_shift_type_rule=bad)).code == "prereg_invalid"


def test_the_d_pair_choice_is_one_of_three():
    assert len(D_PAIR_CHOICES) == 3 and "no_replay" in D_PAIR_CHOICES
    for choice in D_PAIR_CHOICES:
        raw = changed(d_pair_when_b_cut_no_shift=choice)
        assert Prereg.from_mapping(raw).d_pair_when_b_cut_no_shift == choice
    for bad in ("", "cut", None, True, ["replay_regardless"]):
        assert refused(changed(d_pair_when_b_cut_no_shift=bad)).code == "prereg_invalid"


def test_the_digest_ignores_key_order_and_number_spelling():
    digest = prereg_digest(Prereg.from_mapping(VALID))
    assert len(digest) == 64
    shuffled = dict(reversed(changed(rollback_cusum_threshold=5).items()))
    assert Prereg.from_mapping(shuffled).digest == digest


def test_the_digest_changes_with_every_value():
    other = {name: VALID[name] + 1 for name in ("seed", "sessions", "names")}
    other["panel_universe_size"] = 10
    other |= {name: VALID[name] + 1 for name in ("a_frozen_sessions", "long_window_sessions")}
    other |= {"d_recent_window": 11, "d_pair_when_b_cut_no_shift": "replay_regardless"}
    other["d_shift_type_rule"] = "any_type_passes"
    other["shift_grid"] = VALID["shift_grid"][::2]
    other |= {name: VALID[name] * 0.99 for name in FIELDS if name not in other}
    assert set(other) == set(FIELDS)
    digests = {Prereg.from_mapping(changed(**{name: other[name]})).digest for name in FIELDS}
    digests |= {
        Prereg.from_mapping(with_shift(**{name: value})).digest
        for name, value in (("onset", 61), ("magnitudes", [0.5]), ("duration", None))
    }
    digests.add(Prereg.from_mapping(VALID).digest)
    assert len(digests) == len(FIELDS) + 4


def test_the_panel_spec_uses_no_panel_default(monkeypatch):
    passed = []

    def record(*args, **values):
        assert not args
        passed.append(set(values))
        return SynthSpec(**values)

    monkeypatch.setattr("tessera_trading_shiftbench.prereg.SynthSpec", record)
    prereg = Prereg.from_mapping(VALID)
    shift = Shift("volatility", 60, 0.5, 20)
    for arm in ARMS:
        spec = prereg.synth_spec(arm, [shift])
        assert (spec.arm, spec.shifts) == (arm, (shift,))
        for name in ("seed", "sessions", "names"):
            assert getattr(spec, name) == VALID[name]
        for name in ("ic", "half_life", "phi", "reducible_share", "log_vol_sd", "universe_size"):
            assert getattr(spec, name) == VALID[f"panel_{name}"]
    every = {field.name for field in dataclasses.fields(SynthSpec)}
    assert passed and all(names == every for names in passed)


def test_the_panel_spec_never_plants_the_panels_own_shifts():
    prereg = Prereg.from_mapping(VALID)
    assert prereg.synth_spec("favourable", ()).planted_shifts == ()
    with pytest.raises(ShiftBenchRefused) as caught:
        prereg.synth_spec("favourable", None)
    assert caught.value.code == "shifts_missing"
    with pytest.raises(PanelRefused):
        prereg.synth_spec("best", ())


def test_a_pinned_file_round_trips_and_is_never_overwritten(tmp_path):
    path = tmp_path / "prereg.json"
    prereg = Prereg.from_mapping(VALID)
    digest = write_pinned(path, prereg)
    assert json.loads(path.read_bytes()) == {"prereg": VALID, "digest": digest}
    assert load_pinned(path) == prereg
    before = path.read_bytes()
    with pytest.raises(ShiftBenchRefused) as caught:
        write_pinned(path, Prereg.from_mapping(changed(seed=8)))
    assert caught.value.code == "prereg_exists"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda raw: raw["prereg"].update(b_no_shift_margin=0.5), "prereg_digest_mismatch"),
        (lambda raw: raw.update(digest="0" * 64), "prereg_digest_mismatch"),
        (lambda raw: raw.update(digest=None), "prereg_digest_mismatch"),
        (lambda raw: raw.pop("digest"), "prereg_field_missing"),
        (lambda raw: raw.update(note="edited"), "prereg_field_unknown"),
    ],
)
def test_a_tampered_pinned_file_is_refused(tmp_path, change, code):
    path = tmp_path / "prereg.json"
    write_pinned(path, Prereg.from_mapping(VALID))
    raw = json.loads(path.read_bytes())
    change(raw)
    path.write_bytes(canonical_bytes(raw))
    with pytest.raises(ShiftBenchRefused) as caught:
        load_pinned(path)
    assert caught.value.code == code


def test_the_cli_entry_point_loads_and_every_verb_needs_the_module(tmp_path, capsys):
    project = tomllib.loads((PKG / "pyproject.toml").read_text())["project"]
    assert project["entry-points"]["tessera.trading.cli"] == {
        "shiftbench": f"{add_parser.__module__}:{add_parser.__name__}"
    }
    assert "tessera-trading-historicaldata" in project["dependencies"]  # labels need it
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(required=True))
    state, log = tmp_path / "state", tmp_path / "log"
    state.mkdir()
    for verb in (
        ["prereg", "--input", "in", "--out", "out", "--log", str(log)],
        ["run", "--prereg", "in", "--log", str(log)],
        ["report", "--result", "in"],
    ):
        arguments = parser.parse_args(["shiftbench", "--state-dir", str(state), *verb])
        assert arguments.handler(arguments) == 2
        captured = capsys.readouterr()
        assert captured.err.startswith("trading_module_disabled: ") and captured.out == ""
    assert not log.exists()


PANEL, OTHER_PANEL, SETTINGS, RESULT = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
OTHER_SETTINGS = "f" * 64


def record_run(log, prereg, panel=PANEL, settings=SETTINGS):
    return log.record_run(
        prereg, panel_digest=panel, settings_digest=settings, result_digest=RESULT
    )


def check_run(log, prereg, panel=PANEL, settings=SETTINGS):
    log.check_run(prereg, panel_digest=panel, settings_digest=settings)


def runlog_refuses(code, call, *args, **values):
    with pytest.raises(ShiftBenchRefused) as caught:
        call(*args, **values)
    assert caught.value.code == code


@pytest.fixture
def prereg():
    return Prereg.from_mapping(VALID)


@pytest.fixture
def log(tmp_path):
    return RunLog.create(tmp_path / "runs.jsonl")


def rechain(path, change):
    """Edit the entries, then recompute every digest, as a careful forger would."""
    entries = [json.loads(line) for line in path.read_bytes().splitlines()]
    change(entries)
    head, lines = GENESIS, []
    for number, entry in enumerate(entries):
        entry.pop("digest")
        entry.update(seq=number, prev=head)
        head = hashlib.sha256(canonical_bytes(entry)).hexdigest()
        lines.append(canonical_bytes({**entry, "digest": head}) + b"\n")
    path.write_bytes(b"".join(lines))


def test_runlog_accepts_runs_after_the_prereg_is_recorded(log, prereg):
    assert log.record_prereg(prereg) == prereg.digest
    check_run(log, prereg)
    assert log.panel_digest is log.settings_digest is None  # a check fixes nothing
    assert [record_run(log, prereg), record_run(log, prereg)] == ["run-1", "run-2"]
    assert log.verify() == {
        "data_label": "synthetic",
        "head": log.head,
        "entries": 3,
        "prereg_digest": prereg.digest,
        "panel_digest": PANEL,
        "settings_digest": SETTINGS,
        "scored_runs": 2,
    }
    entries = [json.loads(line) for line in log.path.read_bytes().splitlines()]
    assert [entry["prev"] for entry in entries] == [GENESIS, *(e["digest"] for e in entries[:-1])]
    assert {entry["body"]["data_label"] for entry in entries} == {"synthetic"}


def test_runlog_refuses_a_run_before_the_prereg(log, prereg):
    runlog_refuses("runlog_prereg_not_recorded", check_run, log, prereg)
    runlog_refuses("runlog_prereg_not_recorded", record_run, log, prereg)
    assert log.path.read_bytes() == b""


def test_runlog_refuses_a_run_under_another_prereg(log, prereg):
    log.record_prereg(prereg)
    before = log.path.read_bytes()
    looser = Prereg.from_mapping(changed(b_no_shift_margin=0.5))
    runlog_refuses("runlog_prereg_mismatch", check_run, log, looser)
    runlog_refuses("runlog_prereg_mismatch", record_run, log, looser)
    assert log.path.read_bytes() == before


def test_runlog_prereg_can_be_replaced_only_before_the_first_run(log, prereg):
    other = Prereg.from_mapping(changed(seed=8))
    log.record_prereg(other)
    log.record_prereg(prereg)
    runlog_refuses("runlog_prereg_mismatch", record_run, log, other)
    record_run(log, prereg)
    before = log.path.read_bytes()
    runlog_refuses("runlog_prereg_mismatch", log.record_prereg, other)
    assert log.record_prereg(prereg) == prereg.digest  # already in force: nothing is written
    assert log.path.read_bytes() == before


def test_runlog_first_run_fixes_the_panel(log, prereg):
    log.record_prereg(prereg)
    record_run(log, prereg)
    runlog_refuses("runlog_panel_changed", check_run, log, prereg, OTHER_PANEL)
    runlog_refuses("runlog_panel_changed", record_run, log, prereg, OTHER_PANEL)
    assert record_run(log, prereg) == "run-2"
    assert log.panel_digest == PANEL


def test_runlog_first_run_fixes_the_settings(log, prereg):
    log.record_prereg(prereg)
    record_run(log, prereg)
    before = log.path.read_bytes()
    runlog_refuses("runlog_settings_changed", check_run, log, prereg, PANEL, OTHER_SETTINGS)
    runlog_refuses("runlog_settings_changed", record_run, log, prereg, PANEL, OTHER_SETTINGS)
    assert log.path.read_bytes() == before
    assert record_run(log, prereg) == "run-2"
    assert log.settings_digest == RunLog.open(log.path).settings_digest == SETTINGS


@pytest.mark.parametrize("bad", ["", "A" * 64, "a" * 64 + "\n", None, 7])
def test_runlog_refuses_a_malformed_digest(log, prereg, bad):
    log.record_prereg(prereg)
    runlog_refuses("runlog_invalid", record_run, log, prereg, bad)
    assert log.verify()["scored_runs"] == 0


@pytest.mark.parametrize(
    "edit",
    [
        lambda lines: [lines[0], lines[1].replace(RESULT.encode(), b"e" * 64), lines[2]],
        lambda lines: [lines[0], lines[1].replace(b":", b": ", 1), lines[2]],
        lambda lines: [lines[0], lines[2]],
        lambda lines: [lines[0], lines[2], lines[1]],
        lambda lines: [lines[0], b"\xff\n", lines[2]],
    ],
)
def test_runlog_detects_an_edited_entry(log, prereg, edit):
    log.record_prereg(prereg)
    record_run(log, prereg)
    record_run(log, prereg)
    log.path.write_bytes(b"".join(edit(log.path.read_bytes().splitlines(keepends=True))))
    runlog_refuses("runlog_chain_broken", RunLog.open, log.path)
    runlog_refuses("runlog_chain_broken", log.verify)
    runlog_refuses("runlog_chain_broken", record_run, log, prereg)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda entries: entries.pop(0), "runlog_prereg_not_recorded"),
        (lambda e: e[2]["body"].update(prereg_digest="e" * 64), "runlog_prereg_mismatch"),
        (lambda e: e[2]["body"].update(panel_digest=OTHER_PANEL), "runlog_panel_changed"),
        (
            lambda e: e[2]["body"].update(settings_digest=OTHER_SETTINGS),
            "runlog_settings_changed",
        ),
        (lambda e: e[2]["body"].update(run_id="run-3"), "runlog_invalid"),
        (lambda e: e[1]["body"].update(data_label="real"), "runlog_invalid"),
        (lambda e: e[1]["body"].update(note="x"), "runlog_invalid"),
        (lambda e: e[1].update(kind="passed"), "runlog_invalid"),
        (lambda e: e[1].update(format="v0"), "runlog_invalid"),
    ],
)
def test_runlog_applies_the_rules_when_reading(log, prereg, change, code):
    log.record_prereg(prereg)
    record_run(log, prereg)
    record_run(log, prereg)
    rechain(log.path, change)
    runlog_refuses(code, RunLog.open, log.path)


def test_runlog_reports_a_torn_last_line(log, prereg):
    log.record_prereg(prereg)
    record_run(log, prereg)
    log.path.write_bytes(log.path.read_bytes()[:-9])
    runlog_refuses("runlog_torn", RunLog.open, log.path)
    runlog_refuses("runlog_torn", record_run, log, prereg)


def test_runlog_reopened_continues_the_chain(log, prereg):
    log.record_prereg(prereg)
    record_run(log, prereg)
    reopened = RunLog.open(log.path, expected_head=log.head)
    assert (reopened.runs, reopened.panel_digest) == (log.runs, PANEL)
    assert record_run(reopened, prereg) == "run-2"
    # The first handle is behind by one entry; it catches up instead of forking the chain.
    assert record_run(log, prereg) == "run-3"
    assert RunLog.open(log.path).verify()["entries"] == 4


def test_runlog_expected_head_catches_a_missing_tail(log, prereg):
    log.record_prereg(prereg)
    record_run(log, prereg)
    head = log.head
    assert log.verify(head)["head"] == head
    runlog_refuses("runlog_head_mismatch", log.verify, "0" * 64)
    log.path.write_bytes(log.path.read_bytes().splitlines(keepends=True)[0])
    assert RunLog.open(log.path).runs == ()  # the chain alone cannot show it
    runlog_refuses("runlog_head_mismatch", RunLog.open, log.path, expected_head=head)
    runlog_refuses("runlog_changed", log.verify)


def test_runlog_is_never_overwritten_or_made_by_open(log, prereg, tmp_path):
    log.record_prereg(prereg)
    before = log.path.read_bytes()
    runlog_refuses("runlog_exists", RunLog.create, log.path)
    assert log.path.read_bytes() == before
    runlog_refuses("runlog_unreadable", RunLog.open, tmp_path / "none.jsonl")
    assert not (tmp_path / "none.jsonl").exists()


# -- command line ----------------------------------------------------------------------------

from tessera_trading_shiftbench import cli  # noqa: E402


@pytest.fixture
def command(tmp_path, capsys):
    """Runs a standalone command in ``tmp_path``: the printed JSON, or the refusal's code."""
    (tmp_path / "raw.json").write_text(json.dumps(VALID))

    def call(*argv):
        parts = [str(tmp_path / part[1:]) if part.startswith("@") else part for part in argv]
        status = cli.main(["shiftbench", *parts])
        captured = capsys.readouterr()
        if status == 0:
            assert captured.err == ""
            return json.loads(captured.out)
        assert (status, captured.out) == (2, "")
        return captured.err.partition(":")[0]

    return call


PIN = ("prereg", "--input", "@raw.json", "--out", "@pinned", "--log", "@runs")


def test_cli_prereg_pins_the_file_and_records_the_digest(command, tmp_path, prereg):
    found = command(*PIN)
    assert (found["label"], found["prereg_digest"]) == ("synthetic", prereg.digest)
    assert load_pinned(tmp_path / "pinned") == prereg
    assert RunLog.open(tmp_path / "runs").prereg_digest == prereg.digest
    verify = ("prereg", "--verify", "@pinned", "--log", "@runs")
    assert command(*verify) == found
    assert command(*verify, "--expected-head", "0" * 64) == "runlog_head_mismatch"


def test_cli_prereg_never_overwrites(command, tmp_path):
    command(*PIN)
    before = (tmp_path / "pinned").read_bytes(), (tmp_path / "runs").read_bytes()
    (tmp_path / "raw.json").write_text(json.dumps(changed(seed=8)))
    assert command(*PIN) == "prereg_exists"
    assert ((tmp_path / "pinned").read_bytes(), (tmp_path / "runs").read_bytes()) == before


def test_cli_prereg_refuses_a_missing_value_and_writes_nothing(command, tmp_path):
    raw = changed()
    del raw["b_no_shift_margin"]
    (tmp_path / "raw.json").write_text(json.dumps(raw))
    assert command(*PIN) == "prereg_field_missing"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["raw.json"]


def test_cli_prereg_is_not_pinned_when_the_log_refuses_it(command, tmp_path, prereg):
    log = RunLog.create(tmp_path / "runs")
    log.record_prereg(prereg)
    record_run(log, prereg)
    (tmp_path / "raw.json").write_text(json.dumps(changed(seed=8)))
    assert command(*PIN) == "runlog_prereg_mismatch"
    assert not (tmp_path / "pinned").exists()


def test_cli_run_is_refused_before_scoring(command, tmp_path, prereg, monkeypatch):
    """Without a log, a recorded digest, the recorded pre-registration or an unused --out."""

    def never(_):
        raise AssertionError("scored")

    monkeypatch.setattr("tessera_trading_shiftbench.measures.run_measures", never)
    scored = ("run", "--prereg", "@pinned", "--log", "@runs")
    write_pinned(tmp_path / "pinned", prereg)
    assert command(*scored) == "runlog_unreadable"
    log = RunLog.create(tmp_path / "runs")
    assert command(*scored) == "runlog_prereg_not_recorded"
    log.record_prereg(Prereg.from_mapping(changed(seed=8)))
    assert command(*scored) == "runlog_prereg_mismatch"
    log.record_prereg(prereg)
    assert command(*scored, "--out", "@raw.json") == "result_exists"
    assert command(*scored, "--out", "@none/out") == "out_directory_missing"
    text = (tmp_path / "pinned").read_text()
    (tmp_path / "pinned").write_text(text.replace('"seed":7', '"seed":8'))
    assert command(*scored) == "prereg_digest_mismatch"
    log.verify()
    assert log.runs == ()


def test_cli_reports_a_missing_file_as_a_refusal(command):
    assert command("report", "--result", "@none") == "shiftbench_io_failed"
