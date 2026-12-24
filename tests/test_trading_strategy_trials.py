"""The replay ledger's attempt count as a stage output core's scorer reads. Synthetic data."""

from __future__ import annotations

import json
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

from tessera_control import score_terms

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _source in sorted(_PACKAGES.glob("tessera-trading*/src")):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

from tessera_trading.scoring import (  # noqa: E402
    trial_count_declaration,
    write_declaration_output,
    write_periods_output,
)
from tessera_trading_replay import rules  # noqa: E402
from tessera_trading_replay.ledger import ReplayLedger  # noqa: E402
from tessera_trading_replay.schedule import Step, run_replay  # noqa: E402
from tessera_trading_strategy.errors import (  # noqa: E402
    OPTIONAL_PACKAGE_ABSENT,
    StrategyError,
)
from tessera_trading_strategy.runner import (  # noqa: E402
    OUTPUT_DIGEST_MISMATCH,
    OUTPUT_FILES,
    OUTPUTS_EXIST,
    RUN_FORMAT,
    verify_outputs,
)
from tessera_trading_strategy.trial_export import (  # noqa: E402
    PERIODS_ABSENT,
    REPLAY_TRIAL_COUNT_FILE,
    TRIAL_COUNT_LOWERED,
    TRIAL_DECLARATION_CONFLICT,
    write_trial_export,
)

RULE = rules.CVersusA(
    candidate="C",
    comparator="A",
    alpha=0.05,
    dm_horizon=1,
    minimum_days=3,
    crps_margin=0.02,
    qlike_margin=0.02,
    tail_alpha=0.05,
    minimum_tail_days=3,
    turnover_tolerance=0.0,
    drawdown_tolerance=0.0,
)
STEPS = [Step("2005-01-03", "2005-01-04"), Step("2005-01-05", "2005-01-06")]
OWN = {"name": "strategy_trials", "rule_id": "strategy_trials_v1", "stage_key": "strategy"}
REPLAY = OWN | {"name": "replay_trials"}


def _hex(text: str) -> str:
    return sha256(text.encode()).hexdigest()


PAIRING = {name: _hex(name) for name in ("architecture", "data", "seeds")}


def _replay(ledger, contestant="C", **settings):
    run_id = run_replay(
        ledger,
        contestant=contestant,
        settings=settings,
        pairing=PAIRING,
        initial_weights_digest=_hex("w0"),
        steps=STEPS,
        predict=lambda day: 1.0,
        outcome=lambda day: 1.5,
        score=lambda prediction, outcome: {"crps": outcome - prediction},
        update=None,
    )
    ledger.finish_run(run_id)


@pytest.fixture
def ledger(tmp_path):
    """Three settings tried in five runs: one run twice, one again with its keys reordered."""
    found = ReplayLedger.create(tmp_path / "ledger.jsonl", data_label="synthetic")
    rules.pin(found, RULE)
    _replay(found, rate=0.1, depth=2)
    _replay(found, rate=0.1, depth=2)
    _replay(found, depth=2, rate=0.1)
    _replay(found, rate=0.2, depth=2)
    _replay(found, "A", rate=0.1, depth=2)
    return found


def _outputs(root: Path, tried: int = 1) -> Path:
    """The files of a finished run, tied together by digest as the runner ties them."""
    root.mkdir()
    for name in OUTPUT_FILES:
        (root / name).write_bytes(b"[]")
    rows = [
        {"period": f"2022-03-1{day}", "gross_return": 0.01, "turnover": 0.5} for day in range(3)
    ]
    write_periods_output(rows, root / "periods.json")
    own = trial_count_declaration(**OWN, configurations=list(range(tried)))
    write_declaration_output(own, root / "trial_count.json")
    named = {n: sha256((root / n).read_bytes()).hexdigest() for n in OUTPUT_FILES[:-1]}
    run = json.dumps({"format": RUN_FORMAT, "outputs": named}).encode()
    (root / "run.json").write_bytes(run)
    (root / "run_settings.json").write_text(json.dumps({"run_sha256": sha256(run).hexdigest()}))
    verify_outputs(root)
    return root


def _files(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in root.iterdir()}


def _refused(code: str, ledger, out: Path, **given) -> None:
    before = _files(out)
    with pytest.raises(StrategyError) as caught:
        write_trial_export(ledger, out, **given)
    assert caught.value.code == code
    assert _files(out) == before


def test_every_setting_tried_is_counted_once_in_cores_bytes(ledger, tmp_path):
    out = _outputs(tmp_path / "out")
    before = _files(out)
    export = write_trial_export(ledger, out, **REPLAY)

    assert len(ledger.runs) == 5
    data = export.path.read_bytes()
    declared = json.loads(data)
    assert declared["configurations_tried"] == export.configurations_tried == 3
    assert {key: declared[key] for key in REPLAY} == REPLAY
    assert data == score_terms.declaration_bytes(declared)
    assert data.decode("ascii") == ledger.trial_declaration(*REPLAY.values())["declaration_json"]
    assert export.sha256 == sha256(data).hexdigest() == score_terms.declaration_digest(declared)
    assert (export.ledger_head, export.data_label) == (ledger.head, "synthetic")
    # The reported run is already in N, so three settings add two.
    assert score_terms.declared_extra_trials([declared]) == 2

    # The run's own files are untouched.
    assert _files(out) == before | {REPLAY_TRIAL_COUNT_FILE: data}
    verify_outputs(out)


def test_a_replacement_keeps_the_runs_digests_consistent(ledger, tmp_path):
    out = _outputs(tmp_path / "out")
    before = _files(out)
    export = write_trial_export(ledger.path, out, **OWN, replace=True)
    after = _files(out)
    assert export.path == out / "trial_count.json"
    assert {name for name in after if after[name] != before.get(name)} == {
        "trial_count.json",
        "run.json",
        "run_settings.json",
    }
    assert after["trial_count.json"] == score_terms.declaration_bytes(
        json.loads(after["trial_count.json"])
    )
    digests = verify_outputs(out)
    assert digests["trial_count.json"] == export.sha256
    assert json.loads(after["run_settings.json"])["run_sha256"] == digests["run.json"]


def test_runs_added_by_another_writer_are_counted(ledger, tmp_path):
    out = _outputs(tmp_path / "out")
    _replay(ReplayLedger.open(ledger.path), rate=0.3, depth=2)
    assert ledger.attempts()["total"] == 3  # the open ledger has not seen it
    assert write_trial_export(ledger, out, **REPLAY).configurations_tried == 4


def test_a_replacement_may_not_lower_the_count_or_change_the_declaration(ledger, tmp_path):
    out = _outputs(tmp_path / "out", tried=4)
    _refused(TRIAL_COUNT_LOWERED, ledger, out, **OWN, replace=True)
    _refused(TRIAL_DECLARATION_CONFLICT, ledger, out, **REPLAY, replace=True)


def test_a_replacement_does_not_cover_up_a_changed_output(ledger, tmp_path):
    out = _outputs(tmp_path / "out")
    (out / "legs_buys.json").write_bytes(b"[1]")
    _refused(OUTPUT_DIGEST_MISMATCH, ledger, out, **OWN, replace=True)


def test_two_files_may_not_answer_one_declaration(ledger, tmp_path):
    out = _outputs(tmp_path / "out")
    _refused(TRIAL_DECLARATION_CONFLICT, ledger, out, **OWN)
    write_trial_export(ledger, out, **REPLAY)
    _refused(OUTPUTS_EXIST, ledger, out, **REPLAY)


def test_nothing_is_written_without_periods_attempts_or_a_whole_ledger(ledger, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    _refused(PERIODS_ABSENT, ledger, empty, **REPLAY)
    out = _outputs(tmp_path / "out")
    unused = ReplayLedger.create(tmp_path / "unused.jsonl", data_label="synthetic")
    _refused("no_attempts", unused, out, **REPLAY)
    _refused("ledger_head_mismatch", ledger, out, **REPLAY, expected_head="0" * 64)
    ledger.path.write_bytes(ledger.path.read_bytes().replace(b"0.2", b"0.1"))
    _refused("ledger_chain_broken", ledger, out, **REPLAY)


def test_an_absent_replay_package_is_a_coded_refusal(ledger, tmp_path, monkeypatch):
    out = _outputs(tmp_path / "out")
    for name in [n for n in sys.modules if n.partition(".")[0] == "tessera_trading_replay"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "tessera_trading_replay", None)
    _refused(OPTIONAL_PACKAGE_ABSENT, ledger.path, out, **REPLAY)
