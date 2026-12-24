"""The stage of ``workloads/trading-diagnostics-lightgbm``.

The stage runs with a deterministic test double in place of the trainer. The last test runs the
real library, and is skipped where LightGBM is not installed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_package import trading

trading()
ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"
WORKLOAD = ROOT / "workloads" / "trading-diagnostics-lightgbm"
for _name in ("panel", "historicaldata", "forecast", "book", "diagnostics"):
    _src = str(PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_diagnostics import LightGBMFitter, Prereg, fitters  # noqa: E402
from tessera_trading_diagnostics import persistence as ps  # noqa: E402
from tessera_trading_diagnostics import smoothing_control as sc  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
SMALL = {"sessions": 80, "panel_ic": 0.4, "half_lives": [5], "phis": [0.7], "seeds": [1]}
PREREG = Prereg.from_mapping({**RAW, **SMALL})
REQUIRED = ["--cost-bps", "10", "--train-sessions", "50", "--ridge-penalty", "0.01"]


def stand_in(features, labels, params, num_boost_round):
    """A test double, not LightGBM: the mean label of the rows on each side of the middle."""
    sides = {True: [], False: []}
    for row, label in zip(features, labels, strict=True):
        sides[row[0] > 0].append(label)
    means = {side: sum(values) / len(values) for side, values in sides.items()}
    return lambda matrix: [means[row[0] > 0] + 0.01 * row[1] for row in matrix]


@pytest.fixture(scope="module")
def entry():
    spec = importlib.util.spec_from_file_location("trading_lightgbm_arm", WORKLOAD / "entry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def with_stand_in(monkeypatch, entry):
    monkeypatch.setattr(
        entry, "lightgbm_fitter", lambda: LightGBMFitter(stand_in, "stand-in for tests")
    )


def _file(path, **changes):
    path.write_text(json.dumps({**PREREG.to_mapping(), **changes}), "utf-8")
    return path


def _argv(path, *extra, digest=PREREG.digest):
    return ["--prereg", str(path), "--expected-digest", digest, *REQUIRED, *extra]


def _measures(raw):
    return ps.PersistenceMeasures(**raw)


def _check(text):
    """The output's labels, and that its judgement is ``judge`` on the measures it reports."""
    found = json.loads(text)
    report = found["report"]
    for part in (found, report):
        assert (part["evidence"], part["diagnostic_only"]) == ("synthetic", True)
    assert report["prereg_digest"] == PREREG.digest
    (cell,) = report["cells"]
    grid = [
        sc.SmoothedArm(arm["smoothing_factor"], _measures(arm["measures"]))
        for arm in cell["smoothed"]
    ]
    assert [arm.smoothing_factor for arm in grid] == list(PREREG.smoothing_factors)
    (learned,) = cell["learned"]
    judged = sc.judge(
        _measures(learned["measures"]),
        _measures(cell["plain"]),
        grid,
        PREREG.turnover_match_tolerance,
    )
    assert learned["judgement"]["study_result"] == judged.study_result
    assert learned["judgement"]["reasons"] == list(judged.reasons)
    assert learned["judgement"]["learned_margin"] == judged.learned_margin
    assert learned["judgement"]["control_margin"] == judged.control_margin
    assert report["study_results"] == {"blended": judged.study_result}
    return report, learned


def test_the_stage_runs_and_prints_the_same_bytes_every_time(
    tmp_path, capsys, entry, with_stand_in
):
    path, out = _file(tmp_path / "prereg.json"), tmp_path / "out.json"
    assert entry.main(_argv(path, "--out", str(out))) == 0
    first = capsys.readouterr().out
    assert out.read_text("utf-8") == first
    report, _ = _check(first)
    assert report["construction"]["fitter"]["settings"]["trainer"] == "stand-in for tests"
    assert entry.main(_argv(path)) == 0
    assert capsys.readouterr().out == first


@pytest.mark.parametrize(
    ("changes", "extra", "code"),
    [
        ({"evidence": "real"}, [], "not_synthetic"),
        ({"evidence": None}, [], "not_synthetic"),
        ({"seeds": [2]}, [], "prereg_digest_mismatch"),
        ({"other": 1}, [], "prereg_field_unknown"),
        ({}, ["--prereg", "no-such-file.json"], "file_unreadable"),
        ({}, ["--cost-bps", "-1"], "cost_invalid"),
        ({}, ["--ridge-penalty", "0"], "setup_invalid"),
        ({}, ["--out", "no-such-dir/out.json"], "out_invalid"),
    ],
)
def test_a_refusal_exits_2_with_a_code_and_no_output(
    tmp_path, capsys, entry, with_stand_in, changes, extra, code
):
    assert entry.main(_argv(_file(tmp_path / "prereg.json", **changes), *extra)) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith(f"{code}: ")


def test_a_table_of_rows_is_refused(tmp_path, capsys, entry, with_stand_in):
    table = tmp_path / "features.csv"
    table.write_text("as_of,instrument,ret_1,label\n2025-01-02T21:00:00Z,A,0.1,0.2\n", "utf-8")
    assert entry.main(_argv(table)) == 2
    assert capsys.readouterr().err.startswith("prereg_invalid: ")
    with pytest.raises(SystemExit) as caught:  # there is no option for data
        entry.main(_argv(_file(tmp_path / "prereg.json"), "--features", str(table)))
    assert caught.value.code == 2


def test_a_named_change_penalty_is_refused(tmp_path, capsys, entry, with_stand_in):
    changes = {"change_penalty": {"name": "score change", "strength": 20.0}}
    digest = Prereg.from_mapping({**PREREG.to_mapping(), **changes}).digest
    assert entry.main(_argv(_file(tmp_path / "p.json", **changes), digest=digest)) == 2
    assert capsys.readouterr().err.startswith("fitter_objective_unsupported: ")


@pytest.mark.parametrize("option", ["--prereg", "--expected-digest", *REQUIRED[::2]])
def test_every_option_but_out_is_required(tmp_path, capsys, entry, option):
    argv = _argv(tmp_path / "prereg.json")
    start = argv.index(option)
    with pytest.raises(SystemExit) as caught:
        entry.main(argv[:start] + argv[start + 2 :])
    assert caught.value.code == 2
    assert f"required: {option}" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["lightgbm", "numpy"])
def test_a_missing_library_is_a_coded_refusal(tmp_path, capsys, entry, monkeypatch, missing):
    monkeypatch.setitem(sys.modules, "lightgbm", SimpleNamespace(__version__="0"))
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    monkeypatch.setitem(sys.modules, missing, None)  # import then raises ImportError
    assert entry.main(_argv(_file(tmp_path / "prereg.json"))) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("lightgbm_unavailable: ")


def test_the_library_is_imported_only_in_the_stage_and_run_starts_it():
    for package in PACKAGES.glob("*/src"):
        for path in package.rglob("*.py"):
            assert not re.search(r"^\s*(import|from) lightgbm", path.read_text("utf-8"), re.M)
    source = (WORKLOAD / "entry.py").read_text("utf-8")
    assert re.findall(r"^( *)import (?:lightgbm|numpy)$", source, re.M) == [" " * 8] * 2
    run = WORKLOAD / "run"
    assert run.read_text("utf-8").splitlines()[-1] == 'exec python3 -I "$here/entry.py" "$@"'
    assert os.access(run, os.X_OK)  # there is no image build to set the mode


def test_the_real_library_runs_the_arm(tmp_path, capsys, entry):
    lightgbm = pytest.importorskip("lightgbm")
    numpy = pytest.importorskip("numpy")
    path = _file(tmp_path / "prereg.json")
    texts = []
    for _ in range(2):
        assert entry.main(_argv(path)) == 0
        texts.append(capsys.readouterr().out)
    assert texts[0] == texts[1]
    report, learned = _check(texts[0])
    settings = report["construction"]["fitter"]["settings"]
    assert settings["trainer"] == f"lightgbm {lightgbm.__version__}"
    assert learned["measures"]["ic"] > 0.1  # the planted signal is strong

    # The scores are those of the library called directly on the study's rows.
    data, setup = ps.cell_data(PREREG, PREREG.cells[0]), ps.ModelSetup(50, 0.01)
    features, labels = ps.TrainingSet(PREREG, data, setup, ps.BLENDED).matrix()
    booster = lightgbm.train(
        dict(fitters.LIGHTGBM_PARAMS),
        lightgbm.Dataset(numpy.asarray(features), numpy.asarray(labels)),
        num_boost_round=fitters.LIGHTGBM_ROUNDS,
    )
    assert booster.num_trees() == fitters.LIGHTGBM_ROUNDS
    model = entry.lightgbm_fitter().fit(ps.TrainingSet(PREREG, data, setup, ps.BLENDED))
    expected = booster.predict(numpy.asarray(features))
    assert model.predict(features) == [float(value) for value in expected]
    assert len(set(expected)) > 10  # it learned splits, not a constant
