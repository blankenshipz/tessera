"""Whole strategy runs on synthetic panels exported to cuts (tessera-trading-strategy)."""

from __future__ import annotations

import json
import math
import platform
import sys
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading",
    "tessera-trading-panel",
    "tessera-trading-forecast",
    "tessera-trading-book",
    "tessera-trading-historicaldata",
    "tessera-trading-securitymaster",
    "tessera-connector-edgar",
    "tessera-trading-strategy",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_forecast.records import forecast_filename, read_forecast_file  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    FinalReturn,
    SynthSpec,
    planted_final_returns,
    synthesize,
)
from tessera_trading_strategy import cli, runner  # noqa: E402
from tessera_trading_strategy.errors import StrategyError  # noqa: E402
from tessera_trading_strategy.identity import (  # noqa: E402
    FinalReturnExclusion,
    MasterFinalReturns,
)
from tessera_trading_strategy.runner import OUTPUT_FILES, SETTINGS_FILE, run_strategy  # noqa: E402

from tessera_control.dated_rows import (  # noqa: E402
    CutSource,
    DatedRowLog,
    NewObservation,
    write_cut,
)

CONNECTOR = "trading.synthetic.panel"
SPEC = {
    "target": "open_to_open_1d",
    "horizon": 1,
    "universe_size": 16,
    "max_excluded_label_share": 0.1,
    "max_unresolved_delisting_share": 0,
    "calendar": "rows",
    "synthetic": True,
    "capital_usd": 250_000,
}

# The planted run's files as first released.
RECORDED = {
    "exclusions.json": "2ed1024bfa71d752e8f1ed4ecd23ca56fc685ff971e50b43d107114cc0e84ee6",
    "forecasts.jsonl": "bee1dcfced62a49b98c2d4cd36a48857a24924dba46a5bdfc2d4f65d61406c91",
    "legs_buys.json": "b81157a3fd1eef1c69d21c8ed1efe7877a976d560bdbc14f555344beedf8892c",
    "legs_sells.json": "f5e20a07388cd2a9446fd50e1d401dd4ba4a563db4657ceba28a6f43202991c6",
    "max_participation.json": "7797018c1a005230f9569cac84df2f8591b3868df499f9441941cf12aaaaa037",
    "periods.json": "d2a73e9c75e6cd3c13db5b7944873ca861ec7e092b17385f868c0d1c140660fe",
    "run.json": "43dacd0b8ee0fd18012369e60a4419c5ed8ad2bfeced8025c8e4f4142deb7206",
    "run_settings.json": "0c81b66b289df0e2ff02f267aff2b4a2b2b20f68f97b400717b787900096af4e",
    "trial_count.json": "e9ec05d5885f764c33441e919d1bb5226bd74a4e5c817596788d53f15be4805b",
}


def _export(root: Path, *, arm: str, ic: float, sessions: int = 420) -> Path:
    """The inputs directory of one synthetic panel: a cut, its planted final return, the spec."""
    panel = synthesize(
        SynthSpec(
            seed=11, start="2010-01-04", sessions=sessions, names=24, arm=arm, ic=ic, shifts=()
        )
    )
    log = DatedRowLog(root / "log" / "rows.jsonl")
    log.append(
        [
            NewObservation(
                entity=row.entity,
                field=row.field,
                event_time=row.event_time,
                known_at=row.known_at,
                source=CONNECTOR,
                payload_sha256="a" * 64,
                value=row.value,
                dimension=row.dimension,
            )
            for row in sorted(panel.rows, key=lambda row: row.order)
        ],
        recorded_at="2024-01-01T00:00:00Z",
    )
    inputs = root / "inputs"
    inputs.mkdir()
    write_cut(
        log,
        inputs / "panel",
        as_of=panel.to_json()["as_of"],
        mode="vintages",
        sources=[CutSource(CONNECTOR, "synthetic", "source")],
    )
    finals = [asdict(item) for item in planted_final_returns(panel)]
    (inputs / runner.FINAL_RETURNS_FILE).write_text(json.dumps(finals))
    (inputs / runner.SPEC_FILE).write_text(json.dumps(SPEC))
    return inputs


@pytest.fixture(scope="module")
def planted(tmp_path_factory):
    """The favourable case: a strong, persistent return driver, which past returns show."""
    root = tmp_path_factory.mktemp("planted")
    inputs = _export(root, arm="favourable", ic=0.4)
    outputs = root / "outputs"
    return inputs, outputs, run_strategy(inputs / runner.SPEC_FILE, inputs, outputs)


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _gross(outputs: Path) -> list[float]:
    return [row["gross_return"] for row in json.loads((outputs / "periods.json").read_bytes())]


def _refused(code, *args):
    with pytest.raises(StrategyError) as caught:
        run_strategy(*args)
    assert caught.value.code == code
    return caught.value.detail


def test_a_synthetic_run_writes_the_seven_files(planted):
    _, outputs, done = planted
    assert len(OUTPUT_FILES) == 7
    assert set(done.digests) == set(OUTPUT_FILES)
    for name, digest in done.digests.items():
        assert sha256((outputs / name).read_bytes()).hexdigest() == digest
    periods = json.loads((outputs / "periods.json").read_bytes())
    # Each decision fills at the next session's open; the last session of the panel only fills.
    assert len(periods) == len(done.decisions) == len(_gross(outputs)) > 100
    assert periods[0]["period"] == done.decisions[1]
    assert periods[-1]["period"] > done.decisions[-1]
    assert periods[-1]["period"] < "2023-01-01"
    assert json.loads((outputs / "trial_count.json").read_bytes())["configurations_tried"] == 1
    settings = json.loads((outputs / SETTINGS_FILE).read_bytes())
    assert settings["capital_usd"] == 250_000
    assert settings["enter_top_fraction"] == runner.ENTER_TOP_FRACTION
    assert settings["run_sha256"] == done.digests["run.json"]


def test_the_forecast_files_are_one_bundle_that_splits_back(planted, tmp_path):
    _, outputs, done = planted
    written = {path.name for path in outputs.iterdir()}
    assert written == {*OUTPUT_FILES, SETTINGS_FILE, runner.FORECASTS_FILE}
    bundle = (outputs / runner.FORECASTS_FILE).read_bytes()
    files = runner.split_forecasts(bundle)
    assert len(files) == len(done.decisions)
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
        # S20's own reader takes the file, and S20's own writer gives the same bytes and name.
        forecast = read_forecast_file(tmp_path / name)
        assert forecast.to_bytes() == content
        assert forecast_filename(forecast.producer, forecast.as_of) == name
    assert runner.bundle_forecasts(tmp_path) == bundle
    with pytest.raises(StrategyError) as caught:
        runner.split_forecasts(bundle.replace(b"rank_score", b"rank_scorf", 1))
    assert caught.value.code == "output_digest_mismatch"


def test_final_returns_may_be_in_an_input_of_their_own(planted, tmp_path):
    """As a stage with several inputs has them: each is a sub-directory."""
    inputs, _, _ = planted
    (tmp_path / "panel").symlink_to(inputs / "panel")
    (tmp_path / "finals").mkdir()
    content = (inputs / runner.FINAL_RETURNS_FILE).read_bytes()
    (tmp_path / "finals" / runner.FINAL_RETURNS_FILE).write_bytes(content)
    spec = runner.load_run_settings(SPEC).spec
    found = runner.read_inputs(spec, tmp_path)
    assert [asdict(item) for item in found.finals.returns] == json.loads(content)
    real = replace(spec, synthetic=False, calendar="nyse")
    with pytest.raises(StrategyError, match="only for synthetic"):
        runner._final_returns(tmp_path, found.build, real)
    (tmp_path / runner.FINAL_RETURNS_FILE).write_bytes(content)
    assert "given twice" in _refused("inputs_invalid", SPEC, tmp_path, tmp_path / "outputs")


def test_the_delisted_name_is_paid_out_and_exclusions_are_listed(planted):
    inputs, outputs, done = planted
    (final,) = json.loads((inputs / runner.FINAL_RETURNS_FILE).read_text())
    listed = json.loads((outputs / "exclusions.json").read_bytes())
    assert listed["counts"]["final_returns_unmatched"] == 0
    assert listed["counts"]["held_without_final_return"] == 0
    assert listed["counts"]["insufficient_history"] > 0  # the late listing
    assert {final["entity"]} == {
        row["entity"]
        for row in listed["exclusions"]["labels"]
        if row["code"] == "entry_price_missing" and row["session"] == final["last_session"]
    }
    ended = final["last_session"]
    later = [
        weights
        for period, weights in zip(done.book.periods, done.book.result.weights, strict=True)
        if period.period > ended
    ]
    assert later and all(final["entity"] not in weights for weights in later)


@pytest.mark.parametrize("kind", ["needs_review", "unmatched"])
def test_a_delisting_without_a_usable_return_is_capped(planted, tmp_path, monkeypatch, kind):
    """A name the book holds loses its later prices, and nothing says what a holder was paid."""
    inputs, planted_out, done = planted
    (final,) = json.loads((inputs / runner.FINAL_RETURNS_FILE).read_text())
    ended, weights = done.book.periods[20].period, done.book.result.weights[20]
    name = max(sorted(weights.keys() - {final["entity"]}), key=weights.__getitem__)
    spec = SPEC | {"end_date": done.decisions[30]}
    read = runner.read_inputs

    def unusable(spec, root):
        found = read(spec, root)
        panel, known = found.build.panel, found.finals.returns
        rows = tuple(r for r in panel.rows if r.entity != name or r.event_time[:10] <= ended)
        build = replace(found.build, panel=replace(panel, rows=rows))
        if kind == "needs_review":
            excluded = FinalReturnExclusion("sm_1", name, "needs_review", "unknown")
            finals = MasterFinalReturns(known, (excluded,))
        else:
            earlier = panel.sessions[panel.index(ended) - 1]
            finals = MasterFinalReturns((*known, FinalReturn(name, earlier, -0.3, "x")), ())
        return replace(found, build=build, finals=finals)

    monkeypatch.setattr(runner, "read_inputs", unusable)
    out = tmp_path / "outputs"
    assert name in _refused("unresolved_delisting_share_exceeded", spec, inputs, out)
    assert not out.exists()

    check, calls = runner._unresolved_delistings, []
    monkeypatch.setattr(
        runner, "_unresolved_delistings", lambda *args: calls.append(args) or check(*args)
    )
    run = run_strategy(spec | {"max_unresolved_delisting_share": 1}, inputs, out)
    recorded = json.loads((out / "run.json").read_bytes())["unresolved_delistings"]
    after = [period.period for period in run.book.periods if period.period > ended]
    assert (recorded["holdings"], recorded["periods"]) == (1, len(after))
    assert recorded["holding_periods"] == len(after) == 10
    assert recorded["period_share"] == len(after) / len(run.book.periods)
    assert recorded["max_period_share"] == 1 and 0 < recorded["max_weight"] < 1
    counts = json.loads((out / "exclusions.json").read_bytes())["counts"]
    assert counts["held_without_final_return"] == 1
    assert counts["final_returns" if kind == "needs_review" else "final_returns_unmatched"] == 1

    # A share equal to the cap is accepted, one just below it is not.
    share = recorded["period_share"]
    ((*given, used),) = calls
    check(*given, replace(used, max_unresolved_delisting_share=share))
    with pytest.raises(StrategyError, match="unresolved_delisting_share_exceeded"):
        check(*given, replace(used, max_unresolved_delisting_share=math.nextafter(share, 0)))
    paid = json.loads((planted_out / "run.json").read_bytes())["unresolved_delistings"]
    assert paid["periods"] == paid["holdings"] == 0


def test_the_final_price_is_on_the_last_close_not_the_last_open(planted):
    inputs, _, _ = planted
    spec = runner.load_run_settings(inputs / runner.SPEC_FILE).spec
    found = runner.read_inputs(spec, inputs)
    panel, (final,) = found.build.panel, found.finals.returns
    tape = runner.build_open_tape(panel)
    prices, unmatched = runner._final_prices(panel, tape, found.finals)
    view = panel.view(panel.sessions[-1])
    opened = view.number(final.entity, "open", final.last_session)
    closed = view.number(final.entity, "close", final.last_session)
    paid = prices[final.entity] / tape.opens[final.entity][final.last_session] - 1
    assert opened != closed and not unmatched
    assert paid == pytest.approx(closed / opened * (1 + final.value) - 1)  # S19's label


def test_a_security_master_gives_the_final_return(planted, tmp_path):
    """The master's own log format, with the synthetic name as its price entity."""
    inputs, _, _ = planted
    (final,) = json.loads((inputs / runner.FINAL_RETURNS_FILE).read_text())
    last, seen = f"{final['last_session']}T00:00:00Z", "2011-09-01T00:00:00Z"
    facts = [
        ("seen", seen, True),
        ("symbol", seen, "ZZZT"),
        ("status", seen, "delisted"),
        ("symbol_since", "2010-01-04T00:00:00Z", "ZZZT"),
        ("delisted_at", seen, final["last_session"]),
        ("price_entity", seen, final["entity"]),
        ("first_trade", "2010-01-04T00:00:00Z", 50.0),
        ("last_trade", last, 40.0),
    ]
    (tmp_path / "panel").symlink_to(inputs / "panel")
    log = DatedRowLog(tmp_path / runner.MASTER_DIR / "vendor.jsonl")
    log.append(
        [
            NewObservation(
                entity="historicaldata.net:ZZZT",
                field=f"vendor.{name}",
                event_time=event_time,
                known_at=seen,
                source="trading.securitymaster.vendor",
                payload_sha256="b" * 64,
                value=value,
            )
            for name, event_time, value in facts
        ],
        recorded_at="2024-01-01T00:00:00Z",
    )
    spec = runner.load_run_settings(SPEC).spec
    before = _files(tmp_path / runner.MASTER_DIR)
    found = runner.read_inputs(spec, tmp_path).finals
    assert found.exclusions == ()
    (item,) = found.returns
    assert (item.entity, item.last_session) == (final["entity"], final["last_session"])
    assert (item.value, item.basis) == (-0.3, "assumed_unknown")  # the default policy
    assert _files(tmp_path / runner.MASTER_DIR) == before
    (tmp_path / runner.FINAL_RETURNS_FILE).write_text(json.dumps([final]))
    assert "not both" in _refused("inputs_invalid", SPEC, tmp_path, tmp_path / "outputs")


def test_a_rerun_is_byte_identical(planted, tmp_path):
    inputs, outputs, _ = planted
    run_strategy(inputs / runner.SPEC_FILE, inputs, tmp_path / "again")
    assert _files(tmp_path / "again") == _files(outputs)


@pytest.mark.skipif(
    (sys.platform, platform.machine()) != ("linux", "x86_64"),
    reason="the last digit of a logarithm may differ between C libraries",
)
def test_a_plain_ridge_run_keeps_its_recorded_bytes(planted):
    """Pinned: a changed value means recorded runs can no longer be reproduced."""
    _, outputs, _ = planted
    assert {name: sha256(data).hexdigest() for name, data in _files(outputs).items()} == RECORDED


def test_the_favourable_run_beats_the_uninformative_one(planted, tmp_path):
    """The generator's ``arm`` alone cannot do this: it changes only ``market_state.*`` rows,
    which no price feature reads. So the uninformative run also has no planted signal."""
    _, outputs, _ = planted
    inputs = _export(tmp_path, arm="uninformative", ic=0.0)
    run_strategy(inputs / runner.SPEC_FILE, inputs, tmp_path / "outputs")
    favourable, uninformative = _gross(outputs), _gross(tmp_path / "outputs")
    assert len(favourable) == len(uninformative)
    assert math.fsum(favourable) > math.fsum(uninformative)


def test_the_arm_alone_changes_nothing_a_price_strategy_sees(planted, tmp_path):
    """Run to an earlier end date, so this also shows that later sessions change no result."""
    _, outputs, done = planted
    inputs = _export(tmp_path, arm="uninformative", ic=0.4)
    spec = SPEC | {"end_date": done.decisions[30]}
    short = run_strategy(spec, inputs, tmp_path / "outputs")
    assert short.decisions == done.decisions[:31]
    assert _gross(tmp_path / "outputs") == _gross(outputs)[:31]


def test_runs_that_must_not_happen_are_refused_and_write_nothing(planted, tmp_path):
    inputs, outputs, done = planted
    out = tmp_path / "outputs"
    _refused("outputs_exist", SPEC, inputs, outputs)
    _refused("sealed_window_forbidden", SPEC | {"end_date": "2023-01-03"}, inputs, out)
    _refused("invalid_strategy_spec", SPEC | {"target": "close_to_close_1d"}, inputs, out)
    missing = {k: v for k, v in SPEC.items() if k != "max_unresolved_delisting_share"}
    assert "max_unresolved" in _refused("invalid_strategy_spec", missing, inputs, out)
    _refused("horizon_unsupported", SPEC | {"horizon": 5}, inputs, out)
    _refused("history_insufficient", SPEC | {"start_date": "2010-06-01"}, inputs, out)
    _refused("invalid_strategy_spec", SPEC | {"capital_usd": 0}, inputs, out)
    _refused("inputs_invalid", SPEC, tmp_path, out)
    # The planted delisting is among the first 31 decisions and leaves labels without a value.
    strict = SPEC | {"max_excluded_label_share": 0, "end_date": done.decisions[30]}
    _refused("excluded_label_share_exceeded", strict, inputs, out)
    assert not out.exists()


def _cli(*arguments) -> int:
    return cli.main(["strategy", *map(str, arguments)])


def test_the_command_checks_inputs_and_outputs(planted, tmp_path, capsys):
    inputs, outputs, done = planted
    assert _cli("check", "--inputs", inputs, "--outputs", outputs) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["outputs"] == done.digests
    assert printed["decision_sessions"] == [done.decisions[0], done.decisions[-1]]

    for name in OUTPUT_FILES:
        (tmp_path / name).write_bytes((outputs / name).read_bytes())
    (tmp_path / "periods.json").write_bytes(b"[]")
    assert _cli("check", "--outputs", tmp_path) == 2
    assert capsys.readouterr().err.startswith("output_digest_mismatch: periods.json")


def test_the_command_refuses_with_a_code(planted, tmp_path, capsys):
    inputs, outputs, _ = planted
    assert _cli("run", "--inputs", inputs, "--outputs", outputs) == 2
    assert capsys.readouterr().err.startswith("outputs_exist: ")
    (tmp_path / "spec.json").write_text(json.dumps(SPEC | {"end_date": "2023-01-03"}))
    assert _cli("check", "--spec", tmp_path / "spec.json") == 2
    assert capsys.readouterr().err.startswith("sealed_window_forbidden: ")
    # Given an instance, the command needs the trading module enabled there.
    assert _cli("--state-dir", tmp_path, "run", "--inputs", inputs, "--outputs", tmp_path) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled: ")
