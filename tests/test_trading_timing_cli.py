"""The study commands, and that no diagnostic can reach a verdict or pick a horizon (S26.7)."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "book", "diagnostics"):
    _src = str(PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_diagnostics import Prereg, cli  # noqa: E402

PACKAGE = PACKAGES / "tessera-trading-diagnostics"
README = (PACKAGE / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
SMALL = {"sessions": 80, "panel_ic": 0.4, "half_lives": [5], "phis": [0.7], "seeds": [1]}
PREREG = Prereg.from_mapping({**RAW, **SMALL})
SEEDS = [str(seed) for seed in range(20)]
OPTIONS = {
    "timing": ["--cost-bps", "10", "--floor-seeds", *SEEDS],
    "persistence": ["--cost-bps", "10", "--train-sessions", "50", "--ridge-penalty", "0.01"],
}
STUDIES = tuple(OPTIONS)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(cli, "_require_trading", lambda state_dir: None)


@pytest.fixture(scope="module")
def prereg_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("prereg") / "prereg.json"
    path.write_text(json.dumps(PREREG.to_mapping()), "utf-8")
    return path


def _argv(study, path, *extra, digest=PREREG.digest):
    head = ["diagnostics", study, "--prereg", str(path), "--expected-digest", digest]
    return [*head, *OPTIONS[study], *extra]  # argparse takes the last value of a repeated option


@pytest.fixture(scope="module")
def printed(prereg_file):
    """Each study run once through the command, and the file ``--out`` wrote."""
    found = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "_require_trading", lambda state_dir: None)
        for study in STUDIES:
            out = prereg_file.parent / f"{study}.json"
            assert cli.main(_argv(study, prereg_file, "--out", str(out))) == 0
            found[study] = out.read_text("utf-8")
    return found


# -- the commands


@pytest.mark.parametrize("study", STUDIES)
def test_a_study_refuses_without_the_trading_module(study, prereg_file, tmp_path):
    argv = _argv(study, prereg_file)
    argv[1:1] = ["--state-dir", str(tmp_path)]
    with pytest.raises(SystemExit, match="trading_module_disabled"):
        cli.main(argv)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("study", STUDIES)
def test_a_study_prints_the_same_bytes_every_time_and_to_out(
    study, prereg_file, printed, enabled, capsys
):
    assert cli.main(_argv(study, prereg_file)) == 0
    assert capsys.readouterr().out == printed[study]


def test_timing_prints_the_report_the_floors_and_the_survivors(printed):
    found = json.loads(printed["timing"])
    report, survivors = found["report"], found["survivors"]
    assert (found["evidence"], found["diagnostic_only"]) == ("synthetic", True)
    assert report["prereg_digest"] == survivors["prereg_digest"] == PREREG.digest
    assert survivors["validation_digest"] == found["report_digest"]
    kept = [row["name"] for row in report["metrics"] if row["status"] == "kept"]
    assert survivors["diagnostics"] == kept
    assert len(kept) + len(survivors["dropped"]) == len(report["metrics"])

    # The floors are of the very book the validation calls better.
    (floor,), (cell,) = found["floors"], report["cells"]
    assert floor["cell"] == cell["cell"]
    leads = {f"ic_lead_{row['lead']}": row for row in floor["ic"]["by_lead"]}
    assert {name: row["mean"] for name, row in leads.items()} == {
        name: value for name, value in cell["better"].items() if name.startswith("ic_lead_")
    }
    assert all(row["floor"]["seeds"] == list(range(20)) for row in leads.values())
    assert floor["ic"]["stale_score"]["result"]["value"] == cell["better"]["stale_score_ic"]
    for name in ("capture_ratio", "response_latency"):
        assert floor["book"][name]["result"]["value"] == cell["better"][name]
        assert floor["book"][name]["scope"]["evidence"] == "synthetic"


def test_timing_adds_other_costs_only_when_asked(prereg_file, printed, enabled, capsys):
    assert "cost_sensitivity" not in printed["timing"]
    assert cli.main(_argv("timing", prereg_file, "--cost-grid-bps", "5", "20")) == 0
    found = json.loads(capsys.readouterr().out)
    plain = json.loads(printed["timing"])
    (added,) = [floor.pop("cost_sensitivity") for floor in found["floors"]]
    assert found == plain  # nothing else moves, the report's digest included
    assert [point["bps_per_side"] for point in added["points"]] == [5.0, 20.0]
    assert added["break_even"]["status"] in {"ok", "negative_gross"}


def test_persistence_prints_every_arm_and_the_cut_rules_result(printed):
    found = json.loads(printed["persistence"])
    report = found["report"]
    assert (found["evidence"], found["diagnostic_only"]) == ("synthetic", True)
    assert report["prereg_digest"] == PREREG.digest
    assert report["construction"]["setup"] == {"train_sessions": 50, "ridge_penalty": 0.01}
    assert report["construction"]["planner"]["cost_bps_per_side"] == 10.0
    (cell,) = report["cells"]
    assert len(cell["smoothed"]) == len(PREREG.smoothing_factors)
    (learned,) = cell["learned"]
    assert report["study_results"] == {"blended": learned["judgement"]["study_result"]}
    assert report["study_results"]["blended"] in {"cut", "survives"}


@pytest.mark.parametrize("study", STUDIES)
def test_every_study_option_but_out_is_required(study, prereg_file, enabled, capsys):
    argv = _argv(study, prereg_file)
    names = [item for item in argv if item.startswith("--")]
    for name in names:
        start = argv.index(name)
        end = next((i for i in range(start + 1, len(argv)) if argv[i].startswith("--")), len(argv))
        with pytest.raises(SystemExit) as caught:
            cli.main(argv[:start] + argv[end:])
        assert caught.value.code == 2
        assert f"required: {name}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("study", "extra", "code"),
    [
        *((study, ["--expected-digest", "0" * 64], "prereg_digest_mismatch") for study in STUDIES),
        *((study, ["--cost-bps", "-1"], "cost_invalid") for study in STUDIES),
        *((study, ["--cost-bps", "nan"], "cost_invalid") for study in STUDIES),
        *((study, ["--cost-bps", "1e308"], "cost_invalid") for study in STUDIES),
        *((study, ["--prereg", "no-such-file.json"], "file_unreadable") for study in STUDIES),
        *((study, ["--out", "no-such-dir/out.json"], "out_invalid") for study in STUDIES),
        ("timing", ["--floor-seeds", "1", "2"], "floor_seeds_invalid"),
        ("persistence", ["--ridge-penalty", "0"], "setup_invalid"),
        ("persistence", ["--train-sessions", "79"], "setup_invalid"),
    ],
)
def test_bad_input_exits_2_with_a_code_and_no_output(
    study, extra, code, prereg_file, enabled, capsys
):
    assert cli.main(_argv(study, prereg_file, *extra)) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith(f"{code}: ")


@pytest.mark.parametrize("study", STUDIES)
def test_out_never_overwrites_and_is_refused_before_the_run(
    study, prereg_file, tmp_path, enabled, capsys
):
    path = tmp_path / "out.json"
    path.write_text("mine", "utf-8")
    assert cli.main(_argv(study, prereg_file, "--out", str(path))) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("out_exists: ")
    assert path.read_text("utf-8") == "mine"


# -- no output says what a gate, a verdict or a chosen horizon would say


def _keys(value):
    if isinstance(value, dict):
        return set(value).union(*map(_keys, value.values()))
    if isinstance(value, list):
        return set().union(*map(_keys, value))
    return set()


DECIDES = re.compile(
    "verdict|gate|holdout|promot|passed|approv|decision|threshold"
    "|horizon|select|chosen|best|recommend|sharpe"
)


@pytest.mark.parametrize("study", STUDIES)
def test_no_output_field_changes_a_verdict_or_selects_a_horizon(study, printed):
    found = json.loads(printed[study])
    named = {key for key in _keys(found) if DECIDES.search(key.lower())}
    if study == "persistence":
        # The length of the blended target: a constant of the study, the same in every run.
        assert named == {"long_horizon"}
        assert found["report"]["construction"]["long_horizon"] == 5
    else:
        assert not named
        assert not re.search("verdict|horizon|gate", printed[study])


# -- the source has no way to do it either

ALLOWED_IMPORTS = {
    "tessera_control.trading_plugins",  # only to ask whether the module is enabled
    "tessera_stats.rank_ic",
    "tessera_trading_book",
    "tessera_trading_forecast",
    "tessera_trading_panel",
}
ALLOWED_CORE_NAMES = {"configure_for_state", "trading_enabled"}
ALLOWED_STDLIB = {
    *("__future__", "argparse", "collections", "dataclasses", "datetime", "hashlib"),
    *("itertools", "json", "math", "os", "pathlib", "sys", "typing"),
}
# The only functions that open a file, and the mode that cannot replace one.
WRITERS = {("prereg.py", "write_pinned", "xb"), ("cli.py", "_write_new", "x")}
OPENERS = {"open", "fdopen", "write_text", "write_bytes", "NamedTemporaryFile"}
CHANGES = {
    *("unlink", "remove", "rename", "renames", "rmdir", "mkdir", "makedirs", "touch", "truncate"),
    *("symlink", "symlink_to", "hardlink_to", "link", "system", "popen", "execute"),
    *("executemany", "executescript", "commit", "connect"),
    *("eval", "exec", "compile", "__import__", "import_module"),
}


def _violations(source, file="x.py"):
    """Every import outside the lists above, and every call that could change stored state."""
    tree = ast.parse(source)
    found = []
    owner = {}
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef):
            owner.update({id(node): function.name for node in ast.walk(function)})
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.Import):
            modules = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            modules = [node.module]
            if node.module == "tessera_control.trading_plugins":
                names = {item.name for item in node.names}
                found += sorted(names - ALLOWED_CORE_NAMES)
        for module in modules:
            top = module.split(".")[0]
            peer = top.startswith("tessera_trading_") and top in ALLOWED_IMPORTS
            if not (peer or module in ALLOWED_IMPORTS or top in ALLOWED_STDLIB):
                found.append(module)
        if isinstance(node, ast.Call):
            called = node.func
            name = getattr(called, "id", None) or getattr(called, "attr", None)
            if name in CHANGES:
                found.append(name)
            elif name in OPENERS:
                mode = node.args[1].value if len(node.args) > 1 else None
                if (file, owner.get(id(node)), mode) not in WRITERS:
                    found.append(name)
    return found


def test_the_package_imports_no_verdict_code_and_writes_to_no_store():
    files = sorted((PACKAGE / "src").rglob("*.py"))
    assert len(files) >= 8
    assert {path.name: _violations(path.read_text("utf-8"), path.name) for path in files} == {
        path.name: [] for path in files
    }


@pytest.mark.parametrize(
    "source",
    [
        "from tessera_control import campaign_gates",
        "import tessera_control.gate_evidence",
        "def f():\n    from tessera_control.holdout_admission import admit",
        "from tessera_control.trading_plugins import open_research_data",
        "from tessera_control.store import _connect",
        "import sqlite3",
        "import urllib.request",
        "import importlib",
        "open('verdict.json', 'w')",
        "def f(path):\n    path.write_text('x')",
        "def f(connection):\n    connection.execute('UPDATE x')",
        "__import__('tessera_control.campaign_gates')",
    ],
)
def test_the_scan_catches_each_way_to_reach_a_verdict_or_a_store(source):
    assert _violations(source)


def test_no_other_package_reads_a_study_output():
    """The formats of the outputs are named nowhere but here, so nothing consumes them."""
    root = PACKAGES.parent
    marker = "tessera-trading-diagnostics-"
    readers = [
        path
        for folder in (root / "src", PACKAGES)
        for path in folder.rglob("*.py")
        if PACKAGE not in path.parents and marker in path.read_text("utf-8")
    ]
    assert not readers
