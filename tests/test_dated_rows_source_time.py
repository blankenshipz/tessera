"""P1-05: for a source-time connector, arrival order never decides which value is current."""

from __future__ import annotations

import itertools

import pytest

from tessera_control.connector_kit import Connector, Observation, RawCustody, RawPayload, ingest
from tessera_control.dated_rows import SOURCE_TIME_ATTRIBUTE, DatedRowLog

EVENT = "2022-12-31T00:00:00Z"
KEY = ("e1", "revenue", EVENT, "")
FEB, JUN, SEP = "2023-02-01T00:00:00Z", "2024-06-01T00:00:00Z", "2024-09-01T00:00:00Z"
RUNS = [f"2026-01-0{day}T12:00:00Z" for day in range(1, 9)]


class Filed(Connector):
    """Yields one payload per list of (value, source time, accession) it is given."""

    connector_id = "tests.filed"
    known_at_basis = "source"

    def __init__(self, *payloads):
        self.payloads = payloads

    def fetch(self, request, context):
        for index in range(len(self.payloads)):
            yield RawPayload(f"mem:{index}", str(self.payloads[index]).encode(), context.now())

    def normalize(self, payload):
        for value, known_at, accession in self.payloads[int(payload.reference[4:])]:
            yield Observation(
                *KEY[:3],
                value,
                source_known_at=None if self.known_at_basis == "retrieved" else known_at,
                attributes=(("accn", accession),),
            )


class Store:
    def __init__(self, root):
        self.log, self.custody, self.runs = DatedRowLog(root / "l"), RawCustody(root / "c"), 0

    def run(self, *facts, cls=Filed, payloads=None, **options):
        now = RUNS[self.runs]
        self.runs += 1
        connector = cls(*(payloads or [list(facts)]))
        return ingest(
            connector, {}, log=self.log, custody=self.custody, clock=lambda: now, **options
        )

    def at(self, when):
        return [view.row.value for view in self.log.as_of(when)]

    @property
    def current(self):
        return self.log.visible(KEY).value


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_history_is_the_same_whichever_release_arrives_first(store, order):
    facts = [(100, FEB, "a1"), (200, JUN, "a2")]
    reports = [store.run(facts[i]) for i in order]
    assert store.current == 200
    assert store.at("2023-01-31T00:00:00Z") == []
    assert store.at(FEB) == store.at("2024-05-31T00:00:00Z") == [100]
    assert store.at(JUN) == store.at("2026-02-01T00:00:00Z") == [200]
    views = store.log.vintages()
    assert [(v.row.value, v.superseded_at) for v in views] == [(100, JUN), (200, None)]
    assert reports[1].late_arrivals == (1 if order == (1, 0) else 0)
    assert store.run(*facts).status == "unchanged"


def test_an_explicit_choice_still_wins(store):
    store.run((200, JUN, "a2"))
    assert store.run((100, FEB, "a1"), late_arrival="restamp").late_arrivals == 1
    assert store.current == 100 and store.at(FEB) == []


def test_a_retrieved_connector_keeps_the_latest_download(store):
    class Downloaded(Filed):
        known_at_basis = "retrieved"

    store.run((200, None, "a2"), cls=Downloaded)
    store.run((100, None, "a1"), cls=Downloaded)
    assert store.current == 100 and store.at(RUNS[0]) == [200]


def test_a_strict_replay_does_not_see_a_late_arrival_before_it_was_recorded(store):
    store.run((200, JUN, "a2"))
    store.run((100, FEB, "a1"))
    assert store.log.as_of(FEB, recorded_by=RUNS[0]) == []


# -- several values at one source time -------------------------------------------------------


def test_two_filings_of_one_day_resolve_by_accession_not_payload_order(tmp_path):
    first, second = (100, JUN, "a1"), (101, JUN, "a2")
    for index, payloads in enumerate(
        ([[first, second]], [[second, first]], [[first], [second]], [[second], [first]])
    ):
        store = Store(tmp_path / str(index))
        report = store.run(payloads=payloads)
        assert store.at(JUN) == [101] and store.current == 101
        assert report.same_time_conflicts == 1 and report.revised_in_place == 0
        assert "source_values_conflict_at_one_time" in report.incidents
        assert store.run(payloads=payloads).status == "unchanged"


def test_equal_attributes_fall_back_to_the_payload_digest(tmp_path):
    seen = set()
    for index, payloads in enumerate(
        itertools.permutations([[(100, JUN, "a1")], [(101, JUN, "a1")]])
    ):
        store = Store(tmp_path / str(index))
        store.run(payloads=payloads)
        seen.add(store.current)
    assert len(seen) == 1


def test_a_conflict_does_not_hide_a_later_release_in_the_same_batch(store):
    # Re-stamping one of the two June values to now would have put it after September.
    store.run((100, JUN, "a1"), (101, JUN, "a2"), (95, SEP, "a3"))
    assert store.at(JUN) == [101] and store.at(SEP) == [95] and store.current == 95


def test_a_second_filing_of_a_day_already_ingested_resolves_by_accession(store):
    store.run((101, JUN, "a2"))
    report = store.run((101, JUN, "a2"), (100, JUN, "a1"))
    # The source still claims 101, and a2 sorts last, so 101 stays current.
    assert store.current == 101 and report.revised_in_place == 0
    assert store.at("2024-12-31T00:00:00Z") == [101]
    assert store.run((101, JUN, "a2"), (100, JUN, "a1")).status == "unchanged"


# -- genuine revisions in place --------------------------------------------------------------


def test_a_revision_in_place_is_known_from_when_it_was_seen(store):
    store.run((100, JUN, "a1"))
    report = store.run((105, JUN, "a1"))
    assert report.revised_in_place == 1 and "source_revised_history_in_place" in report.incidents
    assert store.at("2025-12-31T00:00:00Z") == [100] and store.current == 105
    revised = store.log.visible(KEY)
    assert revised.known_at == RUNS[1]
    assert dict(revised.attributes)[SOURCE_TIME_ATTRIBUTE] == JUN
    assert store.run((105, JUN, "a1")).status == "unchanged"


def test_a_revision_of_an_older_release_does_not_replace_the_newer_one(store):
    store.run((100, FEB, "a1"), (200, JUN, "a2"))
    report = store.run((105, FEB, "a1"), (200, JUN, "a2"))
    assert report.revised_in_place == 1 and report.reasserted == 1
    assert store.current == 200
    assert store.at(FEB) == [100] and store.at(JUN) == [200]
    assert 105 in [row.value for row in store.log.rows()]  # recorded, closed at once
    assert store.run((105, FEB, "a1"), (200, JUN, "a2")).status == "unchanged"


def test_a_release_seen_after_a_restamped_revision_of_an_older_one_is_current(store):
    store.run((100, FEB, "a1"))
    store.run((105, FEB, "a1"))
    store.run((200, JUN, "a2"))  # published before that revision was seen, but newer
    assert store.current == 200 and store.at(JUN) == [200] and store.at(FEB) == [100]
    assert store.run((105, FEB, "a1"), (200, JUN, "a2")).status == "unchanged"


def test_a_source_that_takes_a_revision_back_is_followed(store):
    store.run((100, JUN, "a1"))
    store.run((105, JUN, "a1"))
    store.run((100, JUN, "a1"))
    assert store.current == 100 and store.at(RUNS[1]) == [105]


def test_a_log_with_restamped_rows_from_before_settles(store):
    facts = [(100, FEB, "a1"), (101, FEB, "a2"), (200, JUN, "a3")]
    store.run(*facts, late_arrival="restamp")
    before = store.log.path.read_bytes()
    store.run(*facts)
    assert store.log.path.read_bytes().startswith(before)
    assert store.current == 200 and store.at(JUN) == [200]
    assert store.run(*facts).status == "unchanged"
