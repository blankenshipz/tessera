"""Season ledger, gate card, forecast commitments and freeze rules (S22, items 1-4).

Synthetic seasons only, on a clock the test sets. The season helpers here are shared with the
other tournament test files.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament" / "src"),
)

from tessera_trading_tournament import EVIDENCE_CLASS, TournamentRefused
from tessera_trading_tournament.commitments import (
    FORECAST_FILE_FORMAT,
    ForecastFormat,
    ValidatedForecast,
    commit_forecast,
    forecast_bytes,
)
from tessera_trading_tournament.daily_scores import daily_differences, rank_ic, score_day
from tessera_trading_tournament.freeze import (
    check_settings,
    record_daily_update,
    refuse_retrain,
    register_contestant,
    settings_digest,
)
from tessera_trading_tournament.gate_card import GateCard
from tessera_trading_tournament.season_ledger import SCHEMA_VERSION, TABLES, SeasonLedger

UNIVERSE = [f"N{i:02d}" for i in range(20)]
SETTINGS = {"model": "a", "seed": 1}


def refused(code: str):
    """``pytest.raises`` for one coded refusal."""
    return pytest.raises(TournamentRefused, match=f"^{code}: ")


def assert_labelled(output: dict) -> None:
    assert output["evidence_class"] == EVIDENCE_CLASS == "live_paper_descriptive"
    assert "decides nothing" in output["notice"]


def card(**changes) -> GateCard:
    fields = {
        "question": "Does the primary beat contestant A?",
        "universe": "synthetic-20",
        "a_comparator": "contestant-a",
        "daily_statistic": "rank_ic",
        "test": "one_sided_hac_pocock",
        "look_sizes": (250, 500),
        "clip_level": 4.0,
        "clip_scale": 0.1,
        "minimum_detectable_edge": 0.01,
        "alpha_slice": 0.05,
        "mid_test_event_rules": "None change the test.",
        "void_day_rule": "A failed shared data check voids the day.",
        "what_a_pass_would_not_show": "That any money can be made.",
        "provenance": "replay",
        "primary_comparison": "contestant-b",
    }
    return GateCard(**{**fields, **changes})


def schedule(days: int = 3) -> list[dict[str, str]]:
    """Consecutive days from 2030-01-01, each with a 14:00 UTC cutoff."""
    first = date(2030, 1, 1)
    dates = [(first + timedelta(days=i)).isoformat() for i in range(days)]
    return [{"trading_date": d, "cutoff": f"{d}T14:00:00+00:00"} for d in dates]


class Clock:
    """The ledger's clock, moved by the test."""

    def __init__(self) -> None:
        self.now = datetime(2029, 12, 31, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def to(self, day: str, hour: int, minute: int = 0) -> None:
        self.now = datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+00:00")


class Season:
    """A started season with one frozen contestant."""

    def __init__(
        self,
        root: Path,
        *,
        days: int = 3,
        gate_card: GateCard | None = None,
        forecast_format: ForecastFormat | None = None,
    ) -> None:
        self.root, self.clock, self.card = root, Clock(), gate_card or card()
        self.ledger = SeasonLedger.create(
            root,
            "s1",
            gate_card=self.card,
            universe=UNIVERSE,
            schedule=schedule(days),
            forecast_format=forecast_format,
            clock=self.clock,
        )
        self.ledger.start(self.card)
        self.a = self.contestant("A", SETTINGS)
        self.days = [day["trading_date"] for day in self.ledger.schedule]

    def contestant(self, label: str, settings: dict, **kwargs) -> str:
        return register_contestant(self.ledger, label, settings, **kwargs)["contestant_id"]

    def commit(self, ident: str, day: str, names=UNIVERSE, *, late=False, sign=1) -> dict:
        self.clock.to(day, 14 if late else 13)
        rows = [{"name": n, "forecast": sign * float(i)} for i, n in enumerate(names)]
        return commit_forecast(self.ledger, ident, day, forecast_bytes(rows), universe=UNIVERSE)

    def outcome(self, day: str) -> dict:
        self.clock.to(day, 21)
        rows = [{"name": n, "outcome": float(i)} for i, n in enumerate(UNIVERSE)]
        return self.ledger.add_outcome(day, forecast_bytes(rows))


@pytest.fixture
def season(tmp_path):
    found = Season(tmp_path)
    yield found
    found.ledger.close()


# -- the ledger file -----------------------------------------------------------------------------


def test_the_ledger_is_a_versioned_sidecar_with_the_seven_tables(season):
    path = season.root / "tournament" / "s1" / "ledger.sqlite"
    assert season.ledger.path == path and path.is_file()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 1
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert names == {
        "seasons",
        "contestants",
        "commitments",
        "outcomes",
        "daily_scores",
        "void_days",
        "interventions",
    }


def test_another_ledger_version_is_refused(season):
    with sqlite3.connect(season.ledger.path) as db:
        db.execute("PRAGMA user_version = 2")
    with refused("ledger_version_unsupported"):
        SeasonLedger.open(season.root, "s1")


@pytest.mark.parametrize("season_id", ["../up", "", "A", "a/b", "x" * 65, None])
def test_a_season_id_cannot_leave_the_tournament_directory(tmp_path, season_id):
    with refused("season_id_invalid"):
        SeasonLedger.create(
            tmp_path, season_id, gate_card=card(), universe=UNIVERSE, schedule=schedule()
        )
    assert list(tmp_path.iterdir()) == []


def test_a_season_is_created_once_and_must_exist_to_be_opened(season):
    with refused("season_exists"):
        SeasonLedger.create(
            season.root,
            "s1",
            gate_card=card(),
            universe=UNIVERSE,
            schedule=schedule(),
            clock=season.clock,
        )
    with refused("season_not_found"):
        SeasonLedger.open(season.root, "other")
    with SeasonLedger.open(season.root, "s1") as again:
        assert again.season_id == "s1" and again.started


@pytest.mark.parametrize(
    "days",
    [
        [],
        "2030-01-01",
        [{"trading_date": "2030-01-01"}],
        list(reversed(schedule(2))),
        [schedule(1)[0], schedule(1)[0]],
    ],
)
def test_a_schedule_must_be_strictly_increasing_days_with_cutoffs(tmp_path, days):
    with refused("schedule_invalid"):
        SeasonLedger.create(
            tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=days, clock=Clock()
        )


def _fill_every_table(season: Season) -> None:
    first, second, _ = season.days
    adaptive = season.contestant(
        "B", {"model": "b"}, kind="adaptive", initial_state_digest="0" * 64
    )
    record_daily_update(
        season.ledger,
        adaptive,
        first,
        state_before="0" * 64,
        state_after="1" * 64,
        update_input_digest="2" * 64,
    )
    season.commit(season.a, first)
    season.outcome(first)
    score_day(season.ledger, first)
    season.ledger.add_void_day(second, [])


def test_every_table_refuses_update_delete_and_replace(season):
    _fill_every_table(season)
    db = sqlite3.connect(season.ledger.path)
    try:
        for table in TABLES:
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] > 0, table
            for statement in (
                f"UPDATE {table} SET recorded_at = 'x'",
                f"DELETE FROM {table}",
                f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
            ):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    db.execute(statement)
    finally:
        db.close()
    assert season.ledger.verify_chain()["verified"] is True


def test_the_chain_links_every_table_in_one_sequence(season):
    _fill_every_table(season)
    report = season.ledger.verify_chain()
    assert_labelled(report)
    assert report["rows"] == sum(len(season.ledger.rows(table)) for table in TABLES)
    assert report["head"]["seq"] == report["rows"]


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE commitments SET payload_json = replace(payload_json, '\"row_count\":20', "
        "'\"row_count\":19')",
        "UPDATE commitments SET content = x'00'",
        "UPDATE commitments SET content = NULL",
        "UPDATE commitments SET status = 'missed_cutoff'",
        "UPDATE commitments SET recorded_at = '2029-01-01T00:00:00.000000Z'",
        "UPDATE seasons SET prev_hash = entry_hash WHERE event = 'started'",
        "DELETE FROM contestants",
        "DELETE FROM seasons WHERE event = 'registered'",
    ],
)
def test_the_chain_detects_a_row_changed_behind_the_triggers(season, tamper):
    season.commit(season.a, season.days[0])
    with sqlite3.connect(season.ledger.path) as db:
        for table in TABLES:
            for verb in ("update", "delete"):
                db.execute(f"DROP TRIGGER {table}_no_{verb}")
        assert db.execute(tamper).rowcount == 1
    with refused("ledger_tampered"):
        season.ledger.verify_chain()


def test_a_cut_off_tail_shows_only_against_a_head_recorded_elsewhere(season):
    season.commit(season.a, season.days[0])
    head = season.ledger.head()
    assert season.ledger.verify_chain(head)["head"] == head
    with sqlite3.connect(season.ledger.path) as db:
        db.execute("DROP TRIGGER commitments_no_delete")
        db.execute("DELETE FROM commitments")
    season.ledger.verify_chain()  # the shorter chain is consistent by itself
    with refused("ledger_tampered"):
        season.ledger.verify_chain(head)


@pytest.mark.parametrize(
    "head",
    [
        {},
        {"seq": 1},
        {"seq": True, "entry_hash": "0" * 64},
        {"seq": [1], "entry_hash": "0" * 64},
        {"seq": 1, "entry_hash": "0" * 64, "note": "x"},
    ],
)
def test_a_malformed_expected_head_is_refused(season, head):
    with refused("expected_head_invalid"):
        season.ledger.verify_chain(head)


def test_scoring_refuses_committed_bytes_that_changed(season):
    day = season.days[0]
    season.commit(season.a, day)
    season.outcome(day)
    with sqlite3.connect(season.ledger.path) as db:
        db.execute("DROP TRIGGER commitments_no_update")
        db.execute("UPDATE commitments SET content = x'7b7d'")
    with refused("ledger_tampered"):
        score_day(season.ledger, day)
    assert season.ledger.rows("daily_scores") == []


def test_a_refused_write_leaves_no_row(season):
    before = season.ledger.head()
    with refused("contestant_exists"):
        season.contestant("A", SETTINGS)
    with refused("contestant_not_found"):
        season.commit("f" * 64, season.days[0])
    with refused("not_a_season_day"):
        season.commit(season.a, "2031-01-01")
    assert season.ledger.head() == before


# -- the gate card -------------------------------------------------------------------------------


def test_the_card_digest_covers_every_field_and_survives_a_round_trip():
    pinned = card()
    assert GateCard.from_mapping(pinned.to_dict()).digest == pinned.digest
    changes = {
        "question": "Another?",
        "universe": "u2",
        "a_comparator": "a2",
        "daily_statistic": "other",
        "test": "one_sided_hac_obrien_fleming",
        "look_sizes": (250,),
        "clip_level": 3.0,
        "clip_scale": 0.2,
        "minimum_detectable_edge": 0.02,
        "alpha_slice": 0.01,
        "mid_test_event_rules": "x",
        "void_day_rule": "x",
        "what_a_pass_would_not_show": "x",
        "provenance": "toy",
        "primary_comparison": "c",
    }
    assert set(changes) == set(pinned.__dataclass_fields__)
    digests = {card(**{name: value}).digest for name, value in changes.items()}
    assert len(digests | {pinned.digest}) == len(changes) + 1


def test_a_card_with_unknown_or_missing_fields_is_refused():
    body = card().to_dict()
    with refused("gate_card_invalid"):
        GateCard.from_mapping({**body, "note": "x"})
    del body["void_day_rule"]
    with refused("gate_card_invalid"):
        GateCard.from_mapping(body)


@pytest.mark.parametrize(
    "changes",
    [
        {"question": " "},
        {"test": "two_sided"},
        {"look_sizes": ()},
        {"look_sizes": (500, 250)},
        {"alpha_slice": 0.0},
        {"alpha_slice": 1.0},
        {"primary_comparison": "contestant-a"},
    ],
)
def test_a_malformed_card_is_refused(changes):
    with refused("invalid_field"):
        card(**changes)


def test_a_season_needs_a_card_to_register_and_to_start(tmp_path):
    clock = Clock()
    with refused("gate_card_missing"):
        SeasonLedger.create(
            tmp_path, "s1", gate_card=None, universe=UNIVERSE, schedule=schedule(), clock=clock
        )
    assert not (tmp_path / "tournament").exists()
    with SeasonLedger.create(
        tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=schedule(), clock=clock
    ) as ledger:
        with refused("gate_card_missing"):
            ledger.start(None)
        assert not ledger.started


def test_nothing_is_committed_before_the_season_starts(tmp_path):
    with SeasonLedger.create(
        tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=schedule(), clock=Clock()
    ) as ledger:
        ident = register_contestant(ledger, "A", SETTINGS)["contestant_id"]
        with refused("season_not_started"):
            commit_forecast(ledger, ident, "2030-01-01", b'{"name":"N00"}\n', universe=UNIVERSE)


def test_the_card_is_pinned_and_the_season_started_before_day_one(tmp_path):
    clock = Clock()
    clock.to("2030-01-01", 14)
    with refused("gate_card_after_day_one"):
        SeasonLedger.create(
            tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=schedule(), clock=clock
        )
    clock.to("2030-01-01", 13, 59)
    with SeasonLedger.create(
        tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=schedule(), clock=clock
    ) as ledger:
        assert ledger.gate_card_digest == card().digest
        clock.to("2030-01-01", 14)
        with refused("season_start_after_day_one"):
            ledger.start(card())


def test_an_edited_card_is_refused_before_and_after_the_start(tmp_path):
    clock, edited = Clock(), card(minimum_detectable_edge=0.001)
    with SeasonLedger.create(
        tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=schedule(), clock=clock
    ) as ledger:
        with refused("gate_card_edited"):
            ledger.start(edited)
        assert_labelled(ledger.start(card()))
        ledger.check_card(card())
        with refused("gate_card_edited"):
            ledger.check_card(edited)
        with refused("gate_card_edited"):
            ledger.start(edited)
        with refused("season_already_started"):
            ledger.start(card())


def test_a_toy_card_cannot_be_pre_registered(tmp_path):
    with refused("toy_provenance_refused"):
        SeasonLedger.create(
            tmp_path,
            "s1",
            gate_card=card(provenance="toy"),
            universe=UNIVERSE,
            schedule=schedule(),
            clock=Clock(),
        )
    assert not (tmp_path / "tournament").exists()
    with refused("provenance_invalid"):
        card(provenance="guess")


def test_a_card_with_a_primary_needs_its_clip_scale_to_be_registered(tmp_path):
    with refused("clip_scale_missing"):
        SeasonLedger.create(
            tmp_path,
            "s1",
            gate_card=card(clip_scale=None),
            universe=UNIVERSE,
            schedule=schedule(),
            clock=Clock(),
        )
    assert not (tmp_path / "tournament").exists()
    card(clip_scale=None, primary_comparison=None, alpha_slice=0.0).require_pre_registerable()


def test_a_season_without_a_primary_promotes_nothing_and_spends_no_alpha(tmp_path):
    with refused("alpha_without_primary"):
        card(primary_comparison=None)
    descriptive = card(primary_comparison=None, alpha_slice=0.0)
    assert descriptive.promotable is False and descriptive.alpha_spent == 0.0
    season = Season(tmp_path, gate_card=descriptive)
    summary = season.ledger.summary()
    season.ledger.close()
    assert_labelled(summary)
    assert summary["started"] and not summary["promotable"] and summary["alpha_spent"] == 0.0


def test_the_alpha_slice_is_spent_by_starting(tmp_path):
    with SeasonLedger.create(
        tmp_path, "s1", gate_card=card(), universe=UNIVERSE, schedule=schedule(), clock=Clock()
    ) as ledger:
        assert ledger.summary()["alpha_spent"] == 0.0
        ledger.start(card())
        assert ledger.summary()["alpha_spent"] == 0.05


# -- commitments ---------------------------------------------------------------------------------


def test_a_commitment_keeps_the_exact_bytes_with_their_digest_and_row_count(season):
    day = season.days[0]
    season.clock.to(day, 13, 30)
    content = forecast_bytes([{"name": n, "forecast": 0.5} for n in UNIVERSE[:19]])
    row = commit_forecast(season.ledger, season.a, day, content, universe=UNIVERSE)
    assert_labelled(row)
    assert row["status"] == "committed"
    assert row["sha256"] == hashlib.sha256(content).hexdigest()
    assert (row["row_count"], row["covered_count"], row["universe_count"]) == (19, 19, 20)
    assert row["recorded_at"] == "2030-01-01T13:30:00.000000Z"
    assert season.ledger.content("commitments", row["seq"]) == content


def test_a_file_is_late_from_the_cutoff_itself_and_is_no_entry(season):
    day = season.days[0]
    row = season.commit(season.a, day, late=True)
    assert_labelled(row)
    assert row["status"] == "missed_cutoff"
    assert row["recorded_at"] == row["cutoff"]
    with refused("content_missing"):
        season.ledger.content("commitments", row["seq"])
    season.outcome(day)
    with refused("no_valid_entry"):
        score_day(season.ledger, day)
    season.ledger.verify_chain()


def test_a_forecast_cannot_be_replaced_even_after_a_miss(season):
    season.commit(season.a, season.days[0])
    with refused("already_committed"):
        season.commit(season.a, season.days[0], sign=-1)
    season.commit(season.a, season.days[1], late=True)
    with refused("already_committed"):
        season.commit(season.a, season.days[1])


def test_the_cutoff_passing_during_validation_is_a_miss_not_an_entry(season):
    day = season.days[0]
    season.clock.to(day, 13, 59)

    def slow(content: bytes) -> ValidatedForecast:
        season.clock.to(day, 14)
        return ValidatedForecast(1)

    with refused("missed_cutoff"):
        commit_forecast(season.ledger, season.a, day, b"x", universe=UNIVERSE, validator=slow)
    assert season.ledger.rows("commitments") == []


def test_a_clock_set_back_is_refused(season):
    season.commit(season.a, season.days[1])
    with refused("clock_went_backwards"):
        season.commit(season.a, season.days[0])


def test_the_validator_is_pluggable_and_sees_the_opaque_bytes(season):
    day, seen = season.days[0], []
    season.clock.to(day, 13)

    def validator(content: bytes) -> ValidatedForecast:
        seen.append(content)
        return ValidatedForecast(7)

    row = commit_forecast(
        season.ledger, season.a, day, b"\x00\xff", universe=UNIVERSE, validator=validator
    )
    assert seen == [b"\x00\xff"] and row["row_count"] == 7
    assert "covered_count" not in row  # unknown coverage is not reported as covered


def test_a_validator_refusal_records_nothing_so_the_file_can_be_corrected(season):
    day = season.days[0]
    season.clock.to(day, 13)

    def rejects(_content: bytes) -> ValidatedForecast:
        raise ValueError("bad schema")

    for validator in (rejects, lambda _c: ValidatedForecast(0), lambda _c: 5):
        with refused("forecast_invalid"):
            commit_forecast(
                season.ledger, season.a, day, b"x", universe=UNIVERSE, validator=validator
            )
    assert season.commit(season.a, day)["status"] == "committed"


@pytest.mark.parametrize(
    "content",
    [b"", b"not json\n", b'{"name": "N00"}\n', b'{"name":"N00"}', b"[]\n", b"{}\n"],
)
def test_the_default_validator_accepts_only_canonical_rows(season, content):
    season.clock.to(season.days[0], 13)
    with refused("forecast_invalid"):
        commit_forecast(season.ledger, season.a, season.days[0], content, universe=UNIVERSE)


def test_every_contestant_is_measured_on_one_universe_per_day(season):
    day, other = season.days[0], season.contestant("C", {"model": "c"})
    season.commit(season.a, day)
    with refused("universe_mismatch"):
        commit_forecast(
            season.ledger, other, day, forecast_bytes([{"name": "N00"}]), universe=["N00"]
        )


def test_a_short_universe_is_refused_even_when_it_arrives_first(season):
    day, other = season.days[0], season.contestant("C", {"model": "c"})
    content = forecast_bytes([{"name": "N00", "forecast": 1.0}])
    before = season.ledger.head()
    season.clock.to(day, 13)
    for names in (["N00"], UNIVERSE[:19], [*UNIVERSE, "X1"], [*UNIVERSE[:19], "X1"]):
        with refused("universe_mismatch"):
            commit_forecast(season.ledger, other, day, content, universe=names)
    assert season.ledger.head() == before
    assert season.commit(season.a, day)["covered_count"] == 20
    row = commit_forecast(season.ledger, other, day, content, universe=UNIVERSE[::-1])
    assert (row["covered_count"], row["universe_count"]) == (1, 20)  # any order, same names
    season.clock.to(season.days[1], 14)
    with refused("universe_mismatch"):  # a late file too
        commit_forecast(season.ledger, other, season.days[1], content, universe=["N00"])


def test_the_universe_is_pinned_at_registration(season, tmp_path):
    assert season.ledger.universe == tuple(UNIVERSE)
    assert season.ledger.summary()["universe_count"] == 20
    for names in ([], ["N00", "N00"], [1], "N00"):
        with refused("invalid_field"):
            SeasonLedger.create(
                tmp_path,
                "s2",
                gate_card=card(),
                universe=names,
                schedule=schedule(),
                clock=Clock(),
            )
    assert not (tmp_path / "tournament" / "s2").exists()


def test_scores_come_from_the_committed_bytes_and_give_paired_differences(season):
    reverse = season.contestant("C", {"model": "c"})
    for day in season.days[:2]:
        season.commit(season.a, day)
        season.commit(reverse, day, sign=-1)
        season.outcome(day)
        result = score_day(season.ledger, day)
        assert_labelled(result)
        assert all(row["evidence_class"] == EVIDENCE_CLASS for row in result["scores"])
        values = {row["contestant_id"]: row["value"] for row in result["scores"]}
        assert values == pytest.approx({season.a: 1.0, reverse: -1.0})
        with refused("day_already_scored"):
            score_day(season.ledger, day)
    pairs = daily_differences(season.ledger, season.a, reverse)
    assert [day for day, _ in pairs] == season.days[:2]
    assert [value for _, value in pairs] == pytest.approx([2.0, 2.0])


def test_an_undefined_statistic_is_listed_and_never_given_a_number(season):
    day, flat = season.days[0], season.contestant("C", {"model": "c"})
    season.commit(season.a, day)
    rows = [{"name": n, "forecast": 0.0} for n in UNIVERSE]
    commit_forecast(season.ledger, flat, day, forecast_bytes(rows), universe=UNIVERSE)
    season.outcome(day)
    result = score_day(season.ledger, day)
    assert [row["contestant_id"] for row in result["scores"]] == [season.a]
    assert result["unscored"][flat].startswith("score_undefined")


def test_outcomes_wait_for_the_cutoff_and_scores_for_outcomes(season):
    day = season.days[0]
    season.commit(season.a, day)
    with refused("outcome_before_cutoff"):
        season.ledger.add_outcome(day, b"x")
    with refused("outcome_missing"):
        score_day(season.ledger, day)
    assert_labelled(season.outcome(day))
    with refused("outcome_exists"):
        season.outcome(day)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json\n",
        forecast_bytes([{"name": n, "forecast": float(i)} for i, n in enumerate(UNIVERSE)]),
        forecast_bytes([{"name": n, "outcome": "1"} for n in UNIVERSE]),
        forecast_bytes([{"name": n, "outcome": 10**400 + i} for i, n in enumerate(UNIVERSE)]),
        forecast_bytes([{"name": [n], "outcome": float(i)} for i, n in enumerate(UNIVERSE)]),
        forecast_bytes([{"outcome": 1.0}, {"outcome": 2.0}]),
        forecast_bytes([{"name": "N00", "outcome": 1.0}, {"name": "N00", "outcome": 2.0}]),
        forecast_bytes([{"name": n, "outcome": 0.0} for n in UNIVERSE]),
        forecast_bytes([{"name": f"X{i}", "outcome": float(i)} for i in range(20)]),
    ],
    ids=[
        "empty",
        "not-json",
        "no-outcome",
        "text-outcome",
        "huge-outcome",
        "list-name",
        "no-name",
        "repeated-name",
        "all-equal",
        "other-universe",
    ],
)
def test_an_unscoreable_outcome_file_records_nothing_and_can_be_corrected(season, content):
    day = season.days[0]
    season.commit(season.a, day)
    season.clock.to(day, 21)
    before = season.ledger.head()
    with refused("outcome_invalid"):
        season.ledger.add_outcome(day, content)
    assert season.ledger.head() == before
    season.outcome(day)
    assert score_day(season.ledger, day)["scores"][0]["value"] == pytest.approx(1.0)


def test_a_name_that_is_not_text_is_a_coded_refusal_in_the_scorer():
    good = forecast_bytes([{"name": n, "outcome": float(i)} for i, n in enumerate(UNIVERSE)])
    for name in (["N00"], {"a": 1}, 1, None, " "):
        with refused("score_undefined"):
            rank_ic(forecast_bytes([{"name": name, "forecast": 1.0}]), good)


def test_an_outcome_check_can_be_supplied_for_another_format(season):
    day, seen = season.days[0], []
    season.clock.to(day, 21)
    season.ledger.add_outcome(day, b"\x00", check=lambda *found: seen.append(found))
    assert seen == [(b"\x00", tuple(UNIVERSE))]


# -- the forecast package's file format ----------------------------------------------------------

TARGET = "residual_return"
FILE_SEASON = ForecastFormat(FORECAST_FILE_FORMAT, TARGET, 1)
AS_OF = "2030-01-01T12:00:00Z"
LEVELS = ["0.010", "0.025", *(f"{5 * i / 100:.3f}" for i in range(1, 20)), "0.975", "0.990"]


def forecast_row(name: str, value: float, **changes) -> dict:
    row = {
        "as_of": AS_OF,
        "horizon": 1,
        "instrument": name,
        "output_id": "score",
        "output_type": "rank_score",
        "target": TARGET,
        "value": value,
    }
    return {**row, **changes}


def forecast_scores(names=UNIVERSE, *, sign=1, **changes) -> list[dict]:
    return [forecast_row(n, sign * float(i + 1), **changes) for i, n in enumerate(names)]


def forecast_quantiles(name: str, **changes) -> list[dict]:
    return [
        forecast_row(name, float(i), output_type="quantile", output_id=level, **changes)
        for i, level in enumerate(LEVELS)
    ]


def forecast_file(rows: list[dict], **header) -> bytes:
    return forecast_bytes(
        [{"as_of": AS_OF, "format": FORECAST_FILE_FORMAT, "producer": "ridge", **header}, *rows]
    )


def forecast_outcomes(names=UNIVERSE, **changes) -> bytes:
    """Outcome rows as the forecast package reads them, which need not be canonical JSON."""
    rows = [
        {
            "as_of": AS_OF,
            "instrument": name,
            "target": TARGET,
            "horizon": 1,
            "value": float(i),
            "known_at": "2030-01-01T20:00:00Z",
            **changes,
        }
        for i, name in enumerate(names)
    ]
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


@pytest.fixture
def file_season(tmp_path):
    found = Season(tmp_path, forecast_format=FILE_SEASON)
    found.clock.to(found.days[0], 13)
    yield found
    found.ledger.close()


def commit_file(season: Season, content: bytes, ident: str | None = None) -> dict:
    return commit_forecast(
        season.ledger, ident or season.a, season.days[0], content, universe=UNIVERSE
    )


def test_the_format_line_and_rows_are_the_forecast_packages_own_bytes():
    assert forecast_file([forecast_row("sm_a", 0.25)]) == (
        b'{"as_of":"2030-01-01T12:00:00Z","format":"tessera-trading-forecast-v1",'
        b'"producer":"ridge"}\n'
        b'{"as_of":"2030-01-01T12:00:00Z","horizon":1,"instrument":"sm_a","output_id":"score",'
        b'"output_type":"rank_score","target":"residual_return","value":0.25}\n'
    )


def test_a_season_pins_its_forecast_format_and_rows_stay_the_default(season, tmp_path):
    assert season.ledger.forecast_format == ForecastFormat()
    assert season.ledger.summary()["forecast_format"] == {"format": "rows"}
    assert "forecast_format" not in season.ledger.rows("seasons", event="registered")[0]
    with SeasonLedger.create(
        tmp_path,
        "s2",
        gate_card=card(),
        universe=UNIVERSE,
        schedule=schedule(),
        forecast_format=FILE_SEASON,
        clock=Clock(),
    ):
        pass
    with SeasonLedger.open(tmp_path, "s2") as again:
        assert again.forecast_format == FILE_SEASON
        assert again.summary()["forecast_format"] == {
            "format": FORECAST_FILE_FORMAT,
            "target": TARGET,
            "horizon": 1,
        }
        assert again.verify_chain()["verified"] is True


@pytest.mark.parametrize(
    "fields",
    [
        ("csv",),
        (None,),
        ("rows", TARGET),
        ("rows", None, 1),
        (FORECAST_FILE_FORMAT,),
        (FORECAST_FILE_FORMAT, TARGET),
        (FORECAST_FILE_FORMAT, None, 1),
        (FORECAST_FILE_FORMAT, "Return", 1),
        (FORECAST_FILE_FORMAT, TARGET, 0),
        (FORECAST_FILE_FORMAT, TARGET, True),
        (FORECAST_FILE_FORMAT, TARGET, 1.0),
    ],
)
def test_a_malformed_forecast_format_is_refused(fields):
    with refused("forecast_format_invalid"):
        ForecastFormat(*fields)


def test_forecast_files_are_covered_and_scored_against_their_outcomes(file_season):
    reverse = file_season.contestant("C", {"model": "c"})
    row = commit_file(file_season, forecast_file(forecast_scores(UNIVERSE[:19])))
    assert (row["row_count"], row["covered_count"], row["universe_count"]) == (19, 19, 20)
    assert row["as_of"] == AS_OF
    commit_file(file_season, forecast_file(forecast_scores(sign=-1), producer="other"), reverse)
    file_season.clock.to(file_season.days[0], 21)
    assert_labelled(file_season.ledger.add_outcome(file_season.days[0], forecast_outcomes()))
    result = score_day(file_season.ledger, file_season.days[0])
    assert result["unscored"] == {}
    assert {r["contestant_id"]: r["value"] for r in result["scores"]} == pytest.approx(
        {file_season.a: 1.0, reverse: -1.0}
    )
    assert {r["scorer"] for r in result["scores"]} == {"forecast_rank_ic"}


def test_only_the_seasons_target_and_horizon_are_covered_and_scored(file_season):
    rows = [
        *forecast_scores(UNIVERSE[:10]),
        *forecast_scores(sign=-1, horizon=5),
        *forecast_scores(sign=-1, target="other_return"),
        *(row for name in UNIVERSE for row in forecast_quantiles(name)),
        *(forecast_row("N00", 0.0, output_type="sample", output_id=str(i)) for i in range(12)),
    ]
    rows.sort(key=lambda r: (r["instrument"], r["target"], r["horizon"], r["output_type"]))
    row = commit_file(file_season, forecast_file(rows))
    assert (row["row_count"], row["covered_count"]) == (len(rows), 10)
    file_season.clock.to(file_season.days[0], 21)
    file_season.ledger.add_outcome(
        file_season.days[0], forecast_outcomes(UNIVERSE[::-1], horizon=5) + forecast_outcomes()
    )
    [score] = score_day(file_season.ledger, file_season.days[0])["scores"]
    assert score["value"] == pytest.approx(1.0)


GOOD = [forecast_row("N00", 1.0), forecast_row("N01", 2.0)]
NO_DAY = "2030-13-01T00:00:00Z"
CROSSING = {**forecast_quantiles("N00")[-1], "value": 0.0}
SAMPLE_FROM_ONE = forecast_row("N00", 1.0, output_type="sample", output_id="1")


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (forecast_bytes([{"name": "N00", "forecast": 1.0}]), "forecast_format_mismatch"),
        (forecast_bytes(GOOD), "forecast_format_mismatch"),
        (forecast_file(GOOD, format="tessera-trading-forecast-v2"), "forecast_format_mismatch"),
        (b"[]\n", "forecast_format_mismatch"),
        (b"\n", "forecast_invalid"),
        (b"\xff\n", "forecast_invalid"),
        (forecast_file([]), "forecast_invalid"),
        (forecast_file(GOOD, note="x"), "forecast_invalid"),
        (forecast_file(GOOD, producer="Ridge"), "forecast_invalid"),
        (forecast_file(GOOD, synthetic=False), "forecast_invalid"),
        (forecast_file(GOOD, as_of="2030-01-01T11:00:00Z"), "forecast_invalid"),
        (forecast_file([forecast_row("N00", 1.0, as_of=NO_DAY)], as_of=NO_DAY), "forecast_invalid"),
        (forecast_file(GOOD)[:-1], "forecast_invalid"),
        (forecast_file(GOOD) + b"\n", "forecast_invalid"),
        (forecast_file(GOOD).replace(b":", b": "), "forecast_invalid"),
        (forecast_file(GOOD[::-1]), "forecast_invalid"),
        (forecast_file([GOOD[0], GOOD[0]]), "forecast_invalid"),
        (forecast_file([forecast_row("N00", 1.0, weight=0.1)]), "forecast_invalid"),
        (forecast_file([{k: v for k, v in GOOD[0].items() if k != "target"}]), "forecast_invalid"),
        (forecast_file([forecast_row("", 1.0)]), "forecast_invalid"),
        (forecast_file([forecast_row(["N00"], 1.0)]), "forecast_invalid"),
        (forecast_file([forecast_row("N00", 1.0, horizon=True)]), "forecast_invalid"),
        (forecast_file([forecast_row("N00", 1)]), "forecast_invalid"),
        (forecast_file([forecast_row("N00", -0.0)]), "forecast_invalid"),
        (forecast_file([forecast_row("N00", "1.0")]), "forecast_invalid"),
        (forecast_file(GOOD).replace(b":2.0", b":NaN"), "forecast_invalid"),
        (forecast_file(GOOD).replace(b":2.0", b":1e999"), "forecast_invalid"),
        (forecast_file([forecast_row("N00", 1.0, output_type="point")]), "forecast_invalid"),
        (forecast_file([forecast_row("N00", 1.0, output_id="0")]), "forecast_invalid"),
        (forecast_file(forecast_quantiles("N00")[:-1]), "forecast_invalid"),
        (forecast_file([*forecast_quantiles("N00")[:-1], CROSSING]), "forecast_invalid"),
        (forecast_file([SAMPLE_FROM_ONE]), "forecast_invalid"),
        (forecast_file(forecast_scores(horizon=5)), "forecast_head_missing"),
        (forecast_file(forecast_scores(target="other_return")), "forecast_head_missing"),
        (forecast_file(forecast_quantiles("N00")), "forecast_output_unsupported"),
        (forecast_file(GOOD, synthetic=True), "synthetic_forecast_refused"),
    ],
    ids=[
        "rows-format", "no-header", "other-version", "not-an-object",
        "blank", "not-ascii", "no-rows", "header-field", "producer", "synthetic-false",
        "as-of-differs", "impossible-as-of", "no-last-newline", "blank-last-line", "spaces",
        "unsorted", "repeated", "extra-column", "missing-column", "empty-instrument",
        "list-instrument", "bool-horizon", "whole-number", "negative-zero", "text-value",
        "nan", "infinite", "point", "wrong-output-id", "short-grid", "crossing", "sample-gap",
        "other-horizon", "other-target", "quantiles-only", "synthetic",
    ],
)  # fmt: skip
def test_an_unusable_forecast_file_is_refused_without_a_record(file_season, content, code):
    before = file_season.ledger.head()
    with refused(code):
        commit_file(file_season, content)
    assert file_season.ledger.head() == before


def test_a_rows_season_does_not_read_forecast_file_coverage_or_scores(season):
    season.clock.to(season.days[0], 13)
    assert "covered_count" not in commit_file(season, forecast_file(GOOD))


def test_a_forecast_file_cannot_use_data_from_after_its_commit(file_season):
    later = "2030-01-01T13:00:01Z"
    with refused("forecast_as_of_in_future"):
        commit_file(file_season, forecast_file(forecast_scores(as_of=later), as_of=later))
    now = "2030-01-01T13:00:00Z"
    row = commit_file(file_season, forecast_file(forecast_scores(as_of=now), as_of=now))
    assert row["as_of"] == now


@pytest.mark.parametrize(
    "content",
    [
        b"not json\n",
        b"\n",
        forecast_bytes([{"name": n, "outcome": float(i)} for i, n in enumerate(UNIVERSE)]),
        forecast_outcomes(note="x"),
        forecast_outcomes(value="1"),
        forecast_outcomes(value=float("nan")),
        forecast_outcomes(value=0.0),
        forecast_outcomes(horizon=5),
        forecast_outcomes(target="other_return"),
        forecast_outcomes(["X1", "X2"]),
        forecast_outcomes(["N00", "N00"]),
        forecast_outcomes(as_of="2029-12-31T12:00:00Z"),
        forecast_outcomes(known_at="2030-01-01"),
        forecast_outcomes(known_at="2030-01-01T13:59:59Z"),
        forecast_outcomes(known_at="2030-01-01T21:00:01Z"),
        forecast_outcomes(window_opens_at="2030-01-01T13:59:59Z"),
        forecast_outcomes(window_opens_at="2030-01-01T20:00:00Z"),
        forecast_outcomes(window_opens_at=None),
    ],
    ids=[
        "not-json", "blank", "rows-format", "extra-field", "text-value", "nan", "all-equal",
        "other-horizon", "other-target", "other-universe", "repeated", "other-as-of", "bad-time",
        "known-before-cutoff", "known-in-future", "window-before-cutoff", "window-not-before-known",
        "null-window",
    ],
)  # fmt: skip
def test_an_unusable_forecast_outcome_file_records_nothing_and_can_be_corrected(
    file_season, content
):
    day = file_season.days[0]
    commit_file(file_season, forecast_file(forecast_scores()))
    file_season.clock.to(day, 21)
    before = file_season.ledger.head()
    with refused("outcome_invalid"):
        file_season.ledger.add_outcome(day, content)
    assert file_season.ledger.head() == before
    file_season.ledger.add_outcome(day, forecast_outcomes(window_opens_at="2030-01-01T14:00:00Z"))
    assert score_day(file_season.ledger, day)["scores"][0]["value"] == pytest.approx(1.0)


def test_an_entry_is_scored_only_on_outcomes_of_its_own_as_of(file_season):
    other, earlier = file_season.contestant("C", {"model": "c"}), "2030-01-01T11:00:00Z"
    commit_file(file_season, forecast_file(forecast_scores()))
    commit_file(file_season, forecast_file(forecast_scores(as_of=earlier), as_of=earlier), other)
    file_season.clock.to(file_season.days[0], 21)
    file_season.ledger.add_outcome(file_season.days[0], forecast_outcomes())
    result = score_day(file_season.ledger, file_season.days[0])
    assert [row["contestant_id"] for row in result["scores"]] == [file_season.a]
    assert result["unscored"][other].startswith("score_undefined: there are no outcomes as of")


# -- freeze --------------------------------------------------------------------------------------


def test_a_contestant_is_its_settings_whatever_their_key_order():
    assert settings_digest({"a": 1, "b": 2}) == settings_digest({"b": 2, "a": 1})
    assert settings_digest({"a": 1}) != settings_digest({"a": 2})
    for bad in ({}, None, [1]):
        with refused("settings_invalid"):
            settings_digest(bad)
    with refused("not_canonical_json"):
        settings_digest({"a": float("nan")})


def test_changed_settings_are_a_new_contestant_at_day_zero(season):
    season.commit(season.a, season.days[0])
    changed = {**SETTINGS, "seed": 2}
    with refused("settings_changed"):
        check_settings(season.ledger, season.a, changed)
    row = register_contestant(season.ledger, "A", changed)
    assert_labelled(row)
    assert row["contestant_id"] == settings_digest(changed) != season.a
    assert row["days_at_registration"] == 0
    assert season.ledger.rows("commitments", contestant_id=row["contestant_id"]) == []
    check_settings(season.ledger, row["contestant_id"], changed)


def test_there_is_no_mid_season_retrain(season):
    with refused("mid_season_retrain_refused"):
        refuse_retrain(season.ledger, season.a)
    with refused("mid_season_retrain_refused"):
        record_daily_update(
            season.ledger,
            season.a,
            season.days[0],
            state_before="0" * 64,
            state_after="1" * 64,
            update_input_digest="2" * 64,
        )
    assert season.ledger.rows("interventions") == []


def test_adaptive_updates_form_one_fingerprinted_chain(season):
    first, second, third = season.days
    b = season.contestant("B", {"model": "b"}, kind="adaptive", initial_state_digest="0" * 64)

    def update(day, before, after):
        return record_daily_update(
            season.ledger,
            b,
            day,
            state_before=before * 64,
            state_after=after * 64,
            update_input_digest="e" * 64,
        )

    with refused("update_chain_broken"):
        update(first, "9", "1")
    row = update(first, "0", "1")
    assert_labelled(row)
    assert (row["state_before"], row["state_after"]) == ("0" * 64, "1" * 64)
    assert row["update_input_digest"] == "e" * 64
    with refused("update_out_of_order"):
        update(first, "1", "2")
    with refused("update_chain_broken"):  # a model swapped between updates
        update(second, "5", "2")
    update(second, "1", "2")
    with refused("invalid_digest"):
        update(third, "2", "Z")
    with refused("not_a_season_day"):
        update("2031-01-01", "2", "3")
    assert len(season.ledger.rows("interventions", contestant_id=b, kind="daily_update")) == 2


def test_only_an_adaptive_contestant_has_an_initial_state(season):
    with refused("initial_state_invalid"):
        season.contestant("B", {"model": "b"}, kind="adaptive")
    with refused("initial_state_invalid"):
        season.contestant("C", {"model": "c"}, initial_state_digest="0" * 64)
    with refused("invalid_field"):
        season.contestant("D", {"model": "d"}, kind="retrained")
