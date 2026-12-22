"""The security-master graduation calibration report (WS-E, spec section 5.2) on synthetic
samples. The package's label stays experimental."""

from __future__ import annotations

import dataclasses
import json

import pytest
from secmaster_fixture import FILERS  # noqa: F401 - puts the packages on sys.path
from tessera_trading_securitymaster import DEFAULT_POLICY, security_id
from tessera_trading_securitymaster._scope import LICENCE_LABEL
from tessera_trading_securitymaster.calibration import (
    TERMINAL_CLASSES,
    CalibrationError,
    CalibrationSample,
    Resolution,
    calibration_report,
    load_sample,
    report_bytes,
    resolve_sample,
)
from test_trading_securitymaster import (  # noqa: F401 - fixtures
    _by_symbol,
    built,
    trading_on,
)

from tessera_control.licensed_labels import is_experimental_label

CRITERIA = {
    "sample_size",
    "stratification",
    "terminal_reason_accuracy",
    "cash_merger_return",
    "unknown_share_count",
    "unknown_share_dollar_volume",
    "ticker_reuse",
}


def _world(count=304):
    """A sample the resolver answers perfectly: (sample content, resolutions, answers)."""
    labels, resolutions = [], []
    for i in range(count):
        sid = security_id(f"SYN{i}:2004-01-02")
        reason = TERMINAL_CLASSES[i % 3]
        cash = reason == "acquired"
        labels.append(
            {
                "security_id": sid,
                "ticker": "SYNR" if i < 2 else f"SYN{i}",
                "delisted_on": f"{2004 + i % 19}-06-30",
                "terminal_class": reason,
                "cite": f"synthetic filing {i}",
                "final_return": 0.05 if cash else -0.3,
                "trailing_dollar_volume": 100.0,
                "recycled_ticker": i < 2,
            }
        )
        resolutions.append(Resolution(sid, reason, cash, 0.05 if cash else -0.3))
    checks = [
        {"ticker": "SYNR", "on": f"{2004 + i}-03-01", "security_id": labels[i]["security_id"]}
        for i in range(2)
    ]
    answers = {(c["ticker"], c["on"]): (c["security_id"],) for c in checks}
    return (
        {"sample_id": "synthetic", "labels": labels, "ticker_checks": checks},
        resolutions,
        answers,
    )


def _report(content, resolutions, answers):
    return calibration_report(CalibrationSample.model_validate(content), resolutions, answers)


def _failed(report):
    return {name for name, item in report["criteria"].items() if item["status"] != "pass"}


def _change(resolutions, indexes, **changes):
    return [
        dataclasses.replace(r, **changes) if i in indexes else r for i, r in enumerate(resolutions)
    ]


def test_a_perfect_sample_passes_every_measured_criterion_and_graduates_nothing():
    report = _report(*_world())
    assert set(report["criteria"]) == CRITERIA and _failed(report) == set()
    assert report["measured_pass"] is True
    assert report["not_measured"] == ["identity", "point_in_time", "sensitivity"]
    assert report["licence_label"] == LICENCE_LABEL == "secmaster-experimental"
    assert is_experimental_label(LICENCE_LABEL)


def test_the_sample_needs_three_hundred_lifecycles_in_every_year_and_class():
    assert "sample_size" not in _failed(_report(*_world(300)))
    small = _report(*_world(299))
    assert _failed(small) == {"sample_size"} and small["measured_pass"] is False
    content, resolutions, answers = _world()
    for label in content["labels"]:
        if label["delisted_on"].startswith("2010"):
            label["delisted_on"] = "2011-06-30"
    thin = _report(content, resolutions, answers)
    assert thin["criteria"]["stratification"]["thin_years"] == [2010]
    assert _failed(thin) == {"stratification"}
    content["labels"][5]["delisted_on"] = "2023-01-03"
    assert (
        _report(content, resolutions, answers)["criteria"]["stratification"]["outside_years"] == 1
    )


def test_terminal_reason_accuracy_needs_ninety_five_percent():
    content, resolutions, answers = _world(300)
    wrong = [i for i in range(300) if i % 3 == 1]  # bankruptcies called voluntary
    at_bar = _report(content, _change(resolutions, wrong[:15], reason="voluntary"), answers)
    assert at_bar["criteria"]["terminal_reason_accuracy"]["share"] == pytest.approx(0.95)
    assert _failed(at_bar) == set()
    below = _report(content, _change(resolutions, wrong[:16], reason="voluntary"), answers)
    assert _failed(below) == {"terminal_reason_accuracy"}


def test_cash_merger_returns_must_be_within_fifty_basis_points():
    content, resolutions, answers = _world(300)
    cash = [i for i in range(300) if i % 3 == 0]
    edge = _report(content, _change(resolutions, cash, final_return=0.055), answers)
    assert edge["criteria"]["cash_merger_return"]["within"] == 100
    five = _report(content, _change(resolutions, cash[:5], final_return=0.0551), answers)
    assert _failed(five) == set()
    six = _report(content, _change(resolutions, cash[:6], final_return=0.0551), answers)
    assert _failed(six) == {"cash_merger_return"}
    # A confident term with no return to compare is a miss, not a smaller denominator.
    none = _report(content, _change(resolutions, cash[:6], final_return=None), answers)
    assert _failed(none) == {"cash_merger_return"}
    empty = _report(content, _change(resolutions, cash, confident_cash_terms=False), answers)
    assert empty["criteria"]["cash_merger_return"]["status"] == "not_evaluated"
    assert empty["measured_pass"] is False


def test_unknown_share_is_bounded_by_count_and_by_dollar_volume():
    content, resolutions, answers = _world(300)
    unknown = [i for i in range(300) if i % 3 == 2]
    few = _report(content, _change(resolutions, unknown[:6], reason="unknown"), answers)
    assert _failed(few) == set()
    many = _report(content, _change(resolutions, unknown[:16], reason="unknown"), answers)
    assert _failed(many) >= {"unknown_share_count", "unknown_share_dollar_volume"}
    content["labels"][unknown[0]]["trailing_dollar_volume"] = 10_000.0
    heavy = _report(content, _change(resolutions, unknown[:1], reason="unknown"), answers)
    assert _failed(heavy) == {"unknown_share_dollar_volume"}
    content["labels"][0]["trailing_dollar_volume"] = None
    gap = _report(content, resolutions, answers)["criteria"]["unknown_share_dollar_volume"]
    assert (gap["status"], gap["missing_volume"]) == ("not_evaluated", 1)


def test_recycled_tickers_need_a_full_audit_with_no_mixing():
    content, resolutions, answers = _world()
    first, second = sorted(answers)
    mixed = _report(content, resolutions, {**answers, first: answers[second]})
    assert mixed["criteria"]["ticker_reuse"]["status"] == "fail"
    assert [m["on"] for m in mixed["criteria"]["ticker_reuse"]["mixed"]] == [first[1]]
    both = _report(content, resolutions, {**answers, first: answers[first] + answers[second]})
    assert both["criteria"]["ticker_reuse"]["status"] == "fail"
    silent = _report(content, resolutions, {**answers, first: ()})
    assert silent["criteria"]["ticker_reuse"]["status"] == "not_evaluated"
    partial = {**content, "ticker_checks": content["ticker_checks"][:1]}
    report = _report(partial, resolutions, {first: answers[first]})
    assert report["criteria"]["ticker_reuse"]["unaudited_tickers"] == ["SYNR"]
    assert _failed(report) == {"ticker_reuse"}


def test_tickers_are_compared_in_upper_case_as_the_master_resolves_them():
    content, resolutions, _ = _world()
    for label in content["labels"][:2]:
        label["recycled_ticker"] = False  # only the shared ticker shows the reuse
    content["labels"][1]["ticker"] = "synr"
    content["ticker_checks"][1]["ticker"] = "Synr"
    answers = {(c["ticker"], c["on"]): (c["security_id"],) for c in content["ticker_checks"]}
    reuse = _report(content, resolutions, answers)["criteria"]["ticker_reuse"]
    assert (reuse["status"], reuse["recycled_tickers"]) == ("pass", 1)
    first = content["ticker_checks"][0]
    partial = {**content, "ticker_checks": [first]}
    answers = {(first["ticker"], first["on"]): (first["security_id"],)}
    reuse = _report(partial, resolutions, answers)["criteria"]["ticker_reuse"]
    assert (reuse["status"], reuse["unaudited_tickers"]) == ("not_evaluated", ["SYNR"])
    with pytest.raises(ValueError, match="one ticker and day twice"):
        CalibrationSample.model_validate(
            {**content, "ticker_checks": [first, {**first, "ticker": "synr"}]}
        )


def test_the_sample_and_the_report_have_canonical_digests():
    content, resolutions, answers = _world()
    sample = CalibrationSample.model_validate(content)
    shuffled = CalibrationSample.model_validate({**content, "labels": content["labels"][::-1]})
    assert shuffled.canonical_bytes() == sample.canonical_bytes()
    assert load_sample(sample.canonical_bytes(), sample.digest).digest == sample.digest
    with pytest.raises(CalibrationError, match="digest_mismatch"):
        load_sample(sample.canonical_bytes(), "0" * 64)
    with pytest.raises(CalibrationError, match="not_canonical"):
        load_sample(sample.canonical_bytes() + b"\n", sample.digest)
    report = calibration_report(sample, resolutions, answers)
    assert report["sample_digest"] == sample.digest
    assert calibration_report(shuffled, resolutions[::-1], answers) == report
    assert json.loads(report_bytes(report)) == report
    with pytest.raises(CalibrationError, match="report_digest_mismatch"):
        report_bytes({**report, "measured_pass": False})


def test_uncovered_or_repeated_evidence_is_refused():
    content, resolutions, answers = _world(5)
    with pytest.raises(CalibrationError, match="cover exactly"):
        _report(content, resolutions[1:], answers)
    with pytest.raises(CalibrationError, match="two resolutions"):
        _report(content, [*resolutions, resolutions[0]], answers)
    with pytest.raises(CalibrationError, match="ticker answers"):
        _report(content, resolutions, {})
    with pytest.raises(ValueError, match="one security twice"):
        CalibrationSample.model_validate({**content, "labels": [content["labels"][0]] * 2})


def test_the_report_reads_a_real_built_master(built):  # noqa: F811
    service, _ = built
    cash = _by_symbol(service, "CASHT", "2010-01-04")
    lost = security_id("NOTHERE:2005-01-03")
    label = {"terminal_class": "acquired", "cite": "synthetic", "trailing_dollar_volume": 1.0}
    sample = CalibrationSample.model_validate(
        {
            "sample_id": "fixture",
            "labels": [
                {**label, "security_id": cash, "ticker": "CASHT", "delisted_on": "2015-06-30"},
                {**label, "security_id": lost, "ticker": "NOTHERE", "delisted_on": "2015-06-30"},
            ],
            "ticker_checks": [{"ticker": "CASHT", "on": "2010-01-04", "security_id": cash}],
        }
    )
    resolutions, answers = resolve_sample(sample, service.master(), policy=DEFAULT_POLICY)
    found = {r.security_id: r for r in resolutions}
    assert found[cash].reason == "acquired" and found[cash].confident_cash_terms
    assert found[cash].final_return is not None
    assert found[lost] == Resolution(lost, "unknown")
    assert answers == {("CASHT", "2010-01-04"): (cash,)}
    report = calibration_report(sample, resolutions, answers)
    assert report["criteria"]["terminal_reason_accuracy"]["correct"] == 1
    assert report["measured_pass"] is False
