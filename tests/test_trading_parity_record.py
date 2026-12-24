"""Trading parity: the digest-pinned spec, the record judged against it, and the blocking hook."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from trading_package import trading

trading()  # the book imports it
ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-parity",
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
    "tessera-trading-forecast",
    "tessera-trading-book",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_book import BookLimits, PlannerConfig  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    SynthSpec,
    build_single_date,
    synthesize,
    token_definition_digest,
)
from tessera_trading_parity import (  # noqa: E402
    ParityRefused,
    ParitySpec,
    dump_pinned_spec,
    load_pinned_spec,
    load_spec,
    spec_digest,
    write_spec,
)
from tessera_trading_parity import cli as parity_cli  # noqa: E402
from tessera_trading_parity import record as parity_record  # noqa: E402
from tessera_trading_parity import tabular_control as control  # noqa: E402
from tessera_trading_parity.perturbations import run_all_perturbations  # noqa: E402
from tessera_trading_parity.record import (  # noqa: E402
    RECORD_FORMAT,
    ParityRecord,
    append_run,
    build_record,
    check_spec_not_newer,
    code_path_digest,
    create_history,
    load_history,
    require_parity_pass,
    run_and_record,
)
from tessera_trading_parity.reference_model import (  # noqa: E402
    failing_reference_model,
    reference_model,
)

from tessera_control import trading_plugins  # noqa: E402

SPEC = {"spec_id": "r1-synthetic", "max_abs_difference": 1e-9, "max_flip_count": 0}


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(ParityRefused) as refused:
        call(*args, **kwargs)
    return refused.value.code


def test_spec_round_trips_through_a_pinned_file_that_is_never_overwritten(tmp_path):
    spec = load_spec(SPEC)
    assert spec == ParitySpec("r1-synthetic", 1e-9, 0)
    path = tmp_path / "spec.json"
    assert write_spec(spec, path) == spec_digest(spec)
    assert load_pinned_spec(path) == spec
    assert json.loads(path.read_bytes()) == {"spec": SPEC, "digest": spec_digest(spec)}
    assert _code(write_spec, spec, path) == "output_exists"


def test_spec_digest_is_stable_and_independent_of_key_order(tmp_path):
    canonical = b'{"max_abs_difference":1e-09,"max_flip_count":0,"spec_id":"r1-synthetic"}'
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(dict(reversed(SPEC.items())), indent=2))
    assert spec_digest(load_spec(SPEC)) == hashlib.sha256(canonical).hexdigest()
    assert spec_digest(load_spec(path)) == spec_digest(load_spec(SPEC))
    # Equal tolerances have one digest, however the number was written.
    zeros = {spec_digest(load_spec(SPEC | {"max_abs_difference": z})) for z in (0, 0.0, -0.0)}
    assert len(zeros) == 1


@pytest.mark.parametrize("name", ["max_abs_difference", "max_flip_count"])
def test_spec_without_a_tolerance_is_refused(name):
    payload = {key: value for key, value in SPEC.items() if key != name}
    assert _code(load_spec, payload) == "spec_tolerance_missing"
    with pytest.raises(TypeError):
        ParitySpec(**payload)  # no default either


def test_spec_with_an_unknown_field_is_refused():
    assert _code(load_spec, SPEC | {"max_abs_diff": 1.0}) == "spec_field_unknown"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("max_abs_difference", float("nan")),
        ("max_abs_difference", float("inf")),
        ("max_abs_difference", 10**400),
        ("max_abs_difference", -1e-9),
        ("max_abs_difference", True),
        ("max_abs_difference", "0"),
        ("max_abs_difference", None),
        ("max_flip_count", -1),
        ("max_flip_count", 0.0),
        ("max_flip_count", False),
        ("spec_id", " "),
        ("spec_id", 1),
    ],
)
def test_spec_with_a_bad_value_is_refused(name, value):
    assert _code(load_spec, SPEC | {name: value}) == "spec_invalid"


def test_tampered_or_malformed_pinned_spec_is_refused(tmp_path):
    pinned = json.loads(dump_pinned_spec(load_spec(SPEC)))
    loosened = pinned | {"spec": SPEC | {"max_flip_count": 5}}
    assert _code(load_pinned_spec, loosened) == "spec_digest_mismatch"
    assert _code(load_pinned_spec, pinned | {"digest": "0" * 64}) == "spec_digest_mismatch"
    assert _code(load_pinned_spec, SPEC) == "spec_invalid"
    path = tmp_path / "spec.json"
    assert _code(load_pinned_spec, path) == "spec_unreadable"
    for text in ("{", "[]", '{"max_flip_count":0,"max_flip_count":5}', '{"spec_id":NaN}'):
        path.write_text(text)
        assert _code(load_pinned_spec, path) == "spec_invalid"


# -- the record and the blocking hook ------------------------------------------------------------

CODE = "c" * 64
HARDWARE = {"device": "cpu", "machine": "test", "threads": 1}
NOW = {"code_digest": CODE, "token_digest": token_definition_digest(), "hardware": HARDWARE}


@pytest.fixture(scope="module")
def panel():
    return synthesize(SynthSpec(seed=7, sessions=80, names=14))


@pytest.fixture(scope="module", autouse=True)
def shared_perturbations():
    """The perturbations are most of a build's time and depend only on the model, the panel, the
    planner and the limits, so each combination is computed once. A test that must build twice
    restores the real function."""
    results = {}

    def once(model_factory, panel, *, planner, limits):
        key = (model_factory, panel.digest, panel.truth is None, repr(planner), repr(limits))
        if key not in results:
            results[key] = run_all_perturbations(
                model_factory, panel, planner=planner, limits=limits
            )
        return results[key]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(parity_record, "run_all_perturbations", once)
        yield


@pytest.fixture(scope="module")
def checks(panel):
    return {
        "model_factory": reference_model,
        "panel": panel,
        "code_digest": CODE,
        "hardware": HARDWARE,
        "planner": PlannerConfig(cost_bps_per_side=5.0),
    }


@pytest.fixture(scope="module")
def passing(checks):
    return build_record(load_spec(SPEC), **checks)


@pytest.fixture(scope="module")
def failing(checks):
    return build_record(load_spec(SPEC), **checks | {"model_factory": failing_reference_model})


@pytest.fixture(scope="module")
def log(tmp_path_factory, passing, failing):
    """A run log that holds the failing run, then the passing one. Tests only read it."""
    path = tmp_path_factory.mktemp("log") / "runs.jsonl"
    create_history(path)
    append_run(path, failing)
    append_run(path, passing)
    return path


def _in_log(draft, run, log):
    """The draft as ``log`` holds it, rebuilt from the log alone."""
    runs = load_history(log)
    evidence = {
        "run": run,
        "first_spec_digest": runs[0]["spec_digest"],
        "previous_entry_digest": runs[run - 1]["previous"],
    }
    record = ParityRecord.load(_resealed(draft.payload | {"history": evidence}))
    assert record.record_digest == runs[run - 1]["record_digest"]
    return record


@pytest.fixture(scope="module")
def logged_failing(failing, log):
    return _in_log(failing, 1, log)


@pytest.fixture(scope="module")
def logged(passing, log):
    return _in_log(passing, 2, log)


def _resealed(payload):
    """The payload with a digest that matches it, as a careful edit would leave it."""
    body = {key: value for key, value in payload.items() if key != "record_digest"}
    return body | {"record_digest": parity_record._sha(body)}


def test_reference_model_passes_and_the_hook_returns_its_record(logged, log):
    payload = logged.payload
    assert payload["format"] == RECORD_FORMAT == "tessera-trading-parity-record-v1"
    assert payload["label"] == "synthetic"
    assert payload["verdict"] == "pass" and payload["classification"] == "ok"
    assert payload["blocked_by"] == [] and payload["flips"]["count"] == 0
    assert payload["flips"]["compared"] > 50
    decided = payload["comparison"].pop("rerun_decisions_compared")
    assert decided == dict.fromkeys(("train", "serve"), payload["flips"]["compared"])
    assert payload["comparison"] == {
        "max_abs_difference": 0.0,
        "missing_pair_count": 0,
        "train_serve_bitwise_equal": True,
        "rerun_bitwise_equal": True,
        "rerun_max_abs_difference": 0.0,
        "rerun_flips": {"train": 0, "serve": 0, "total": 0},
    }
    assert payload["spec"] == SPEC and payload["spec_digest"] == spec_digest(load_spec(SPEC))
    assert {name: payload[name] for name in NOW} == NOW
    assert require_parity_pass(logged, **NOW, history=log) == logged
    assert logged.plan_terms()["measured_flip_rate"] == 0.0


def test_failing_reference_model_is_blocked_and_the_hook_refuses_it(failing, logged_failing, log):
    assert failing.verdict == "blocked"
    assert {"difference_above_tolerance", "flips"} <= set(failing.blocked_by)
    assert failing.payload["classification"] == "parity_failure"
    assert _code(require_parity_pass, logged_failing, **NOW, history=log) == "parity_blocked"


def test_the_hook_needs_the_log_that_holds_the_record(passing, logged, log, tmp_path):
    with pytest.raises(TypeError):
        require_parity_pass(logged, **NOW)
    assert _code(require_parity_pass, logged, **NOW, history=None) == "parity_history_required"
    absent, other = tmp_path / "absent.jsonl", tmp_path / "other.jsonl"
    assert _code(require_parity_pass, logged, **NOW, history=absent) == "parity_history_missing"
    assert not absent.exists()
    create_history(other)
    assert _code(require_parity_pass, logged, **NOW, history=other) == "parity_record_not_logged"
    # The same run logged elsewhere is another record; so is a draft that was never logged.
    append_run(other, passing)
    for record in (logged, passing):
        code = _code(require_parity_pass, record, **NOW, history=other)
        assert code == "parity_record_not_logged"
    assert _code(require_parity_pass, passing, **NOW, history=log) == "parity_record_not_logged"


def test_a_blocked_record_loosened_whitewashed_and_resealed_is_refused(logged_failing, log):
    payload = logged_failing.payload
    spec = SPEC | {"max_abs_difference": 1e6}
    payload["spec"], payload["spec_digest"] = spec, spec_digest(load_spec(spec))
    payload["flips"] |= {"count": 0, "flips": [], "rate": 0.0}
    for result in payload["perturbations"]:
        for item in (*result["comparisons"], *result["parity"]):
            item["flips"] = 0
    payload |= {"verdict": "pass", "blocked_by": [], "classification": "ok"}
    for evidence in (
        payload["history"],
        payload["history"] | {"first_spec_digest": payload["spec_digest"]},
        None,
    ):
        forged = _resealed(payload | {"history": evidence})
        assert ParityRecord.load(forged).verdict == "pass"  # nothing in the record gives it away
        code = _code(require_parity_pass, forged, **NOW, history=log)
        assert code == "parity_record_not_logged"


def _write_log(path, *runs, **figures):
    """A log whose chain is intact, as someone who can write the file could make it."""
    figures = {
        "code_digest": CODE,
        "token_digest": NOW["token_digest"],
        "hardware_digest": parity_record._sha(HARDWARE),
        "verdict": "pass",
    } | figures
    previous = None
    with path.open("wb") as handle:
        for number, (spec, record) in enumerate(runs, 1):
            entry = {
                "run": number,
                "spec_digest": spec,
                "record_digest": record,
                **figures,
                "previous": previous,
            }
            previous = entry["entry_digest"] = parity_record._sha(entry)
            handle.write(parity_record.canonical_bytes(entry) + b"\n")
    return path


def test_the_hook_checks_the_log_against_the_record(passing, logged, tmp_path):
    ours, digest = logged.payload["spec_digest"], logged.record_digest
    path = tmp_path / "runs.jsonl"
    _write_log(path, ("d" * 64, "e" * 64), (ours, digest))
    newer = "parity_spec_newer_than_first_run"
    assert _code(require_parity_pass, logged, **NOW, history=path) == newer
    for runs in (
        [(ours, digest)],  # it says it is run 2
        [(ours, "e" * 64), (ours, digest)],  # after another entry than it says
    ):
        _write_log(path, *runs)
        code = _code(require_parity_pass, logged, **NOW, history=path)
        assert code == "parity_record_not_logged"
    _write_log(path, (ours, passing.record_digest))  # a draft's digest, written in by hand
    code = _code(require_parity_pass, passing, **NOW, history=path)
    assert code == "parity_record_not_logged"


def test_a_log_entry_must_repeat_its_records_figures(passing, tmp_path):
    log, forged = tmp_path / "runs.jsonl", tmp_path / "forged.jsonl"
    create_history(log)
    record = append_run(log, passing)
    run = (record.payload["spec_digest"], record.record_digest)
    assert _write_log(forged, run).read_bytes() == log.read_bytes()
    for name in ("code_digest", "token_digest", "hardware_digest"):
        _write_log(forged, run, **{name: "d" * 64})
        code = _code(require_parity_pass, record, **NOW, history=forged)
        assert code == "parity_record_not_logged"
    _write_log(forged, run, verdict="blocked")
    code = _code(require_parity_pass, record, **NOW, history=forged)
    assert code == "parity_record_not_logged"
    _write_log(forged, run, verdict="maybe")
    assert _code(load_history, forged) == "parity_history_invalid"


def test_a_later_blocked_run_of_the_same_setup_withdraws_a_pass(passing, failing, tmp_path):
    log = tmp_path / "runs.jsonl"
    create_history(log)
    first = append_run(log, passing)
    for change in (
        {"code_digest": "d" * 64},
        {"token_digest": "d" * 64},
        {"hardware": HARDWARE | {"device": "gpu"}},
    ):
        append_run(log, ParityRecord.load(_resealed(failing.payload | change)))
    assert require_parity_pass(first, **NOW, history=log) == first  # those were other setups
    append_run(log, failing)
    assert _code(require_parity_pass, first, **NOW, history=log) == "parity_later_run_blocked"
    again = append_run(log, passing)
    assert require_parity_pass(again, **NOW, history=log) == again
    assert _code(require_parity_pass, first, **NOW, history=log) == "parity_later_run_blocked"


def test_the_hook_can_pin_the_spec(logged, log):
    ours = logged.payload["spec_digest"]
    assert require_parity_pass(logged, **NOW, history=log, expected_spec_digest=ours) == logged
    for given, code in (("d" * 64, "parity_spec_changed"), ("", "digest_invalid")):
        pinned = {**NOW, "history": log, "expected_spec_digest": given}
        assert _code(require_parity_pass, logged, **pinned) == code


def test_a_malformed_argument_of_the_hook_is_refused(logged, log):
    for change, code in (
        ({"code_digest": object()}, "digest_invalid"),
        ({"code_digest": None}, "digest_invalid"),
        ({"code_digest": b"c" * 64}, "digest_invalid"),
        ({"token_digest": {1}}, "digest_invalid"),
        ({"hardware": {"device": object()}}, "hardware_invalid"),
        ({"hardware": None}, "hardware_invalid"),
    ):
        assert _code(require_parity_pass, logged, **NOW | change, history=log) == code


class _Shifted(type(reference_model())):
    """The reference model with every forecast moved, equally in both modes."""

    def __init__(self, shift):
        super().__init__()
        object.__setattr__(self, "shift", shift)

    def train_path(self, chunk):
        return {session: self._moved(found) for session, found in super().train_path(chunk).items()}

    def serve_path(self, state, session):
        found, seen = super().serve_path(state, session)
        return self._moved(found), seen

    def _moved(self, forecast):
        return {entity: score + self.shift for entity, score in forecast.items()}


@pytest.mark.parametrize(
    ("later", "blocked_by"),
    [(2.0**-40, ()), (0.5, ("rerun_above_tolerance",))],
)
def test_a_rerun_is_compared_with_the_recorded_run(
    panel, checks, monkeypatch, tmp_path, later, blocked_by
):
    # Every run after the recorded one agrees with the others, so comparing two reruns with each
    # other would find nothing. The perturbations are the unshifted model's.
    judged = {"planner": checks["planner"], "limits": BookLimits()}
    steady = parity_record.run_all_perturbations(reference_model, panel, **judged)
    given = []

    def unshifted(*_, **options):
        given.append(options)
        return steady

    monkeypatch.setattr(parity_record, "run_all_perturbations", unshifted)
    made = itertools.count()
    drifting = checks | {"model_factory": lambda: _Shifted(0.0 if next(made) == 0 else later)}
    log = tmp_path / "runs.jsonl"
    create_history(log)
    record = run_and_record(load_spec(SPEC), log, **drifting)
    compared = record.payload["comparison"]
    assert compared["max_abs_difference"] == 0.0 and compared["rerun_bitwise_equal"] is False
    assert compared["rerun_max_abs_difference"] == pytest.approx(later, rel=1e-3)
    assert record.blocked_by == blocked_by
    assert given == [judged]  # flips are counted with the recorded planner and limits
    terms = record.plan_terms()
    assert terms["rerun_bitwise_equal"] is False
    assert terms["measured_rerun_max_abs_difference"] == compared["rerun_max_abs_difference"]
    assert terms["measured_rerun_flips"] == {"train": 0, "serve": 0, "total": 0}
    if blocked_by:
        assert _code(require_parity_pass, record, **NOW, history=log) == "parity_blocked"
    else:
        assert require_parity_pass(record, **NOW, history=log) == record


def test_a_flip_blocks_even_within_the_tolerance_and_the_allowed_count(checks):
    loose = load_spec(SPEC | {"max_abs_difference": 100.0, "max_flip_count": 10_000})
    record = build_record(loose, **checks | {"model_factory": failing_reference_model})
    assert record.blocked_by[0] == "flips" and record.verdict == "blocked"
    assert all(reason.startswith("perturbation_flips:") for reason in record.blocked_by[1:])
    assert "perturbation_flips:batch_size" in record.blocked_by
    terms = record.plan_terms()
    assert terms["measured_flip_rate"] == terms["measured_flip_count"] / terms["decisions_compared"]
    assert terms["measured_flip_rate"] > 0 and terms["max_abs_difference_tolerance"] == 100.0
    assert terms["verdict"] == "blocked" and terms["train_serve_bitwise_equal"] is False


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [
        ("code_digest", "d" * 64, "parity_code_changed"),
        ("token_digest", "d" * 64, "parity_token_changed"),
        ("hardware", HARDWARE | {"device": "gpu"}, "parity_hardware_changed"),
        ("hardware", HARDWARE | {"threads": True}, "parity_hardware_changed"),
    ],
)
def test_a_record_for_other_code_tokens_or_hardware_is_refused(logged, log, name, value, code):
    assert _code(require_parity_pass, logged, **NOW | {name: value}, history=log) == code


def test_a_tampered_or_malformed_record_is_refused(logged, logged_failing, log, tmp_path):
    good, bad = logged.payload, logged_failing.payload
    evidence, compared = good["history"], good["comparison"]
    whitewashed = bad | {"verdict": "pass", "blocked_by": [], "classification": "ok"}
    skipped = good["perturbations"][:-1]
    tampered = [
        good | {"code_digest": "d" * 64},  # stale digest
        whitewashed,
        _resealed(whitewashed),  # its own figures contradict it
        _resealed(good | {"spec": SPEC | {"max_abs_difference": 1.0}}),
        _resealed(good | {"format": "tessera-trading-parity-record-v2"}),
        _resealed(good | {"label": "market"}),
        _resealed(good | {"perturbations": skipped}),
        _resealed(good | {"flips": None}),
        _resealed(good | {"comparison": compared | {"rerun_max_abs_difference": 1e-12}}),
        _resealed(good | {"history": {}}),
        _resealed(good | {"history": evidence | {"run": 1}}),
        _resealed(good | {"history": evidence | {"previous_entry_digest": None}}),
        _resealed(good | {"history": evidence | {"first_spec_digest": "x"}}),
        {key: value for key, value in good.items() if key != "history"},
        {key: value for key, value in good.items() if key != "hardware"},
        {},
        b"[]",
        b"{",
        b"\xff",
        logged.content.replace(b'{"', b'{"verdict":"pass","', 1),  # a repeated key
        ParityRecord(logged_failing.content.replace(b'"blocked"', b'"pass"')),
        None,
        tmp_path / "absent.json",
    ]
    for source in tampered:
        code = _code(require_parity_pass, source, **NOW, history=log)
        assert code == "parity_record_invalid"
    assert _resealed(good) == good


def test_a_record_file_round_trips_and_is_never_overwritten(logged, log, tmp_path):
    path = tmp_path / "record.json"
    assert logged.write(path) == logged.record_digest
    assert require_parity_pass(path, **NOW, history=log) == logged
    assert _code(logged.write, path) == "output_exists"


def test_a_pipeline_defect_is_not_a_model_verdict_but_cannot_pass(checks, monkeypatch, tmp_path):
    # Only the control's own import is broken, so the model itself is in parity.
    monkeypatch.setattr(
        control, "build_single_date", lambda *a, **k: build_single_date(*a, **k)[1:]
    )
    log = tmp_path / "runs.jsonl"
    create_history(log)
    record = run_and_record(load_spec(SPEC), log, **checks)
    payload = record.payload
    assert payload["classification"] == "pipeline_defect"
    assert record.blocked_by == ("pipeline_defect",) and record.verdict == "blocked"
    assert payload["tabular_control"]["action"] == "pipeline_defect_fix_before_baseline_lock"
    assert len(payload["tabular_control"]["mismatches"]) == parity_record.MAX_MISMATCHES
    assert payload["tabular_control"]["mismatch_count"] > parity_record.MAX_MISMATCHES
    assert _code(require_parity_pass, record, **NOW, history=log) == "parity_blocked"


def test_a_perturbation_that_could_not_be_checked_blocks(panel, checks):
    record = build_record(load_spec(SPEC), **checks | {"panel": replace(panel, truth=None)})
    assert record.blocked_by == tuple(
        f"perturbation_not_checked:{name}"
        for name in ("late_corporate_action", "universe_change", "halt")
    )


class _TinyAndReversedOnAPart(type(reference_model())):
    """Scores far below the tolerance, ranked the other way round on less than the full panel."""

    def train_path(self, chunk):
        by = 1e-12 if len(chunk.sessions) == 80 else -1e-12
        return {s: self._scaled(found, by) for s, found in super().train_path(chunk).items()}

    def serve_path(self, state, session):
        found, seen = super().serve_path(state, session)
        return self._scaled(found, 1e-12), seen

    @staticmethod
    def _scaled(forecast, by):
        return {entity: score * by for entity, score in forecast.items()}


class _Scaled(type(reference_model())):
    """The reference model with every score multiplied by one factor, equally in both modes."""

    def __init__(self, by):
        super().__init__()
        object.__setattr__(self, "by", by)

    def train_path(self, chunk):
        return {s: self._scaled(found) for s, found in super().train_path(chunk).items()}

    def serve_path(self, state, session):
        found, seen = super().serve_path(state, session)
        return self._scaled(found), seen

    def _scaled(self, forecast):
        return {entity: score * self.by for entity, score in forecast.items()}


def test_a_rerun_that_reverses_the_ranking_within_the_tolerance_blocks(checks, tmp_path):
    made = itertools.count()
    turning = checks | {"model_factory": lambda: _Scaled(1e-12 if next(made) == 0 else -1e-12)}
    log = tmp_path / "runs.jsonl"
    create_history(log)
    record = run_and_record(load_spec(SPEC), log, **turning)
    compared = record.payload["comparison"]
    assert 0 < compared["rerun_max_abs_difference"] < SPEC["max_abs_difference"]
    assert compared["train_serve_bitwise_equal"] and record.payload["flips"]["count"] == 0
    flips, decided = compared["rerun_flips"], compared["rerun_decisions_compared"]
    assert 0 < flips["train"] == flips["serve"] <= decided["serve"] == decided["train"]
    assert flips["total"] == flips["train"] + flips["serve"]
    assert record.blocked_by == ("rerun_flips",) and record.verdict == "blocked"
    terms = record.plan_terms()
    assert terms["measured_rerun_flips"] == flips and terms["verdict"] == "blocked"
    assert terms["rerun_decisions_compared"] == decided
    assert _code(require_parity_pass, record, **NOW, history=log) == "parity_blocked"


def test_rerun_decision_counts_are_judged_and_required(logged):
    good = logged.payload
    loose = good["comparison"] | {"rerun_bitwise_equal": False}

    def edited(compared, **verdict):
        return _resealed(good | {"comparison": compared} | verdict)

    assert ParityRecord.load(edited(loose)).verdict == "pass"
    flipped = {"rerun_flips": {"train": 0, "serve": 1, "total": 1}}
    unmeasured = {"rerun_decisions_compared": loose["rerun_decisions_compared"] | {"serve": 0}}
    for change, reason in ((flipped, "rerun_flips"), (unmeasured, "rerun_nothing_compared")):
        assert _code(ParityRecord.load, edited(loose | change)) == "parity_record_invalid"
        blocked = {"verdict": "blocked", "classification": "parity_failure"}
        assert ParityRecord.load(edited(loose | change, blocked_by=[reason], **blocked))
    bad = [good["comparison"] | flipped]  # bitwise equal, yet flipped
    bad += [{key: value for key, value in loose.items() if key != name} for name in loose]
    for name in ("rerun_flips", "rerun_decisions_compared"):
        for path in loose[name]:
            short = {key: value for key, value in loose[name].items() if key != path}
            bad.append(loose | {name: short})
            bad += [loose | {name: loose[name] | {path: v}} for v in (None, -1, True, 0.0, "0")]
    for counts in ({"train": 1, "serve": 0, "total": 0}, dict(train=0, serve=9**9, total=9**9)):
        bad.append(loose | {"rerun_flips": counts})
    for compared in bad:
        assert _code(ParityRecord.load, edited(compared)) == "parity_record_invalid"


def test_a_ranking_reversed_within_the_tolerance_under_a_perturbation_blocks(checks, tmp_path):
    log = tmp_path / "runs.jsonl"
    create_history(log)
    model = checks | {"model_factory": _TinyAndReversedOnAPart}
    record = run_and_record(load_spec(SPEC), log, **model)
    payload = record.payload
    # Every difference is within the tolerance, and the two paths agree on the whole panel.
    assert payload["comparison"]["train_serve_bitwise_equal"] and payload["flips"]["count"] == 0
    batches = next(r for r in payload["perturbations"] if r["name"] == "batch_size")
    for item in (*batches["comparisons"], *batches["parity"]):
        assert 0 < item["max_abs_difference"] < SPEC["max_abs_difference"] and item["flips"] > 0
    assert "perturbation_flips:batch_size" in record.blocked_by and record.verdict == "blocked"
    assert all(reason.startswith("perturbation_flips:") for reason in record.blocked_by)
    assert _code(require_parity_pass, record, **NOW, history=log) == "parity_blocked"


@pytest.mark.parametrize("where", ["comparisons", "parity"])
def test_perturbation_decision_counts_are_judged_and_required(logged, where):
    def edited(change, *, drop=None, **verdict):
        payload = logged.payload
        item = payload["perturbations"][0][where][0]
        item.update(change)
        item.pop(drop, None)
        return _resealed(payload | verdict)

    name = logged.payload["perturbations"][0]["name"]
    for change, reason in (
        ({"flips": 1}, f"perturbation_flips:{name}"),
        ({"flips": 0, "decisions_compared": 0}, f"perturbation_nothing_compared:{name}"),
    ):
        assert _code(ParityRecord.load, edited(change)) == "parity_record_invalid"  # still "pass"
        blocked = {"verdict": "blocked", "classification": "parity_failure"}
        assert ParityRecord.load(edited(change, blocked_by=[reason], **blocked))
    for key in ("flips", "decisions_compared"):
        assert _code(ParityRecord.load, edited({}, drop=key)) == "parity_record_invalid"
        for value in (None, -1, True, 0.0, "0"):
            assert _code(ParityRecord.load, edited({key: value})) == "parity_record_invalid"
    assert _code(ParityRecord.load, edited({"flips": 10**9})) == "parity_record_invalid"


class _ServesNothingAtFirst(type(reference_model())):
    def serve_path(self, state, session):
        found, seen = super().serve_path(state, session)
        return (found if len(state) else {}), seen


def test_a_missing_forecast_is_recorded_as_an_infinite_difference(panel, checks, monkeypatch):
    # Only the unperturbed comparison is judged here, so the perturbations are the reference's.
    steady = parity_record.run_all_perturbations(
        reference_model, panel, planner=checks["planner"], limits=BookLimits()
    )
    monkeypatch.setattr(parity_record, "run_all_perturbations", lambda *_, **__: steady)
    record = build_record(load_spec(SPEC), **checks | {"model_factory": _ServesNothingAtFirst})
    compared = record.payload["comparison"]
    assert compared["max_abs_difference"] == "infinite" and compared["missing_pair_count"] > 0
    assert {"missing_pairs", "difference_above_tolerance"} <= set(record.blocked_by)


def test_build_refuses_inputs_that_would_make_the_record_untrue(panel, checks, tmp_path):
    spec = load_spec(SPEC)
    for change, code in (
        ({"code_digest": "abc"}, "digest_invalid"),
        ({"token_digest": "d" * 64}, "parity_token_changed"),
        ({"hardware": {}}, "hardware_invalid"),
        ({"hardware": {"device": float("nan")}}, "hardware_invalid"),
        ({"panel": replace(panel, label=None, truth=None)}, "panel_not_synthetic"),
    ):
        assert _code(build_record, spec, **checks | change) == code
    path = tmp_path / "spec.json"
    path.write_bytes(dump_pinned_spec(spec).replace(b"1e-09", b"1e-01"))
    assert _code(build_record, path, **checks) == "spec_digest_mismatch"


def test_code_path_digest_follows_the_model_source(tmp_path):
    source = tmp_path / "model.py"
    source.write_text("A = 1\n")
    first = code_path_digest(source)
    assert first == code_path_digest(source) != code_path_digest()
    source.write_text("A = 2\n")
    assert code_path_digest(source) != first
    assert _code(code_path_digest, source, source) == "code_ambiguous"
    assert _code(code_path_digest, tmp_path / "absent.py") == "code_unreadable"


def test_code_path_digest_covers_the_turnover_arithmetic(monkeypatch):
    whole = code_path_digest()
    fewer = tuple(name for name in parity_record.CODE_PACKAGES if name != "tessera_trading")
    assert len(fewer) == len(parity_record.CODE_PACKAGES) - 1
    monkeypatch.setattr(parity_record, "CODE_PACKAGES", fewer)
    assert code_path_digest() != whole


def test_the_first_recorded_run_pins_the_spec_and_equal_runs_give_equal_bytes(
    checks, passing, failing, tmp_path, monkeypatch
):
    monkeypatch.setattr(parity_record, "run_all_perturbations", run_all_perturbations)
    log, first = tmp_path / "runs.jsonl", spec_digest(load_spec(SPEC))
    create_history(log)
    looser = load_spec(SPEC | {"max_abs_difference": 1.0})
    check_spec_not_newer(spec_digest(looser), log)  # nothing is recorded yet
    blocked = append_run(log, failing)  # a blocked run pins the spec as well
    check_spec_not_newer(first, log)
    newer = "parity_spec_newer_than_first_run"
    assert _code(check_spec_not_newer, spec_digest(looser), log) == newer

    def never():
        raise AssertionError("the model ran")

    unrun = checks | {"model_factory": never}
    assert _code(run_and_record, looser, log, **unrun) == newer
    assert _code(build_record, looser, first_recorded_spec_digest=first, **unrun) == newer
    again = run_and_record(load_spec(SPEC), log, **checks)  # a second, separate build
    evidence = again.payload["history"]
    assert _resealed(again.payload | {"history": None}) == passing.payload
    history = load_history(log)
    assert [run["record_digest"] for run in history] == [
        blocked.record_digest,
        again.record_digest,
    ]
    assert evidence == {
        "run": 2,
        "first_spec_digest": first,
        "previous_entry_digest": history[0]["entry_digest"],
    }
    assert _code(append_run, log, again) == "parity_record_already_logged"


def test_a_log_is_only_started_explicitly(checks, passing, tmp_path):
    log = tmp_path / "runs.jsonl"

    def never():
        raise AssertionError("the model ran")

    unrun = checks | {"model_factory": never}
    assert _code(load_history, log) == "parity_history_missing"
    assert _code(append_run, log, passing) == "parity_history_missing"
    assert _code(run_and_record, load_spec(SPEC), log, **unrun) == "parity_history_missing"
    assert not log.exists()
    create_history(log)
    assert load_history(log) == ()
    append_run(log, passing)
    before = log.read_bytes()
    assert _code(create_history, log) == "parity_history_exists"
    assert log.read_bytes() == before
    assert _code(create_history, tmp_path / "absent" / "runs.jsonl") == "output_unwritable"


def test_an_edited_run_log_is_refused(passing, log, tmp_path):
    runs = load_history(log)
    digest = spec_digest(load_spec(SPEC))
    for edited in (
        runs[1:],  # the first run is dropped
        [runs[0] | {"spec_digest": "d" * 64}, runs[1]],
        [runs[0], runs[0]],
        [{}],
        ["run"],
    ):
        assert _code(check_spec_not_newer, digest, edited) == "parity_history_invalid"
    broken = tmp_path / "runs.jsonl"
    broken.write_text("{")
    assert _code(append_run, broken, passing) == "parity_history_invalid"


# -- command line --------------------------------------------------------------------------------

SHAPE = ("--seed", "7", "--sessions", "80", "--names", "14")


@pytest.fixture
def enabled(monkeypatch):
    """The trading module on this instance; tests switch it off with ``enabled["on"] = False``."""
    state = {"on": True}
    monkeypatch.setattr(trading_plugins, "configure_for_state", lambda *a, **k: None)
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: state["on"])
    return state


@pytest.fixture
def cli(enabled, capsys, tmp_path):
    """Runs a verb and returns its exit code, stdout and stderr."""

    def call(*argv):
        parser = argparse.ArgumentParser()
        parity_cli.add_parser(parser.add_subparsers(required=True))
        options = ["parity", "--state-dir", str(tmp_path), *map(str, argv)]
        code = trading_plugins.run_trading_cli(parser.parse_args(options))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return call


@pytest.fixture
def pinned(tmp_path):
    path = tmp_path / "spec.json"
    write_spec(load_spec(SPEC), path)
    return path


@pytest.fixture
def no_run(monkeypatch):
    """Fails the test if a model is made."""

    def never():
        raise AssertionError("the model ran")

    monkeypatch.setattr(parity_cli, "MODELS", {"reference": never, "failing": never})


def _refused(result, code):
    exit_code, out, err = result
    assert (exit_code, out) == (2, "") and err.startswith(f"{code}: "), result


def test_the_entry_point_names_the_parser():
    path = ROOT / "packages" / "tessera-trading-parity" / "pyproject.toml"
    project = tomllib.loads(path.read_text())["project"]
    assert project["entry-points"][trading_plugins.CLI_GROUP] == {
        "parity": f"{parity_cli.__name__}:{parity_cli.add_parser.__name__}"
    }


def test_cli_run_prints_writes_and_logs_a_pass_that_verify_accepts(cli, pinned, tmp_path):
    output, log = tmp_path / "record.json", tmp_path / "runs.jsonl"
    history = ("--history", log)
    code, out, err = cli(
        "run", "--spec", pinned, *SHAPE, "--output", output, *history, "--new-history"
    )
    assert (code, err) == (0, "")
    assert output.read_text() == out
    record = ParityRecord.load(out.encode())
    payload = record.payload
    assert payload["format"] == RECORD_FORMAT and record.verdict == "pass"
    assert payload["code_digest"] == code_path_digest()
    assert payload["hardware"] == parity_cli.local_hardware()
    assert [run["record_digest"] for run in load_history(log)] == [record.record_digest]

    code, out, err = cli("verify", "--record", output, "--spec", pinned, *history)
    assert (code, err) == (0, "")
    shown = json.loads(out)
    assert shown["verdict"] == "pass" and shown["parity_record_digest"] == record.record_digest
    assert shown["code_digest"] == payload["code_digest"]


def test_cli_run_of_the_failing_model_exits_three_and_verify_refuses_it(cli, pinned, tmp_path):
    output, log = tmp_path / "record.json", tmp_path / "runs.jsonl"
    code, out, err = cli(
        "run",
        *("--spec", pinned, "--model", "failing", *SHAPE, "--output", output),
        *("--history", log, "--new-history"),
    )
    assert code == 3 and err.startswith("parity_blocked: ")
    assert ParityRecord.load(out.encode()).verdict == "blocked"
    assert len(load_history(log)) == 1  # a blocked run is logged too
    _refused(cli("verify", "--record", output, "--history", log), "parity_blocked")


def test_cli_verify_refuses_a_tampered_or_mismatched_record(cli, logged, log, pinned, tmp_path):
    path = tmp_path / "record.json"
    logged.write(path)
    now = {"--code-digest": CODE, "--hardware": json.dumps(HARDWARE), "--history": log}

    def verify(record=path, **changes):
        options = now | {f"--{name.replace('_', '-')}": value for name, value in changes.items()}
        return cli(
            "verify", "--record", record, *(part for item in options.items() for part in item)
        )

    assert verify(spec=pinned)[0] == 0
    _refused(verify(code_digest="d" * 64), "parity_code_changed")
    _refused(verify(token_digest="d" * 64), "parity_token_changed")
    _refused(verify(hardware='{"device":"gpu"}'), "parity_hardware_changed")
    _refused(verify(hardware="{"), "hardware_invalid")
    _refused(verify(history=tmp_path / "absent.jsonl"), "parity_history_missing")
    _refused(cli("verify", "--record", path), "parity_history_required")
    # The default is the installed code's digest.
    _refused(cli("verify", "--record", path, "--history", log), "parity_code_changed")
    other = tmp_path / "other.json"
    write_spec(load_spec(SPEC | {"max_abs_difference": 1.0}), other)
    _refused(verify(spec=other), "parity_spec_changed")
    tampered = tmp_path / "tampered.json"
    tampered.write_bytes(path.read_bytes().replace(CODE.encode(), b"d" * 64))
    _refused(verify(tampered, code_digest="d" * 64), "parity_record_invalid")
    _refused(verify(tmp_path / "absent.json"), "parity_record_invalid")


def test_cli_run_refuses_bad_input_before_a_model_runs(cli, no_run, pinned, tmp_path):
    log = tmp_path / "runs.jsonl"
    history = ("--history", log)
    _refused(cli("run", "--spec", pinned, *SHAPE), "parity_history_required")
    _refused(cli("run", "--spec", pinned, *SHAPE, "--new-history"), "parity_history_required")
    _refused(cli("run", "--spec", pinned, *SHAPE, *history), "parity_history_missing")
    bad = tmp_path / "bad.json"
    bad.write_bytes(pinned.read_bytes().replace(b"1e-09", b"1e-01"))
    _refused(cli("run", "--spec", bad, *history), "spec_digest_mismatch")
    bad.write_text(json.dumps(SPEC))  # a spec that is not pinned
    _refused(cli("run", "--spec", bad, *history), "spec_invalid")
    _refused(cli("run", "--spec", tmp_path / "absent.json", *history), "spec_unreadable")
    for options, code in (
        (("--code-digest", "d" * 64), "parity_code_changed"),
        (("--hardware", "[]"), "hardware_invalid"),
        (("--sessions", "5"), "parameter_invalid"),
        (("--output", pinned), "output_exists"),
        (("--output", tmp_path / "absent" / "record.json"), "output_unwritable"),
        (("--output", log), "output_exists"),
    ):
        _refused(cli("run", "--spec", pinned, *SHAPE, *history, "--new-history", *options), code)
    assert load_spec(json.loads(pinned.read_bytes())["spec"]) == load_spec(SPEC)
    assert not log.exists()


def test_cli_run_refuses_a_spec_newer_than_the_first_logged_run(cli, no_run, failing, tmp_path):
    log, newer = tmp_path / "runs.jsonl", tmp_path / "newer.json"
    create_history(log)
    append_run(log, failing)
    before = log.read_bytes()
    write_spec(load_spec(SPEC | {"max_abs_difference": 1.0}), newer)
    result = cli("run", "--spec", newer, *SHAPE, "--history", log)
    _refused(result, "parity_spec_newer_than_first_run")
    restarted = cli("run", "--spec", newer, *SHAPE, "--history", log, "--new-history")
    _refused(restarted, "parity_history_exists")
    assert log.read_bytes() == before


def test_cli_verbs_are_refused_where_trading_is_not_enabled(cli, enabled, no_run, pinned):
    enabled["on"] = False
    _refused(cli("run", "--spec", pinned), "trading_module_disabled")
    _refused(cli("verify", "--record", pinned), "trading_module_disabled")
