"""What one optional trading package writes, the next one reads: the shared formats and records.

The packages do not import each other, so only a test that loads both sides sees them drift. Every
forecast, price and score is made up. One ledger is labelled ``real`` with a made-up plan digest,
only to reach the ``replay`` provenance branch; it is evidence of nothing.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from trading_package import trading

trading()
ROOT = Path(__file__).resolve().parents[1]
for _name in ("forecast", "book", "tournament", "replay"):
    _src = str(ROOT / "packages" / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_book import (  # noqa: E402
    ApprovedPlan,
    BookLimits,
    BookState,
    MarketInputs,
    PlannerConfig,
    PlanningState,
    RankBufferPlanner,
)
from tessera_trading_forecast import records as forecast_records  # noqa: E402
from tessera_trading_forecast.surprise import outcome_from_mapping  # noqa: E402
from tessera_trading_replay import calibrate as calibration  # noqa: E402
from tessera_trading_replay import rules  # noqa: E402
from tessera_trading_replay.card_inputs import card_inputs  # noqa: E402
from tessera_trading_replay.ledger import ReplayLedger  # noqa: E402
from tessera_trading_replay.schedule import Step, run_replay  # noqa: E402
from tessera_trading_tournament import TournamentRefused, commitments, paper  # noqa: E402
from tessera_trading_tournament.daily_scores import score_day  # noqa: E402
from tessera_trading_tournament.freeze import register_contestant  # noqa: E402
from tessera_trading_tournament.gate_card import GateCard  # noqa: E402
from tessera_trading_tournament.monitors import (  # noqa: E402
    Figure,
    RollbackCalibration,
    RollbackDetector,
    planned_test,
)
from tessera_trading_tournament.season_ledger import SeasonLedger  # noqa: E402

DAY, NEXT_DAY = "2030-01-01", "2030-01-02"
AS_OF = f"{DAY}T12:00:00Z"
TARGET, HORIZON = "residual_return", 1
NAMES = tuple(f"N{i:02d}" for i in range(10))
SCORES = {name: float(i) - 4.5 for i, name in enumerate(NAMES)}
CARD = {
    "question": "Does C beat A over a season?",
    "universe": "synthetic names",
    "daily_statistic": "A crps minus C crps",
    "mid_test_event_rules": "none",
    "void_day_rule": "a day with no labels is void for both",
    "what_a_pass_would_not_show": "anything about real markets",
    "names_primary": True,
}


def _hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _refused(code: str):
    return pytest.raises(TournamentRefused, match=f"^{code}: ")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2029, 12, 31, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _season(root: Path, card: GateCard, clock: Clock) -> SeasonLedger:
    return SeasonLedger.create(
        root,
        "s1",
        gate_card=card,
        universe=NAMES,
        schedule=[{"trading_date": DAY, "cutoff": f"{DAY}T14:00:00Z"}],
        forecast_format=commitments.ForecastFormat(forecast_records.FORMAT, TARGET, HORIZON),
        clock=clock,
    )


# -- forecast -> tournament ------------------------------------------------------------------


def _forecast(sign: int = 1, **changes) -> forecast_records.ForecastFile:
    """Every output type, and a second horizon the season does not score."""
    scores = {name: sign * value for name, value in SCORES.items()}
    grid = {name: [value + i / 10 for i in range(23)] for name, value in SCORES.items()}
    rows = [
        *forecast_records.rank_score_rows(AS_OF, TARGET, HORIZON, scores),
        *forecast_records.rank_score_rows(AS_OF, TARGET, 5, SCORES),
        *forecast_records.quantile_rows(AS_OF, TARGET, HORIZON, grid),
        *(
            forecast_records.ForecastRow(AS_OF, "N00", TARGET, HORIZON, "sample", str(i), i)
            for i in range(12)  # past ten, where text order and number order differ
        ),
    ]
    given = {"producer": "ridge", "as_of": AS_OF, "rows": tuple(rows)}
    return forecast_records.ForecastFile(**{**given, **changes})


def _outcomes() -> bytes:
    rows = [
        {
            "as_of": AS_OF,
            "instrument": name,
            "target": TARGET,
            "horizon": HORIZON,
            "value": value,
            "known_at": f"{DAY}T20:00:00Z",
            "window_opens_at": f"{DAY}T14:30:00Z",
        }
        for name, value in SCORES.items()
    ]
    for row in rows:
        outcome_from_mapping(row)  # the forecast package reads the same rows
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


def _hand_card() -> GateCard:
    return GateCard(
        **{name: text for name, text in CARD.items() if name != "names_primary"},
        a_comparator="A",
        test="one_sided_hac_pocock",
        look_sizes=(250,),
        clip_level=4.0,
        minimum_detectable_edge=0.1,
        alpha_slice=0.0,
        provenance="replay",
    )


def test_a_forecast_file_is_committed_and_scored_by_a_season(tmp_path):
    clock, card = Clock(), _hand_card()
    with _season(tmp_path, card, clock) as ledger:
        ledger.start(card)
        found = {
            sign: register_contestant(ledger, label, {"sign": sign})["contestant_id"]
            for label, sign in (("up", 1), ("down", -1))
        }
        clock.now = datetime(2030, 1, 1, 13, tzinfo=UTC)
        for sign, ident in found.items():
            forecast = _forecast(sign)
            path = tmp_path / f"{ident}.jsonl"
            fingerprint = forecast_records.write_forecast_file(path, forecast)
            row = commitments.commit_forecast(ledger, ident, DAY, path.read_bytes(), universe=NAMES)
            assert row["status"] == "committed" and row["covered_count"] == len(NAMES)
            assert row["row_count"] == len(forecast.rows)
            stored = ledger.content("commitments", row["seq"])
            assert forecast_records.fingerprint(stored) == fingerprint
        clock.now = datetime(2030, 1, 1, 21, tzinfo=UTC)
        ledger.add_outcome(DAY, _outcomes())
        result = score_day(ledger, DAY)
        assert result["unscored"] == {}
        scored = {row["contestant_id"]: row["value"] for row in ledger.rows("daily_scores")}
        assert scored == pytest.approx({found[1]: 1.0, found[-1]: -1.0})


def test_both_packages_read_the_same_forecast_file():
    content = _forecast().to_bytes()
    parsed = forecast_records.parse_forecast_bytes(content)
    season = commitments.ForecastFormat(forecast_records.FORMAT, TARGET, HORIZON)
    found, scores = commitments.forecast_rank_scores(content, season)
    assert scores == parsed.rank_scores(TARGET, HORIZON) == SCORES
    assert found.as_of == parsed.as_of and set(found.names) == set(NAMES)
    # Made-up data, as the forecast package labels it, is no season entry.
    with _refused("synthetic_forecast_refused"):
        commitments.forecast_rank_scores(_forecast(synthetic=True).to_bytes(), season)


# -- forecast -> book -> paper execution -----------------------------------------------------


def _plan() -> ApprovedPlan:
    """The top five names at equal dollar volume, from the forecast package's own rows."""
    rows = forecast_records.rank_score_rows(AS_OF, TARGET, HORIZON, SCORES)
    state = PlanningState(DAY, BookState(), MarketInputs(dict.fromkeys(NAMES, 1e6)))
    return RankBufferPlanner(PlannerConfig(cost_bps_per_side=10.0)).plan(rows, state, BookLimits())


def _execute(plan) -> dict:
    return paper.execute_plan(
        plan,
        positions={"N00": 10.0},  # not in the plan: sold
        cash=9_000.0,
        opens={name: paper.OpenPrice(100.0, NEXT_DAY, "synthetic") for name in NAMES},
        decision_prices=dict.fromkeys(NAMES, 99.0),
    )


def test_an_approved_plan_is_executed_on_paper_as_an_object_and_as_a_mapping():
    plan = _plan()
    assert dict(plan.target_weights) == pytest.approx(dict.fromkeys(NAMES[5:], 0.2))
    assert isinstance(plan, paper.ApprovedPlan)
    result = _execute(plan)
    assert result["plan_id"] == plan.plan_digest and result["session"] == NEXT_DAY
    assert result["bps_per_side"] == 10.0
    assert result["reconciliation"]["reconciled"] is True
    planned = {row["name"]: row["planned_weight"] for row in result["reconciliation"]["names"]}
    assert planned == {**plan.target_weights, "N00": 0.0}
    sides = {order["name"]: order["side"] for order in result["orders"]}
    assert sides == {"N00": "sell", **dict.fromkeys(NAMES[5:], "buy")}
    traded = sum(order["quantity"] * order["fill_price"] for order in result["orders"])
    assert result["cost"] == pytest.approx(0.001 * traded) and result["cost"] > 0

    assert _execute(plan.to_dict()) == result
    assert _execute(json.loads(json.dumps(plan.to_dict()))) == result


def test_the_books_decision_day_cannot_be_its_execution_session():
    with _refused("not_next_open"):
        paper.execute_plan(
            _plan(),
            positions={},
            cash=1_000.0,
            opens={name: paper.OpenPrice(100.0, DAY, "synthetic") for name in NAMES},
            decision_prices=dict.fromkeys(NAMES, 99.0),
        )


# -- replay -> gate card and monitors --------------------------------------------------------

SEASONS, SEASON_DAYS = 20, 5


def _export(tmp_path: Path, **label) -> dict:
    """Two replayed contestants, their calibration, and its export as a card."""
    ledger = ReplayLedger.create(tmp_path / "replay.jsonl", **label)
    rule = rules.DSimVersusDRec(
        candidate="C",
        comparator="A",
        alpha=0.05,
        dm_horizon=1,
        minimum_days=3,
        nominal_coverage=0.9,
        coverage_tolerance=0.0,
    )
    rules.pin(ledger, rule)
    count = SEASONS * SEASON_DAYS
    days = [(date(2005, 1, 3) + timedelta(days=i)).isoformat() for i in range(count + 1)]
    rng = random.Random(3)
    edge = {day: rng.gauss(0.0, 1.0) for day in days}
    runs = {}
    for contestant in ("A", "C"):
        runs[contestant] = run_replay(
            ledger,
            contestant=contestant,
            settings={"arm": contestant},
            pairing={name: _hex(name) for name in ("architecture", "data", "seeds")},
            initial_weights_digest=_hex("w0"),
            steps=[Step(day, closes) for day, closes in zip(days, days[1:], strict=False)],
            predict=lambda day: {"day": day},
            outcome=lambda day: 0.0,
            score=lambda p, _, c=contestant: {"crps": 9.0 - (edge[p["day"]] if c == "C" else 0.0)},
            update=None,
        )
        ledger.finish_run(runs[contestant])
    settings = calibration.CalibrationSettings(
        test="one_sided_hac_pocock",
        look_sizes=(250,),
        alpha_slice=0.05,
        target_power=0.8,
        power_at_edge=0.16,
        clip_level=4.0,
        hac_lags=0,
        season_length=SEASON_DAYS,
        resampled_seasons=None,
        resample_seed=0,
        target_false_alarm_rate=0.05,
        cusum_allowance=0.5,
    )
    record = calibration.calibrate(
        ledger, settings, candidate_run=runs["C"], comparator_run=runs["A"], metric="crps"
    )
    return json.loads(json.dumps(card_inputs(record, CARD)))  # as the command prints it


def _rollback(export: dict) -> RollbackCalibration:
    fields = export["rollback"]
    return RollbackCalibration(
        **{**fields, "false_alarm_rate": Figure(**fields["false_alarm_rate"])}
    )


def test_figures_replayed_on_real_data_are_pre_registered(tmp_path):
    export = _export(tmp_path, data_label="real", locked_plan_digest=_hex("made-up plan"))
    card = GateCard.from_mapping(export["gate_card"])
    assert card.to_dict() == export["gate_card"]
    assert (card.provenance, card.primary_comparison, card.a_comparator) == ("replay", "C", "A")
    with _season(tmp_path, card, Clock()) as ledger:
        assert ledger.gate_card_digest == card.digest
        ledger.start(card)
        assert ledger.started

    # The season's monitors run on the exported figures.
    differences = [0.1 * (-1) ** i for i in range(250)]
    assert len(planned_test(differences, card, hac_lags=0)["looks"]) == 1
    rollback = _rollback(export)
    rollback.false_alarm_rate.require_pre_registerable()
    detector = RollbackDetector(rollback)
    assert detector.update(0.0)["action"] == "continue"
    drop = -(rollback.threshold + rollback.allowance + 1.0) * rollback.scale
    assert detector.update(drop)["action"] == "rollback"


def test_figures_replayed_on_synthetic_data_are_refused_as_toy(tmp_path):
    export = _export(tmp_path, data_label="synthetic")
    card = GateCard.from_mapping(export["gate_card"])
    assert card.provenance == "toy"
    with _refused("toy_provenance_refused"):
        _season(tmp_path, card, Clock())
    assert not (tmp_path / "tournament").exists()
    with _refused("toy_provenance_refused"):
        _rollback(export).false_alarm_rate.require_pre_registerable()
