"""Rules pinned before the first run, the ledger's hash chain and the attempt count.

All data is synthetic. A ledger labelled ``real`` here only exercises the locked-plan refusals.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-replay" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from tessera_trading_replay import cli, rules  # noqa: E402
from tessera_trading_replay.ledger import GENESIS, ReplayLedger  # noqa: E402
from tessera_trading_replay.records import (  # noqa: E402
    ReplayRefused,
    canonical_json,
    digest_of,
)

DAYS = ["2005-01-03", "2005-01-04", "2005-01-05", "2005-01-06"]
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


def _hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


PAIRING = {name: _hex(name) for name in ("architecture", "data", "seeds", "schedule")}


def _refused(code: str):
    return pytest.raises(ReplayRefused, match=f"^{code}:")


def _start(ledger, contestant="C", *, pairing=PAIRING, weights="w0", **settings) -> str:
    return ledger.start_run(
        contestant=contestant, settings=settings, pairing=pairing, weights_digest=_hex(weights)
    )


def _attempt(contestant="C", **settings) -> list[str]:
    """The identity of what :func:`_start` starts by default."""
    return [contestant, digest_of(settings), *PAIRING.values(), _hex("w0")]


def _run(ledger, contestant="C", **settings) -> str:
    run_id = _start(ledger, contestant, **settings)
    for day, closes in zip(DAYS[::2], DAYS[1::2], strict=True):
        ledger.predict(run_id, day, closes, 1.0)
        ledger.mature(run_id, closes, day, 1.5)
        ledger.score(run_id, closes, day, {"crps": 0.5})
    ledger.finish_run(run_id)
    return run_id


@pytest.fixture
def ledger(tmp_path) -> ReplayLedger:
    return ReplayLedger.create(tmp_path / "ledger.jsonl", data_label="synthetic")


def _entries(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _rechain(path: Path, entries: list[dict]) -> None:
    """Write entries as a forger would: renumbered, with every digest made to match."""
    previous, lines = GENESIS, []
    for number, entry in enumerate(entries):
        body = {k: v for k, v in entry.items() if k != "digest"} | {"seq": number, "prev": previous}
        previous = digest_of(body)
        lines.append(canonical_json({**body, "digest": previous}) + "\n")
    path.write_text("".join(lines))


def test_no_run_starts_before_a_rule_is_pinned(ledger):
    with _refused("rule_not_pinned"):
        _start(ledger)
    assert rules.pin(ledger, RULE) == RULE.digest
    assert _start(ledger) == "run-1"


def test_no_rule_is_pinned_or_changed_after_a_run_starts(ledger):
    rules.pin(ledger, RULE)
    looser = replace(RULE, crps_margin=0.5)
    with _refused("rule_already_pinned"):
        rules.pin(ledger, looser)
    candidate, comparator = _run(ledger, "C"), _run(ledger, "A")
    with _refused("rule_pinned_too_late"):
        rules.pin(ledger, replace(RULE, candidate="B"))
    with _refused("rule_not_pinned"):
        rules.evaluate(ledger, looser, candidate_run=candidate, comparator_run=comparator)


def test_every_margin_is_required():
    body = RULE.to_dict()
    assert rules.rule_from_mapping(body) == RULE
    for name in body:
        partial = {key: value for key, value in body.items() if key != name}
        with _refused("invalid_field"):
            rules.rule_from_mapping(partial)
    with _refused("invalid_field"):
        rules.rule_from_mapping({**body, "extra": 1})
    with _refused("invalid_number"):
        rules.rule_from_mapping({**body, "crps_margin": -0.1})


def test_attempts_count_abandoned_runs_but_not_an_identical_rerun(ledger):
    rules.pin(ledger, RULE)
    _run(ledger, "C", rate=0.1)
    _run(ledger, "C", rate=0.1)  # same settings, pairing and initial weights: not a new attempt
    _start(ledger, "C", rate=0.2)  # never finished, still tried
    _start(ledger, "A", rate=0.1)
    expected = {"total": 3, "by_contestant": {"A": 1, "C": 2}}
    assert ledger.attempts() == expected
    assert ReplayLedger.open(ledger.path).attempts() == expected


DECLARED = ("replay-settings", "every-setting-tried", "gate")


@pytest.mark.parametrize(
    "change",
    [
        *({"pairing": {**PAIRING, name: _hex("other")}} for name in PAIRING),
        {"weights": "other"},
    ],
    ids=[*PAIRING, "initial_weights"],
)
def test_the_same_settings_on_another_pairing_or_weights_is_a_new_attempt(ledger, change):
    rules.pin(ledger, RULE)
    _run(ledger, rate=0.1)
    before = ledger.trial_declaration(*DECLARED)["declaration"]
    _start(ledger, rate=0.1, **change)
    _start(ledger, rate=0.1, **change)  # the changed run again is not a third attempt
    for found in (ledger, ReplayLedger.open(ledger.path)):
        assert found.attempts() == {"total": 2, "by_contestant": {"C": 2}}
        after = found.trial_declaration(*DECLARED)["declaration"]
        assert (before["configurations_tried"], after["configurations_tried"]) == (1, 2)
        assert after["configurations_digest"] != before["configurations_digest"]


def test_an_attempt_keeps_its_initial_weights_after_an_update(ledger):
    rules.pin(ledger, RULE)
    run_id = _start(ledger)
    ledger.predict(run_id, DAYS[0], DAYS[1], 1.0)
    ledger.mature(run_id, DAYS[1], DAYS[0], 1.5)
    ledger.score(run_id, DAYS[1], DAYS[0], {"crps": 0.5})
    ledger.update(run_id, DAYS[1], weights_digest=_hex("w1"), sample_weights={DAYS[0]: 1.0})
    _start(ledger)
    assert ledger.configurations() == [_attempt()]
    assert ReplayLedger.open(ledger.path).configurations() == [_attempt()]


def test_attempts_export_as_a_core_trial_count_declaration(ledger):
    rules.pin(ledger, RULE)
    _run(ledger, "C", rate=0.1)
    _start(ledger, "C", rate=0.2)  # abandoned, still counted
    _start(ledger, "A", rate=0.1)
    export = ledger.trial_declaration(*DECLARED)
    tried = sorted(_attempt(name, rate=rate) for name, rate in (("C", 0.1), ("C", 0.2), ("A", 0.1)))
    listed = json.dumps(tried, separators=(",", ":")).encode()
    # Exactly core's keys: it refuses any other.
    assert export["declaration"] == {
        "version": "tessera-stage-declaration-v1",
        "kind": "trial_count",
        "name": "replay-settings",
        "rule_id": "every-setting-tried",
        "stage_key": "gate",
        "configurations_tried": 3,
        "configurations_digest": hashlib.sha256(listed).hexdigest(),
    }
    assert export["declaration"]["configurations_tried"] == ledger.attempts()["total"]
    assert export["configurations"] == tried
    assert export["ledger_head"] == ledger.head
    assert export["data_label"] == "synthetic" and export["synthetic"] is True


def test_the_declaration_bytes_are_canonical(ledger):
    rules.pin(ledger, RULE)
    _start(ledger)
    export = ledger.trial_declaration("r\u00e9glages", "rule", "gate")
    row = ",".join(f'"{item}"' for item in _attempt())
    configurations = _hex(f"[[{row}]]")
    expected = (
        f'{{"configurations_digest":"{configurations}","configurations_tried":1,'
        '"kind":"trial_count","name":"r\\u00e9glages","rule_id":"rule","stage_key":"gate",'
        '"version":"tessera-stage-declaration-v1"}'
    )
    assert export["declaration_json"] == expected
    assert export["declaration_digest"] == _hex(expected)


def test_the_configurations_digest_follows_the_settings_not_the_order(tmp_path):
    def export(name, *tried):
        ledger = ReplayLedger.create(tmp_path / name, data_label="synthetic")
        rules.pin(ledger, RULE)
        for contestant, rate in tried:
            _start(ledger, contestant, rate=rate)
        found = ledger.trial_declaration(*DECLARED)
        assert ReplayLedger.open(ledger.path).trial_declaration(*DECLARED) == found
        return found["declaration"]

    first = export("first", ("C", 0.1), ("A", 0.1))
    assert export("reordered", ("A", 0.1), ("C", 0.1), ("C", 0.1)) == first
    other = export("other", ("C", 0.2), ("A", 0.1))
    assert other["configurations_tried"] == first["configurations_tried"] == 2
    assert other["configurations_digest"] != first["configurations_digest"]


def test_an_export_needs_an_attempt_and_every_name(ledger):
    rules.pin(ledger, RULE)
    with _refused("no_attempts"):
        ledger.trial_declaration(*DECLARED)
    _start(ledger)
    for position in range(3):
        names = list(DECLARED)
        names[position] = ""
        with _refused("invalid_field"):
            ledger.trial_declaration(*names)


def test_the_attempts_command_prints_the_export_and_writes_nothing(ledger, capsys):
    rules.pin(ledger, RULE)
    command = ["replay", "attempts", "--ledger", str(ledger.path), "--name", DECLARED[0]]
    command += ["--rule-id", DECLARED[1], "--stage-key", DECLARED[2]]
    assert cli.main(command) == 2
    assert capsys.readouterr().err.startswith("no_attempts:")
    _start(ledger)
    before = ledger.path.read_bytes()
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out) == ledger.trial_declaration(*DECLARED)
    assert ledger.path.read_bytes() == before


def test_a_reopened_ledger_matches_and_can_be_continued(ledger):
    rules.pin(ledger, RULE)
    run_id = _run(ledger)
    again = ReplayLedger.open(ledger.path, expected_head=ledger.head)
    assert again.summary() == ledger.summary()
    assert again.run(run_id).evidence_digest == ledger.run(run_id).evidence_digest
    assert _start(again, "A") == "run-2"
    # The first handle no longer knows the end of the file.
    with _refused("ledger_changed"):
        _start(ledger, "A")


def test_an_edited_entry_breaks_the_chain(ledger):
    rules.pin(ledger, RULE)
    _run(ledger)
    text = ledger.path.read_text()
    ledger.path.write_text(text.replace('"scores":{"crps":0.5}', '"scores":{"crps":0.1}', 1))
    with _refused("ledger_chain_broken"):
        ReplayLedger.open(ledger.path)
    lines = text.splitlines(keepends=True)
    ledger.path.write_text("".join(lines[:4] + lines[5:]))
    with _refused("ledger_chain_broken"):
        ReplayLedger.open(ledger.path)


def test_a_cut_tail_is_torn_or_misses_the_expected_head(ledger):
    rules.pin(ledger, RULE)
    head, text = ledger.head, ledger.path.read_text()
    ledger.path.write_text(text[:-5])
    with _refused("ledger_torn"):
        ReplayLedger.open(ledger.path)
    ledger.path.write_text(text.splitlines(keepends=True)[0])
    ReplayLedger.open(ledger.path)  # a whole entry removed from the end still chains
    with _refused("ledger_head_mismatch"):
        ReplayLedger.open(ledger.path, expected_head=head)


def test_a_rewritten_chain_still_has_to_keep_the_event_order(ledger):
    rules.pin(ledger, RULE)
    _run(ledger)
    entries = _entries(ledger.path)
    _rechain(ledger.path, entries)
    ReplayLedger.open(ledger.path)
    first = next(i for i, entry in enumerate(entries) if entry["kind"] == "matured")
    _rechain(ledger.path, entries[:first] + entries[first + 1 :])
    with _refused("label_not_matured"):
        ReplayLedger.open(ledger.path)
    pinned = next(entry for entry in entries if entry["kind"] == "rule_pinned")
    _rechain(ledger.path, [*entries, pinned])
    with _refused("rule_pinned_too_late"):
        ReplayLedger.open(ledger.path)


def test_a_ledger_is_never_overwritten(ledger):
    with _refused("ledger_exists"):
        ReplayLedger.create(ledger.path, data_label="synthetic")


def test_real_data_needs_a_locked_plan(tmp_path, capsys):
    path = tmp_path / "real.jsonl"
    with _refused("locked_plan_required"):
        ReplayLedger.create(path, data_label="real")
    # Standalone, with no instance to read a plan from.
    assert cli.main(["replay", "open", "--ledger", str(path), "--data-label", "real"]) == 2
    assert capsys.readouterr().err.startswith("locked_plan_required:")
    assert not path.exists()
    ReplayLedger.create(path, data_label="real", locked_plan_digest=_hex("plan"))
    assert cli.main(["replay", "ledger-verify", "--ledger", str(path)]) == 2
    assert capsys.readouterr().err.startswith("locked_plan_required:")


def test_commands_open_pin_and_verify(tmp_path, capsys):
    path, rule = tmp_path / "ledger.jsonl", tmp_path / "rule.json"
    rule.write_text(json.dumps(RULE.to_dict()))
    assert cli.main(["replay", "open", "--ledger", str(path), "--data-label", "synthetic"]) == 0
    capsys.readouterr()
    assert cli.main(["replay", "pin", "--ledger", str(path), "--input", str(rule)]) == 0
    pinned = json.loads(capsys.readouterr().out)
    assert pinned["rule_digest"] == RULE.digest
    verify = ["replay", "ledger-verify", "--ledger", str(path), "--expected-head"]
    assert cli.main([*verify, pinned["ledger_head"]]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["verified"] is True and output["synthetic"] is True
    assert output["is_gate_verdict"] is False
    assert cli.main([*verify, GENESIS]) == 2
    assert capsys.readouterr().err.startswith("ledger_head_mismatch:")


def test_the_mounted_command_refuses_while_the_module_is_not_enabled(tmp_path, capsys):
    from tessera_control.store import initialize_state

    state = tmp_path / "state"
    initialize_state(state)
    path = tmp_path / "ledger.jsonl"
    parser = argparse.ArgumentParser()
    cli.add_parser(parser.add_subparsers(dest="trading_area", required=True))
    arguments = parser.parse_args(
        ["replay", "--state-dir", str(state), "open"]
        + ["--ledger", str(path), "--data-label", "synthetic"]
    )
    assert arguments.handler(arguments) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("trading_module_disabled:") and captured.out == ""
    assert not path.exists()
