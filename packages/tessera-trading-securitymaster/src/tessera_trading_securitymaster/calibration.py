"""The graduation calibration report: resolver answers against a frozen, hand-labelled sample.

The security master is experimental until its owner signs off a calibration. This module only
*measures*: it never changes the package's label, and a passing report graduates nothing on its
own. The hand labels are one file (canonical JSON, one digest); the report repeats that digest,
the thresholds it used and every count, and has a digest of its own.

Every criterion fails closed. One that cannot be computed (no high-confidence cash merger, a
missing dollar volume, no recycled ticker audited) is ``not_evaluated`` and does not pass.
Thresholds are starting values for the owner to set (``CalibrationThresholds``).
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ._scope import LICENCE_LABEL, canonical, check_security_id, digest
from ._scope import day as check_day
from .master import SecurityMaster
from .policy import FinalReturnPolicy
from .returns import PriceLookup, _no_prices, final_return

SAMPLE_VERSION = "tessera-secmaster-calibration-sample-v1"
REPORT_VERSION = "tessera-secmaster-calibration-report-v1"
# What a delisted lifecycle's hand label may say. An exchange move is not terminal, and a
# lifecycle nobody could label is not calibration evidence.
TERMINAL_CLASSES = ("acquired", "bankruptcy_or_for_cause", "voluntary")
# Graduation criteria this report does not measure; the owner checks them separately.
NOT_MEASURED = ("identity", "point_in_time", "sensitivity")
_EPSILON = 1e-9

Text = Annotated[str, StringConstraints(min_length=1, max_length=1000)]
Finite = Annotated[float, Field(allow_inf_nan=False)]


class CalibrationError(ValueError):
    """A sample or its resolutions that cannot be calibrated against."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HandLabel(_Frozen):
    """What a person established about one delisted lifecycle, with a citation."""

    security_id: str
    ticker: Text
    delisted_on: str
    terminal_class: Literal["acquired", "bankruptcy_or_for_cause", "voluntary"]
    cite: Text
    # The holder's final return from the last close; needed for a cash merger to be scored.
    final_return: Annotated[float, Field(ge=-1.0, allow_inf_nan=False)] | None = None
    trailing_dollar_volume: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    # True when the ticker was also used by another security at some time.
    recycled_ticker: bool = False

    @model_validator(mode="after")
    def _valid(self) -> HandLabel:
        check_security_id(self.security_id)
        check_day(self.delisted_on, "delisted_on")
        return self


class TickerCheck(_Frozen):
    """Who held a recycled ticker on a day, by hand."""

    ticker: Text
    on: str
    security_id: str

    @model_validator(mode="after")
    def _valid(self) -> TickerCheck:
        check_security_id(self.security_id)
        check_day(self.on, "on")
        return self


class CalibrationSample(_Frozen):
    version: Literal["tessera-secmaster-calibration-sample-v1"] = SAMPLE_VERSION
    sample_id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    labels: Annotated[tuple[HandLabel, ...], Field(min_length=1)]
    ticker_checks: tuple[TickerCheck, ...] = ()

    @model_validator(mode="after")
    def _distinct(self) -> CalibrationSample:
        ids = [label.security_id for label in self.labels]
        if len(set(ids)) != len(ids):
            raise ValueError("the sample labels one security twice")
        checks = [(c.ticker.upper(), c.on) for c in self.ticker_checks]
        if len(set(checks)) != len(checks):
            raise ValueError("the sample checks one ticker and day twice")
        return self

    def canonical_bytes(self) -> bytes:
        """The frozen file. Labels and checks are sorted, so their order never matters."""
        content = self.model_dump(mode="json")
        content["labels"].sort(key=lambda item: item["security_id"])
        content["ticker_checks"].sort(key=lambda item: (item["ticker"], item["on"]))
        return canonical(content).encode("utf-8")

    @property
    def digest(self) -> str:
        return digest(json.loads(self.canonical_bytes()))


def load_sample(content: bytes, expected_digest: str) -> CalibrationSample:
    """Read a frozen sample, refusing another digest or bytes that are not canonical."""
    try:
        sample = CalibrationSample.model_validate(json.loads(content.decode("utf-8")))
    except ValueError as error:
        raise CalibrationError(f"calibration_sample_invalid: {error}") from None
    if sample.canonical_bytes() != content:
        raise CalibrationError("calibration_sample_not_canonical: freeze the canonical bytes")
    if sample.digest != expected_digest:
        raise CalibrationError(
            f"calibration_sample_digest_mismatch: expected {expected_digest}, got {sample.digest}"
        )
    return sample


@dataclass(frozen=True)
class Resolution:
    """What the security master says about one sampled security."""

    security_id: str
    reason: str
    # High-confidence cash terms: the ones the final return would use without a review.
    confident_cash_terms: bool = False
    final_return: float | None = None


@dataclass(frozen=True)
class CalibrationThresholds:
    min_lifecycles: int = 300
    first_year: int = 2004
    last_year: int = 2022
    min_per_year: int = 1
    min_per_class: int = 1
    min_reason_accuracy: float = 0.95
    cash_tolerance: float = 0.0050  # 50 bps
    min_cash_within: float = 0.95
    max_unknown_count_share: float = 0.05
    max_unknown_volume_share: float = 0.02


DEFAULT_THRESHOLDS = CalibrationThresholds()


def resolve_sample(
    sample: CalibrationSample,
    master: SecurityMaster,
    *,
    policy: FinalReturnPolicy,
    prices: PriceLookup = _no_prices,
    guard: Any = None,
) -> tuple[list[Resolution], dict[tuple[str, str], tuple[str, ...]]]:
    """The master's answers for a sample: resolutions, and the security ids it gives for each
    ticker check. A sampled security the master does not hold, or holds as still listed, is
    ``unknown``."""
    resolutions = []
    for label in sample.labels:
        security = master.securities.get(label.security_id)
        terminal = None if security is None else security.terminal
        if security is None or terminal is None:
            resolutions.append(Resolution(label.security_id, "unknown"))
            continue
        merger = next((e for e in security.events if e.kind == "merger"), None)
        confident = merger is not None and (
            merger.confidence == "owner"
            or (merger.confidence == "high" and not merger.needs_review)
        )
        answer = final_return(master, label.security_id, policy=policy, prices=prices, guard=guard)
        resolutions.append(
            Resolution(
                label.security_id,
                str(terminal.details["reason"]),
                confident_cash_terms=confident and terminal.details.get("consideration") == "cash",
                final_return=answer["final_return"],
            )
        )
    answers = {
        (check.ticker, check.on): tuple(
            sorted(match.security_id for match in master.resolve(check.ticker, check.on))
        )
        for check in sample.ticker_checks
    }
    return resolutions, answers


def _criterion(passed: bool | None, **measured: Any) -> dict[str, Any]:
    status = "not_evaluated" if passed is None else "pass" if passed else "fail"
    return {"status": status, **measured}


def calibration_report(
    sample: CalibrationSample,
    resolutions: Iterable[Resolution],
    ticker_answers: Mapping[tuple[str, str], Iterable[str]],
    *,
    thresholds: CalibrationThresholds = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """Every measured graduation criterion. ``measured_pass`` is true only when all pass; the
    criteria in ``not_measured`` still need the owner, and the label stays experimental."""
    resolved: dict[str, Resolution] = {}
    for item in resolutions:
        if item.security_id in resolved:
            raise CalibrationError(f"two resolutions for {item.security_id}")
        resolved[item.security_id] = item
    if set(resolved) != {label.security_id for label in sample.labels}:
        raise CalibrationError("the resolutions do not cover exactly the sampled securities")
    checks = {(c.ticker, c.on): c.security_id for c in sample.ticker_checks}
    if set(ticker_answers) != set(checks):
        raise CalibrationError("the ticker answers do not cover exactly the sample's checks")

    t = thresholds
    labels = sample.labels
    total = len(labels)
    years = Counter(int(label.delisted_on[:4]) for label in labels)
    classes = Counter(label.terminal_class for label in labels)
    wanted_years = range(t.first_year, t.last_year + 1)
    thin_years = [year for year in wanted_years if years[year] < t.min_per_year]
    thin_classes = [name for name in TERMINAL_CLASSES if classes[name] < t.min_per_class]
    outside = sum(count for year, count in years.items() if year not in wanted_years)
    in_scope = total - outside

    correct = sum(resolved[label.security_id].reason == label.terminal_class for label in labels)
    accuracy = correct / total

    cash = [label for label in labels if resolved[label.security_id].confident_cash_terms]
    within = 0
    for label in cash:
        found = resolved[label.security_id].final_return
        if label.final_return is not None and found is not None:
            within += abs(found - label.final_return) <= t.cash_tolerance + _EPSILON
    cash_share = within / len(cash) if cash else None

    unknown = [label for label in labels if resolved[label.security_id].reason == "unknown"]
    unknown_share = len(unknown) / total
    volumes = {label.security_id: label.trailing_dollar_volume for label in labels}
    missing_volume = sum(value is None for value in volumes.values())
    volume_total = sum(value for value in volumes.values() if value is not None)
    volume_share = None
    if not missing_volume and volume_total > 0:
        volume_share = sum(volumes[label.security_id] for label in unknown) / volume_total

    # A ticker is recycled when the labeller says so or two sampled or checked securities held it.
    # Tickers are compared in upper case, as ``SecurityMaster.resolve`` does.
    holders: dict[str, set[str]] = {}
    audited: dict[str, set[str]] = {}
    for label in labels:
        holders.setdefault(label.ticker.upper(), set()).add(label.security_id)
    for (ticker, _on), security in checks.items():
        holders.setdefault(ticker.upper(), set()).add(security)
        audited.setdefault(ticker.upper(), set()).add(security)
    recycled = {label.ticker.upper() for label in labels if label.recycled_ticker}
    recycled |= {ticker for ticker, ids in holders.items() if len(ids) > 1}
    # Fully audited: at least two holders checked, and every sampled holder among them.
    unaudited = sorted(
        ticker
        for ticker in recycled
        if len(audited.get(ticker, ())) < 2 or not holders[ticker] <= audited[ticker]
    )
    mixed, unresolved = [], []
    for (ticker, on), expected in sorted(checks.items()):
        answer = set(ticker_answers[(ticker, on)])
        if answer - {expected}:
            mixed.append({"ticker": ticker, "on": on, "expected": expected})
        elif not answer:
            unresolved.append({"ticker": ticker, "on": on, "expected": expected})
    audit_complete = bool(recycled) and not unaudited and not unresolved

    criteria = {
        "sample_size": _criterion(in_scope >= t.min_lifecycles, lifecycles=in_scope),
        "stratification": _criterion(
            not thin_years and not thin_classes and not outside,
            by_year={str(year): years[year] for year in sorted(years)},
            by_class={name: classes[name] for name in TERMINAL_CLASSES},
            thin_years=thin_years,
            thin_classes=thin_classes,
            outside_years=outside,
        ),
        "terminal_reason_accuracy": _criterion(
            accuracy >= t.min_reason_accuracy - _EPSILON,
            correct=correct,
            total=total,
            share=accuracy,
        ),
        "cash_merger_return": _criterion(
            None if cash_share is None else cash_share >= t.min_cash_within - _EPSILON,
            within=within,
            total=len(cash),
            share=cash_share,
        ),
        "unknown_share_count": _criterion(
            unknown_share <= t.max_unknown_count_share + _EPSILON,
            unknown=len(unknown),
            total=total,
            share=unknown_share,
        ),
        "unknown_share_dollar_volume": _criterion(
            None if volume_share is None else volume_share <= t.max_unknown_volume_share + _EPSILON,
            share=volume_share,
            missing_volume=missing_volume,
        ),
        "ticker_reuse": _criterion(
            False if mixed else True if audit_complete else None,
            recycled_tickers=len(recycled),
            checks=len(checks),
            mixed=mixed,
            unresolved=unresolved,
            unaudited_tickers=unaudited,
        ),
    }
    body = {
        "version": REPORT_VERSION,
        "sample_id": sample.sample_id,
        "sample_digest": sample.digest,
        "licence_label": LICENCE_LABEL,
        "thresholds": asdict(t),
        "criteria": criteria,
        "measured_pass": all(item["status"] == "pass" for item in criteria.values()),
        "not_measured": list(NOT_MEASURED),
    }
    return {**body, "report_digest": digest(body)}


def report_bytes(report: Mapping[str, Any]) -> bytes:
    """The report as one canonical file, refused if its ``report_digest`` does not match."""
    body = {key: value for key, value in report.items() if key != "report_digest"}
    if report.get("report_digest") != digest(body):
        raise CalibrationError("calibration_report_digest_mismatch")
    return canonical(dict(report)).encode("utf-8")
