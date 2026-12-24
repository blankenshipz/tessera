"""Trading panel: the synthetic generator plants what it says, and the CLI verbs.

Planted numbers are recovered here from the panel's rows, not read back from its ``truth``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packages" / "tessera-trading-panel"
for _name in ("tessera-trading-panel", "tessera-trading-historicaldata"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_historicaldata import integrity  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    Panel,
    PanelRefused,
    PitRow,
    Shift,
    SynthSpec,
    build_batch,
    build_labels,
    build_universes,
    check_future_events,
    freeze_label,
    label_correction,
    planted_final_returns,
    synthesize,
    universe_at,
)
from tessera_trading_panel import cli as panel_cli  # noqa: E402
from tessera_trading_panel.universe import rule_for  # noqa: E402

from tessera_control import trading_plugins  # noqa: E402

CORR = statistics.correlation
STATE = "market_state."


@pytest.fixture(scope="module")
def panel() -> Panel:
    return synthesize(SynthSpec(seed=7))


def _series(panel: Panel, field: str) -> dict[tuple[str, int], float]:
    """First releases by ``(entity, session index)``."""
    return {
        (row.entity, panel.index(row.event_time[:10])): row.value
        for row in panel.rows
        if row.field == field and row.release == 1
    }


def _residuals(panel: Panel) -> dict[tuple[str, int], float]:
    """By decision session *t*: open(t+1) -> open(t+2) return less the cross-section's mean.
    Names with a planted event of their own are left out."""
    eventful = {event["entity"] for event in panel.truth["events"]}
    opens = {k: v for k, v in _series(panel, "open").items() if k[0] not in eventful}
    names = sorted({name for name, _ in opens})
    out = {}
    for t in range(len(panel.stamps) - 2):
        moves = {n: opens[n, t + 2] / opens[n, t + 1] - 1 for n in names}
        mean = statistics.fmean(moves.values())
        out.update({(n, t): move - mean for n, move in moves.items()})
    return out


def _events(panel: Panel, kind: str) -> list[dict]:
    return [event for event in panel.truth["events"] if event["kind"] == kind]


# -- bytes and labels ----------------------------------------------------------------------


def test_the_same_seed_gives_the_same_bytes_in_any_process(panel):
    code = (
        "from tessera_trading_panel import SynthSpec, synthesize; "
        "print(synthesize(SynthSpec(seed=7)).digest)"
    )
    for hash_seed in ("0", "1234"):
        done = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": str(PKG / "src"), "PYTHONHASHSEED": hash_seed},
            capture_output=True,
            text=True,
            check=True,
        )
        assert done.stdout.strip() == panel.digest
    assert synthesize(SynthSpec(seed=8)).digest != panel.digest


def test_canonical_bytes_round_trip(panel):
    content = panel.canonical_bytes()
    again = Panel.from_bytes(content)
    assert again.canonical_bytes() == content and again.rows == panel.rows
    for broken in (b"{", b"[]", content.replace(b"panel-v1", b"panel-v9", 1)):
        with pytest.raises(PanelRefused) as error:
            Panel.from_bytes(broken)
        assert error.value.code == "panel_malformed"


def test_every_output_says_synthetic(panel):
    payload = panel.to_json()
    assert payload["label"] == payload["truth"]["label"] == "synthetic"
    assert [source["licence_label"] for source in payload["sources"]] == ["synthetic"]
    assert all(row["entity"].startswith("synthetic:") for row in payload["rows"])
    assert panel_cli.summary(panel)["label"] == "synthetic"
    session = panel.sessions[60]
    assert {row["data_label"] for row in build_batch(panel, [session])[session]} == {"synthetic"}
    assert {item.basis for item in planted_final_returns(panel)} == {"synthetic"}
    assert panel.truncated(session).label == "synthetic"


def test_universes_corrections_and_invariance_reports_say_synthetic(panel):
    session = panel.sessions[60]
    alone = universe_at(panel.view(session), rule_for(panel, None))
    label = build_labels(panel, session).labels[0]
    exit_open = next(
        row
        for row in panel.rows
        if (row.entity, row.field, row.event_time[:10])
        == (label.entity, "open", label.exit_session)
    )
    revised = PitRow.of(
        {
            **exit_open.to_json(),
            "value": exit_open.value * 1.1,
            "known_at": panel.as_of,
            "release": exit_open.release + 1,
        }
    )
    later = panel.with_rows([revised])
    correction = label_correction(freeze_label(label, "2099-01-01"), later, later.as_of)
    report = check_future_events(panel, session)
    for item in (build_universes(panel, [session])[session], alone, correction, report):
        assert item.to_json()["data_label"] == "synthetic"
    # Data that is not synthetic carries no key at all.
    unlabelled = universe_at(replace(panel, label=None).view(session), rule_for(panel, None))
    assert "data_label" not in unlabelled.to_json()


# -- planted events ------------------------------------------------------------------------


def test_every_planted_event_kind_is_present(panel):
    kinds = [event["kind"] for event in panel.truth["events"]]
    assert {kind: kinds.count(kind) for kind in kinds} == {
        "split": 3,
        "dividend": 4,
        "listing": 1,
        "enters_universe": 1,
        "leaves_universe": 1,
        "halt": 1,
        "delisting": 1,
        "restatement": 1,
    }
    assert {event["split"] for event in _events(panel, "split")} == {"1:2", "1:3", "2:1"}


def test_the_vendor_audit_agrees_with_every_split_and_dividend(panel):
    view = panel.view(panel.sessions[-1], panel.as_of)
    report = integrity.audit_corporate_actions(integrity.price_days(view.rows.values()))
    assert report.findings == () and not report.counts["ca_not_checked"]
    for event in (*_events(panel, "split"), *_events(panel, "dividend")):
        assert report.is_clean(event["entity"], event["session"])
        field = event["kind"]
        planted = event["split"] if field == "split" else event["amount"]
        ex_date = panel.view(event["session"])
        assert ex_date.rows.value(event["entity"], f"{field}.provisional", event["session"]) == (
            planted
        )
        assert ex_date.rows.value(event["entity"], field, event["session"]) is None  # settles later
        assert view.rows.value(event["entity"], field, event["session"]) == planted


def test_lifecycles_start_pause_and_end_where_planted(panel):
    closes = _series(panel, "close")
    count = len(panel.stamps)

    def traded(entity):
        return {index for name, index in closes if name == entity}

    (halt,), (delisting,) = _events(panel, "halt"), _events(panel, "delisting")
    halted = {panel.index(day) for day in halt["sessions"]}
    assert halted and traded(halt["entity"]) == set(range(count)) - halted
    last = panel.index(delisting["last_session"])
    assert last < count - 1 and traded(delisting["entity"]) == set(range(last + 1))
    (listing,) = _events(panel, "listing")
    first = panel.index(listing["first_session"])
    assert first > 0 and traded(listing["entity"]) == set(range(first, count))
    # That the name ended is not knowable on its last session.
    (ended,) = [row for row in panel.rows if row.field == "lifecycle.delisted_at"]
    assert ended.value == delisting["last_session"]
    assert ended.known > panel.decision_time(delisting["last_session"])


# -- signal --------------------------------------------------------------------------------


def test_the_signal_has_the_planted_ic_half_life_and_persistence():
    spec = SynthSpec(seed=3, names=60, sessions=300, ic=0.3, half_life=4.0, phi=0.8, shifts=())
    panel = synthesize(spec)
    signal, outcome = _series(panel, "signal"), _residuals(panel)

    def ic(lead):
        keys = [(n, t) for n, t in outcome if t >= lead - 1]
        return CORR([signal[n, t - lead + 1] for n, t in keys], [outcome[k] for k in keys])

    assert ic(1) == pytest.approx(0.3, abs=0.04)
    assert ic(5) == pytest.approx(0.15, abs=0.04)  # one half-life later
    pairs = [(value, signal[n, t + 1]) for (n, t), value in signal.items() if (n, t + 1) in signal]
    assert CORR(*zip(*pairs, strict=True)) == pytest.approx(0.8, abs=0.03)


def test_no_planted_ic_means_no_ic():
    panel = synthesize(SynthSpec(seed=3, names=60, sessions=300, ic=0.0, shifts=()))
    signal, outcome = _series(panel, "signal"), _residuals(panel)
    assert abs(CORR([signal[key] for key in outcome], list(outcome.values()))) < 0.04


# -- market-state shifts -------------------------------------------------------------------


def test_each_shift_acts_from_its_onset_with_its_magnitude():
    shifts = (Shift("volatility", 60, 2.0, 60), Shift("signal_loading", 180, 2.0, 60))
    spec = SynthSpec(seed=4, names=60, sessions=300, ic=0.3, shifts=shifts)
    panel = synthesize(spec)
    planted = [
        (s["type"], s["onset_index"], s["onset_session"], s["magnitude"], s["duration"])
        for s in panel.truth["state"]["shifts"]
    ]
    assert planted == [
        ("volatility", 60, panel.sessions[60], 2.0, 60),
        ("signal_loading", 180, panel.sessions[180], 2.0, 60),
    ]
    signal, outcome = _series(panel, "signal"), _residuals(panel)

    def window(start, stop):
        keys = [key for key in outcome if start <= key[1] < stop]
        values = [outcome[key] for key in keys]
        return statistics.pstdev(values), CORR([signal[key] for key in keys], values)

    calm, shifted, between, reversed_ = (
        window(*edges) for edges in ((0, 60), (60, 120), (120, 180), (180, 240))
    )
    assert shifted[0] / calm[0] == pytest.approx(3.0, rel=0.12)
    assert between[0] / calm[0] == pytest.approx(1.0, rel=0.12)
    assert between[1] == pytest.approx(0.3, abs=0.07)
    assert reversed_[1] == pytest.approx(-0.3, abs=0.07)


def test_the_arms_differ_only_in_whether_the_state_tracks_the_shifts():
    arms = {
        arm: synthesize(SynthSpec(seed=7, sessions=200, arm=arm))
        for arm in ("favourable", "uninformative")
    }

    def others(panel):
        return [row for row in panel.rows if not row.field.startswith(STATE)]

    assert others(arms["favourable"]) == others(arms["uninformative"])
    for kind, multiplier in (
        ("volatility", "volatility_multiplier"),
        ("signal_loading", "loading_multiplier"),
    ):
        spread = {}
        for arm, panel in arms.items():
            observed = sorted(
                (index, value) for (_, index), value in _series(panel, STATE + kind).items()
            )
            values = [value for _, value in observed]
            regime = [abs(item[multiplier] - 1) for item in panel.truth["state"]["schedule"]]
            found = abs(CORR(values, regime))
            assert found > 0.8 if arm == "favourable" else found < 0.2
            spread[arm] = statistics.pstdev(values)
        # The uninformative state moves as much; it is not simply switched off.
        assert spread["uninformative"] == pytest.approx(spread["favourable"], rel=0.2)


# -- surprise ------------------------------------------------------------------------------


def test_the_cue_explains_only_the_reducible_share_of_the_surprise():
    def explained(share):
        spec = SynthSpec(
            seed=9, names=60, sessions=200, ic=0.0, shifts=(), log_vol_sd=1.0, reducible_share=share
        )
        panel = synthesize(spec)
        truth = panel.truth["surprise"]
        assert truth["reducible_share"] + truth["irreducible_share"] == 1
        cue, outcome = _series(panel, "risk_cue"), _residuals(panel)
        keys = [key for key, value in outcome.items() if value]
        return CORR([cue[key] for key in keys], [math.log(abs(outcome[key])) for key in keys])

    none, half, whole = (explained(share) for share in (0.0, 0.5, 1.0))
    assert abs(none) < 0.05
    assert none + 0.2 < half < whole - 0.05


# -- parameters ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"seed": True},
        {"sessions": 79},
        {"names": 13},
        {"arm": "other"},
        {"ic": 0.6},
        {"ic": math.nan},
        {"half_life": 0},
        {"phi": 1.0},
        {"reducible_share": 1.1},
        {"shifts": (Shift("volatility", 120, 1.0),)},
    ],
)
def test_parameters_that_cannot_be_planted_are_refused(changes):
    with pytest.raises(PanelRefused) as error:
        SynthSpec(**{"seed": 1, **changes})
    assert error.value.code in {"parameter_invalid", "value_invalid"}


def test_a_shift_needs_a_known_type_and_a_possible_magnitude():
    for bad in (("trend", 1, 1.0), ("volatility", -1, 1.0), ("signal_loading", 1, 2.5)):
        with pytest.raises(PanelRefused) as error:
            Shift(*bad)
        assert error.value.code == "parameter_invalid"


def test_only_a_synthetic_panel_has_planted_final_returns(panel):
    with pytest.raises(PanelRefused) as error:
        planted_final_returns(panel.truncated(panel.sessions[-1]))
    assert error.value.code == "not_synthetic"


# -- command line --------------------------------------------------------------------------

SHAPE = ["--sessions", "80", "--names", "14"]


@pytest.fixture
def enabled(monkeypatch):
    """The trading module on this instance; tests switch it off with ``enabled["on"] = False``."""
    state = {"on": True}
    monkeypatch.setattr(trading_plugins, "configure_for_state", lambda *a, **k: None)
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: state["on"])
    return state


def _run(*argv: str, options: tuple[str, ...] = ()) -> int:
    parser = argparse.ArgumentParser()
    panel_cli.add_parser(parser.add_subparsers(required=True))
    arguments = parser.parse_args(["panel", *options, *argv])
    return trading_plugins.run_trading_cli(arguments)


def test_the_entry_point_names_the_parser():
    project = tomllib.loads((PKG / "pyproject.toml").read_text())["project"]
    assert project["entry-points"][trading_plugins.CLI_GROUP] == {
        "panel": f"{panel_cli.__name__}:{panel_cli.add_parser.__name__}"
    }
    assert project["dependencies"] == []


def test_synth_writes_the_canonical_panel_once(tmp_path, capsys, enabled):
    out = tmp_path / "panel.json"
    assert _run("synth", "--seed", "3", *SHAPE, "--out", str(out)) == 0
    printed = json.loads(capsys.readouterr().out)
    expected = synthesize(SynthSpec(seed=3, sessions=80, names=14))
    assert out.read_bytes() == expected.canonical_bytes()
    assert printed["sha256"] == expected.digest and printed["label"] == "synthetic"
    assert _run("synth", "--seed", "4", *SHAPE, "--out", str(out)) == 2
    assert capsys.readouterr().err.startswith("output_exists:")
    assert out.read_bytes() == expected.canonical_bytes()


def test_check_invariance_passes_and_fails_with_its_exit_code(tmp_path, capsys, enabled):
    assert _run("check-invariance", "--seed", "3", *SHAPE) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "pass" and printed["label"] == "synthetic"

    panel = synthesize(SynthSpec(seed=3, sessions=80, names=14))
    payload = panel.to_json()
    session = panel.sessions[30]
    row = next(
        r for r in payload["rows"] if r["field"] == "close" and r["event_time"][:10] == session
    )
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    before.write_bytes(panel.canonical_bytes())
    row["value"] *= 1.001
    after.write_bytes(Panel.from_json(payload).canonical_bytes())
    compare = ("check-invariance", "--panel", str(before), "--against", str(after), "--session")
    assert _run(*compare, panel.sessions[29]) == 0
    capsys.readouterr()
    assert _run(*compare, session) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "fail"


def test_a_refusal_exits_two_with_its_code(tmp_path, capsys, enabled):
    for argv, code in (
        (("synth", "--seed", "3", "--sessions", "5"), "parameter_invalid"),
        (("check-invariance", "--panel", str(tmp_path / "absent.json")), "panel_unreadable"),
        (("check-invariance", "--seed", "3", *SHAPE, "--session", "2020-01-01"), "session_unknown"),
    ):
        assert _run(*argv) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.startswith(f"{code}:")


def test_the_verbs_are_refused_where_trading_is_not_enabled(tmp_path, capsys, enabled):
    enabled["on"] = False
    out = tmp_path / "panel.json"
    for argv in (("synth", "--seed", "3", "--out", str(out)), ("check-invariance", "--seed", "3")):
        assert _run(*argv, options=("--state-dir", str(tmp_path))) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.startswith("trading_module_disabled:")
    assert not out.exists()
