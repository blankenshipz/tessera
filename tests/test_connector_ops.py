"""Owner operations on connectors: validate, replay, run quota, stale runs, next window,
secret-file checks and the kit functions behind them (ADR 0199)."""

from __future__ import annotations

import json
import os
import sqlite3

import pytest
from test_research_data_api import (
    SECRET,
    KeyedConnector,
    _agent,
    _cli,
    _connectors,  # noqa: F401 - the autouse fixture that registers test.keyed
    _decide,
    _ingest,
    _post,
    _world,
)

from tessera_control import research_data_commands
from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    Observation,
    RawCustody,
    RawPayload,
    find_download,
    ingest,
    replay_ingest,
    validate_ingest,
)
from tessera_control.dated_rows import DatedRowLog, InvalidRow
from tessera_control.research_data_commands import _active, next_window
from tessera_control.research_data_config import (
    DataConfigError,
    connector_secrets_finding,
    resolve_secrets,
    write_private,
)

KEYED = "/data/connectors/test.keyed"
DAY = {"start": "2026-01-02", "end": "2026-01-02"}
BODY = {"request": {"series": "a"}, "window": DAY}


def _keyed(client, owner, key, series="a", window=None):
    return _ingest(
        client,
        owner,
        key,
        connector_id="test.keyed",
        request={"series": series},
        window=window or DAY,
    ).json()


def _run(client, owner, row, key):
    return _decide(client, f"/data/ingests/{row['id']}/run", row, owner, key)


def _configure(env, **changes):
    path = env.state / "research-data.json"
    config = json.loads(path.read_text())
    config["connectors"]["test.keyed"].update(changes.pop("keyed", {}))
    config.update(changes)
    write_private(path, json.dumps(config))


def _count_fetches(monkeypatch):
    calls: list[str] = []
    real = KeyedConnector.fetch

    def fetch(self, request, context):
        calls.append(request["series"])
        yield from real(self, request, context)

    monkeypatch.setattr(KeyedConnector, "fetch", fetch)
    return calls


def _break(monkeypatch):
    def normalize(self, payload):
        yield Observation(entity="e1", field="f" * 257, event_time="2026-01-02T00:00:00Z", value=7)

    monkeypatch.setattr(KeyedConnector, "normalize", normalize)


# -- the kit -------------------------------------------------------------------------------


class Feed(Connector):
    """A synthetic vendor whose value for one key can be changed between downloads."""

    connector_id = "test.feed"
    connector_version = "1"
    licence_label = "synthetic"

    def __init__(self, value=1):
        self.value = value
        self.fetches = 0

    def fetch(self, request, context):
        self.fetches += 1
        yield RawPayload("feed:1", str(self.value).encode(), context.now())

    def normalize(self, payload):
        yield Observation(
            entity="e", field="x", event_time="2026-01-01T00:00:00Z", value=int(payload.content)
        )


def _clock(*instants):
    """Each instant for one ingest; the clock then stays on the last one."""
    state = {"now": instants[0]}
    return state, lambda: state["now"]


def _stores(tmp_path):
    return DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")


def test_validate_plans_the_append_and_leaves_the_log_untouched(tmp_path):
    log, custody = _stores(tmp_path)
    report = validate_ingest(Feed(), {}, log=log, custody=custody)
    assert report.status == "validated" and report.appended == 0
    assert report.plan["would_append"] == 1
    assert not (tmp_path / "l.jsonl").exists() and not list(tmp_path.glob("*.lock"))
    assert custody.ingests() == []
    assert [entry["ingest_id"] for entry in custody.validations()] == [report.ingest_id]
    assert len(custody.index()) == 1


def test_validate_without_custody_keeps_nothing(tmp_path):
    assert validate_ingest(Feed(), {}).status == "validated"
    assert list(tmp_path.iterdir()) == []


def test_replay_writes_a_validated_download_with_its_own_known_at(tmp_path):
    log, custody = _stores(tmp_path)
    feed = Feed()
    state, clock = _clock("2026-11-01T00:00:00Z")
    checked = validate_ingest(feed, {}, log=log, custody=custody, clock=clock)
    state["now"] = "2026-11-05T00:00:00Z"
    done = replay_ingest(feed, log=log, custody=custody, clock=clock)
    assert done.status == "appended" and done.replayed_from == checked.ingest_id
    assert feed.fetches == 1
    (row,) = log.rows()
    assert (row.known_at, row.recorded_at) == ("2026-11-01T00:00:00Z", "2026-11-05T00:00:00Z")


def test_replay_never_puts_an_old_value_over_a_later_download(tmp_path):
    log, custody = _stores(tmp_path)
    state, clock = _clock("2026-11-01T00:00:00Z")
    old = validate_ingest(Feed(1), {}, log=log, custody=custody, clock=clock)
    state["now"] = "2026-11-02T00:00:00Z"
    ingest(Feed(2), {}, log=log, custody=custody, clock=clock)
    state["now"] = "2026-11-03T00:00:00Z"
    done = replay_ingest(Feed(), log=log, custody=custody, ingest_id=old.ingest_id, clock=clock)
    assert done.status in ("appended", "halted")
    visible = log.visible(("e", "x", "2026-01-01T00:00:00Z", ""))
    assert visible.value == 2


class SourceFeed(Feed):
    """A source-basis vendor: each download is one value and its own publication time."""

    known_at_basis = "source"

    def __init__(self, value=1, known="2026-01-05T00:00:00Z", factor=1):
        super().__init__(value)
        self.known, self.factor = known, factor

    def fetch(self, request, context):
        self.fetches += 1
        yield RawPayload("feed:1", f"{self.value} {self.known}".encode(), context.now())

    def normalize(self, payload):
        value, known = payload.content.decode().split()
        yield Observation(
            entity="e",
            field="x",
            event_time="2026-01-01T00:00:00Z",
            value=int(value) * self.factor,
            source_known_at=known,
        )


KEY = ("e", "x", "2026-01-01T00:00:00Z", "")


def test_a_replay_that_would_hide_a_later_revision_is_halted(tmp_path):
    log, custody = _stores(tmp_path)
    state, clock = _clock("2026-11-01T00:00:00Z")
    files = {"log": log, "custody": custody, "clock": clock}
    first = ingest(SourceFeed(1), {}, **files)
    state["now"] = "2026-11-02T00:00:00Z"
    second = ingest(SourceFeed(2), {}, **files)
    assert first.status == second.status == "appended" and second.revised_in_place == 1
    head, state["now"] = log.head_digest, "2026-11-03T00:00:00Z"
    fixed = SourceFeed(factor=10)
    done = replay_ingest(fixed, ingest_id=first.ingest_id, **files)
    assert done.status == "halted" and done.appended == 0 and fixed.fetches == 0
    assert "a later download already recorded entity='e', field='x'" in done.error
    assert first.ingest_id in done.error
    assert log.head_digest == head == DatedRowLog(tmp_path / "l.jsonl").head_digest
    assert log.visible(KEY).value == 2


def test_a_source_basis_replay_restamps_a_late_arrival_to_its_download(tmp_path):
    late = SourceFeed(5, "2026-01-05T00:00:00Z")
    rows = {}
    for name in ("ingested", "replayed"):
        (tmp_path / name).mkdir()
        log, custody = _stores(tmp_path / name)
        state, clock = _clock("2026-11-01T00:00:00Z")
        files = {"log": log, "custody": custody, "clock": clock, "late_arrival": "restamp"}
        ingest(SourceFeed(9, "2026-01-10T00:00:00Z"), {}, **files)
        state["now"] = "2026-11-02T00:00:00Z"
        if name == "ingested":
            done = ingest(late, {}, **files)
        else:
            validate_ingest(late, {}, **files)
            state["now"] = "2026-11-05T00:00:00Z"
            done = replay_ingest(late, **files)
            assert replay_ingest(late, **files).status == "unchanged"
        assert done.status == "appended" and done.late_arrivals == 1, done.error
        # Nothing between the source time and the download changes.
        assert log.visible(KEY, "2026-01-07T00:00:00Z") is None
        assert log.visible(KEY, "2026-11-01T12:00:00Z").value == 9
        rows[name] = log.releases(KEY)[-1]
    assert rows["ingested"].known_at == rows["replayed"].known_at == "2026-11-02T00:00:00Z"
    assert rows["replayed"].recorded_at == "2026-11-05T00:00:00Z"


def test_a_release_recorded_after_the_download_does_not_restamp_its_replay(tmp_path):
    log, custody = _stores(tmp_path)
    state, clock = _clock("2026-11-01T00:00:00Z")
    files = {"log": log, "custody": custody, "clock": clock}
    old = validate_ingest(SourceFeed(5, "2026-01-05T00:00:00Z"), {}, **files)
    state["now"] = "2026-11-02T00:00:00Z"
    ingest(SourceFeed(9, "2026-01-10T00:00:00Z"), {}, **files)
    state["now"] = "2026-11-03T00:00:00Z"
    done = replay_ingest(SourceFeed(), ingest_id=old.ingest_id, **files)
    assert done.status == "appended" and done.late_arrivals == 1, done.error
    assert log.visible(KEY, "2026-01-07T00:00:00Z").value == 5
    assert log.visible(KEY).value == 9


def test_a_restamped_replay_never_hides_what_a_later_download_recorded(tmp_path):
    log, custody = _stores(tmp_path)
    state, clock = _clock("2026-11-01T00:00:00Z")
    files = {"log": log, "custody": custody, "clock": clock, "late_arrival": "restamp"}
    ingest(SourceFeed(9, "2026-01-10T00:00:00Z"), {}, **files)
    state["now"] = "2026-11-02T00:00:00Z"
    old = validate_ingest(SourceFeed(5, "2026-01-05T00:00:00Z"), {}, **files)
    state["now"] = "2026-11-03T00:00:00Z"
    ingest(SourceFeed(7, "2026-01-20T00:00:00Z"), {}, **files)
    head = log.head_digest
    done = replay_ingest(SourceFeed(), ingest_id=old.ingest_id, **files)
    assert done.status == "halted" and "a later download already recorded" in done.error
    assert log.head_digest == head and log.visible(KEY).value == 7


def test_replaying_a_recorded_late_arrival_writes_only_what_a_fix_changes(tmp_path):
    log, custody = _stores(tmp_path)
    state, clock = _clock("2026-11-01T00:00:00Z")
    files = {"log": log, "custody": custody, "clock": clock, "late_arrival": "restamp"}
    ingest(SourceFeed(9, "2026-01-10T00:00:00Z"), {}, **files)
    state["now"] = "2026-11-02T00:00:00Z"
    late = ingest(SourceFeed(5, "2026-01-05T00:00:00Z"), {}, **files)
    state["now"] = "2026-11-05T00:00:00Z"
    by_id = {"ingest_id": late.ingest_id, **files}
    assert replay_ingest(SourceFeed(), **by_id).status == "unchanged"
    fixed = replay_ingest(SourceFeed(factor=10), **by_id)
    assert fixed.status == "appended" and fixed.revised_in_place == 1, fixed.error
    # The fix is known from the replay on; what was answered before it stays.
    assert log.visible(KEY, "2026-11-04T00:00:00Z").value == 5
    assert log.visible(KEY).value == 50
    assert replay_ingest(SourceFeed(factor=10), **by_id).status == "unchanged"


def test_only_a_complete_download_can_be_replayed(tmp_path):
    class Cut(Feed):
        def fetch(self, request, context):
            yield from super().fetch(request, context)
            raise ConnectorError("the vendor stopped")

    log, custody = _stores(tmp_path)
    halted = ingest(Cut(), {}, log=log, custody=custody)
    assert halted.status == "halted" and halted.download_complete is False
    with pytest.raises(ConnectorError, match="no complete download"):
        replay_ingest(Feed(), log=log, custody=custody)


def test_a_download_is_found_by_id_or_exact_request(tmp_path):
    log, custody = _stores(tmp_path)
    first = validate_ingest(Feed(), {"a": 1}, log=log, custody=custody)
    second = validate_ingest(Feed(), {"a": 2}, log=log, custody=custody)

    def found(**by):
        return find_download(custody, "test.feed", **by)["ingest_id"]

    assert found() == second.ingest_id
    assert found(request={"a": 1}) == first.ingest_id == found(ingest_id=first.ingest_id)
    with pytest.raises(ConnectorError):
        found(request={"a": 3})
    with pytest.raises(ConnectorError):
        find_download(custody, "test.other")


def test_a_halt_names_the_row_and_lengths_and_redacts_before_shortening(tmp_path):
    class Leaky(Feed):
        def normalize(self, payload):
            yield from super().normalize(payload)
            # The key straddles the 80th character, where long texts are shortened.
            name = "x" * 70 + SECRET + "y" * 300
            yield Observation(entity="e2", field=name, event_time="2026-01-01T00:00:00Z", value=1)

    report = validate_ingest(Leaky(), {}, redact=(SECRET,))
    assert report.status == "halted"
    assert report.error.startswith("InvalidRow: row 2 of 2 (1-based; entity='e2', field=")
    assert f"it has {370 + len(SECRET)} characters, at most 256 allowed" in report.error
    assert SECRET[:8] not in report.error
    assert issubclass(InvalidRow, ValueError)


# -- validate ------------------------------------------------------------------------------


def test_validate_catches_a_bad_row_without_a_row_request_or_slot(tmp_path, monkeypatch):
    env, client, owner = _world(tmp_path)
    _configure(env, keyed={"max_runs_per_day": 1})
    with monkeypatch.context() as patch:
        _break(patch)
        halted = _post(client, KEYED + "/validate", BODY, owner, "v1").json()
    assert halted["status"] == "halted"
    assert "row 1 of 1" in halted["report"]["error"] and "257" in halted["report"]["error"]
    fine = _post(client, KEYED + "/validate", BODY, owner, "v2").json()
    assert fine["status"] == "validated" and fine["report"]["plan"]["would_append"] == 1
    assert client.get("/data/requests", headers=owner).json()["requests"] == []
    assert client.get("/data/logs/test.keyed/verify", headers=owner).json()["entries"] == 0
    journal = client.get("/data/journal/test.keyed", headers=owner).json()
    assert journal["ingests"] == [] and journal["interrupted"] == []
    assert [entry["ingest_id"] for entry in journal["validations"]] == [
        halted["ingest_id"],
        fine["ingest_id"],
    ]
    assert _run(client, owner, _keyed(client, owner, "p1"), "r1").json()["status"] == "succeeded"


def test_a_same_key_validate_fetches_once_and_points_at_the_journal(tmp_path, monkeypatch):
    _env, client, owner = _world(tmp_path)
    calls = _count_fetches(monkeypatch)
    first = _post(client, KEYED + "/validate", BODY, owner, "v1").json()
    again = _post(client, KEYED + "/validate", BODY, owner, "v1").json()
    assert calls == ["a"]
    assert again["status"] == "started" and again["report"] is None
    assert again["ingest_id"] == first["ingest_id"]


def test_validate_replay_and_clear_stale_are_the_owners_only(tmp_path):
    env, client, _owner = _world(tmp_path)
    agent = _agent(env, ["data:read", "data:propose"], "proposer")
    for path, body in (
        (KEYED + "/validate", BODY),
        (KEYED + "/replay", {}),
        ("/data/requests/clear-stale", {}),
    ):
        assert _post(client, path, body, agent, "k1").status_code == 403, path


def test_validate_refuses_what_an_ingest_refuses(tmp_path):
    env, client, owner = _world(tmp_path)

    def refused(key, **changes):
        response = _post(client, KEYED + "/validate", BODY | changes, owner, key)
        assert response.status_code == 409, response.text
        return response.json()["detail"].split(":", 1)[0]

    long = {"start": "2026-01-01", "end": "2026-03-01"}
    assert refused("v1", window=long) == "ingest_window_too_long"
    assert refused("v2", request={"nope": 1}) == "ingest_request_invalid"
    config = json.loads((env.state / "research-data.json").read_text())
    del config["connectors"]["test.keyed"]
    write_private(env.state / "research-data.json", json.dumps(config))
    assert refused("v3") == "connector_not_configured"


def test_a_validation_pays_a_declared_cost_under_the_daily_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(KeyedConnector, "limits", ConnectorLimits(9, 31, 40))
    env, client, owner = _world(tmp_path)
    _configure(env, daily_cost_cents_max=100)
    calls = _count_fetches(monkeypatch)
    assert _post(client, KEYED + "/validate", BODY, owner, "v1").status_code == 200
    first = _keyed(client, owner, "p1")
    assert _run(client, owner, first, "r1").json()["cost_cents"] == 40
    for response in (
        _post(client, KEYED + "/validate", BODY, owner, "v2"),
        _run(client, owner, _keyed(client, owner, "p2"), "r2"),
    ):
        assert response.json()["detail"].startswith("ingest_cost_limited")
    assert calls == ["a", "a"]
    # A replay downloads nothing, so it costs nothing.
    replayed = _post(client, KEYED + "/replay", {}, owner, "y1").json()
    assert replayed["status"] == "succeeded" and replayed["cost_cents"] == 0


# -- replay --------------------------------------------------------------------------------


def test_a_fixed_connector_replays_a_halted_ingest_without_a_fetch(tmp_path, monkeypatch):
    env, client, owner = _world(tmp_path)
    _configure(env, keyed={"max_runs_per_day": 1})
    calls = _count_fetches(monkeypatch)
    with monkeypatch.context() as patch:
        _break(patch)
        halted = _run(client, owner, _keyed(client, owner, "p1"), "r1").json()
    assert halted["status"] == "failed"
    replayed = _post(client, KEYED + "/replay", {}, owner, "y1")
    row = replayed.json()
    assert row["status"] == "succeeded" and row["result"]["appended"] == 1
    assert row["request"]["replay_of"] == halted["result"]["ingest_id"]
    assert row["request"]["window"] == DAY and row["request"]["request"] == {"series": "a"}
    assert row["result"]["replayed_from"] == halted["result"]["ingest_id"]
    assert calls == ["a"]
    # The same key answers with the recorded request and writes nothing more.
    assert _post(client, KEYED + "/replay", {}, owner, "y1").json()["id"] == row["id"]
    assert client.get("/data/logs/test.keyed/verify", headers=owner).json()["entries"] == 1


def test_replay_picks_by_request_and_refuses_when_nothing_matches(tmp_path):
    _env, client, owner = _world(tmp_path)
    nothing = _post(client, KEYED + "/replay", {}, owner, "y0")
    assert nothing.json()["detail"].startswith("connector_replay_unavailable")
    first = _post(client, KEYED + "/validate", BODY, owner, "v1").json()
    _post(client, KEYED + "/validate", BODY | {"request": {"series": "b"}}, owner, "v2")
    row = _post(client, KEYED + "/replay", BODY, owner, "y1").json()
    assert row["request"]["replay_of"] == first["ingest_id"]
    missing = _post(client, KEYED + "/replay", {"ingest_id": "0" * 32}, owner, "y2")
    assert missing.json()["detail"].startswith("connector_replay_unavailable")
    half = _post(client, KEYED + "/replay", {"request": {"series": "a"}}, owner, "y3")
    assert half.status_code == 422
    assert len(client.get("/data/requests", headers=owner).json()["requests"]) == 1


# -- the run quota -------------------------------------------------------------------------


def test_a_halted_run_does_not_spend_the_daily_run_but_a_success_does(tmp_path):
    env, client, owner = _world(tmp_path)
    _configure(env, keyed={"max_runs_per_day": 1})
    for index in range(2):
        row = _keyed(client, owner, f"p{index}", series="boom")
        assert _run(client, owner, row, f"r{index}").json()["status"] == "failed"
    assert _run(client, owner, _keyed(client, owner, "p2"), "r2").json()["status"] == "succeeded"
    limited = _run(client, owner, _keyed(client, owner, "p3"), "r3")
    assert limited.json()["detail"].startswith("ingest_rate_limited")


# -- stale runs ----------------------------------------------------------------------------


def _strand(env, client, owner, key, started_at):
    """A request whose process died: ``running``, with nothing executing it."""
    row = _keyed(client, owner, key)
    database = sqlite3.connect(env.state / "tessera.sqlite3")
    with database:
        database.execute(
            "UPDATE research_data_requests SET status='running', started_at=? WHERE id=?",
            (started_at, row["id"]),
        )
    database.close()
    return row["id"]


def _clear(client, owner, key, **body):
    return _post(client, "/data/requests/clear-stale", body, owner, key)


def test_a_running_request_holds_its_slot_until_it_is_cleared(tmp_path):
    env, client, owner = _world(tmp_path)
    _configure(env, keyed={"max_runs_per_day": 1})
    now = research_data_commands.utc_now()
    stuck = _strand(env, client, owner, "p1", now)
    waiting = _keyed(client, owner, "p2")
    assert _run(client, owner, waiting, "r1").json()["detail"].startswith("ingest_rate_limited")
    # Too young for the sweep, but the owner may name it.
    assert _clear(client, owner, "c1").json() == {"cleared": [], "active": []}
    assert _clear(client, owner, "c2", request_id=stuck).json()["cleared"] == [stuck]
    row = client.get(f"/data/requests/{stuck}", headers=owner).json()
    assert row["status"] == "failed" and row["finished_at"]
    assert row["result"]["status"] == "halted"
    assert row["result"]["error"] == "cleared_stale_running" and row["result"]["cleared_by"]
    assert _run(client, owner, waiting, "r2").json()["status"] == "succeeded"
    again = _clear(client, owner, "c3", request_id=stuck)
    assert again.json()["detail"].startswith("data_request_not_running")
    assert _clear(client, owner, "c4", request_id="dreq_" + "0" * 32).status_code == 404


def test_the_sweep_takes_old_requests_of_the_named_connector(tmp_path):
    env, client, owner = _world(tmp_path)
    stuck = _strand(env, client, owner, "p1", "2026-01-01T00:00:00.000001Z")
    other = _clear(client, owner, "c1", connector_id="local.files").json()
    assert other["cleared"] == []
    assert _clear(client, owner, "c2", connector_id="test.keyed").json()["cleared"] == [stuck]
    assert _clear(client, owner, "c3", max_age_seconds=1).status_code == 422


def test_a_request_this_service_is_executing_is_never_cleared(tmp_path):
    env, client, owner = _world(tmp_path)
    live = _strand(env, client, owner, "p1", "2026-01-01T00:00:00Z")
    with _active(live):
        assert _clear(client, owner, "c1").json() == {"cleared": [], "active": [live]}
        refused = _clear(client, owner, "c2", request_id=live)
        assert refused.json()["detail"].startswith("data_request_active")
    assert _clear(client, owner, "c3").json()["cleared"] == [live]


# -- the next window -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("last_end", "limit", "expected"),
    [
        ("2026-01-10", 31, {"start": "2026-01-11", "end": "2026-01-20"}),
        ("2026-01-10", 3, {"start": "2026-01-11", "end": "2026-01-13"}),
        ("2026-01-19", 31, {"start": "2026-01-20", "end": "2026-01-20"}),
        ("2026-01-20", 31, None),
        ("2026-02-01", 31, None),
        ("2025-12-31", 1, {"start": "2026-01-01", "end": "2026-01-01"}),
    ],
)
def test_next_window_is_inclusive_capped_and_ends_today(last_end, limit, expected):
    assert next_window(last_end, "2026-01-20", limit) == expected


def test_the_listing_suggests_the_window_after_the_last_succeeded_ingest(tmp_path, monkeypatch):
    env, client, owner = _world(tmp_path)

    def suggested():
        listed = client.get("/data/connectors", headers=owner).json()["connectors"]
        (found,) = [c for c in listed if c["connector_id"] == "test.keyed"]
        return found["suggested_next_window"]

    assert suggested() is None
    january = {"start": "2026-01-01", "end": "2026-01-10"}
    done = _keyed(client, owner, "p1", window=january)
    _run(client, owner, done, "r1")
    failed = _keyed(client, owner, "p2", "boom", {"start": "2026-01-11", "end": "2026-01-20"})
    _run(client, owner, failed, "r2")
    _keyed(client, owner, "p3", window={"start": "2026-01-11", "end": "2026-01-30"})
    # From the succeeded ingest only, within the connector's 31-day limit.
    assert suggested() == {
        "start": "2026-01-11",
        "end": "2026-02-10",
        "after_request_id": done["id"],
    }
    _configure(env, keyed={"max_window_days": 7})
    assert suggested()["end"] == "2026-01-17"


# -- secret files --------------------------------------------------------------------------


def _secret_path(env):
    return env.state / "research-data-secrets" / "keyed-key"


def test_a_missing_secret_is_refused_before_any_fetch_or_slot(tmp_path, monkeypatch):
    env, client, owner = _world(tmp_path)
    calls = _count_fetches(monkeypatch)
    row = _keyed(client, owner, "p1")
    _post(client, KEYED + "/validate", BODY, owner, "v0")
    calls.clear()
    _secret_path(env).unlink()
    for response in (
        _run(client, owner, row, "r1"),
        _post(client, KEYED + "/validate", BODY, owner, "v1"),
        _post(client, KEYED + "/replay", {}, owner, "y1"),
    ):
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail.startswith("connector_secret_unavailable: test.keyed: ")
        assert "research-data-secrets/keyed-key is missing" in detail
        assert str(tmp_path) not in detail
    assert calls == []
    shown = client.get(f"/data/requests/{row['id']}", headers=owner).json()
    assert shown["status"] == "proposed" and shown["started_at"] is None
    write_private(_secret_path(env), SECRET)
    assert _run(client, owner, row, "r2").json()["status"] == "succeeded"


def test_an_unusable_secret_file_is_named_and_its_value_is_not(tmp_path):
    env, _client, _owner = _world(tmp_path)
    path, refs = _secret_path(env), {"api_key": "credential-ref:keyed-key"}

    def refusal():
        with pytest.raises(DataConfigError) as raised:
            resolve_secrets(env.state, refs, ("api_key",))
        assert "research-data-secrets/keyed-key" in str(raised.value)
        assert SECRET not in str(raised.value)
        return str(raised.value)

    path.chmod(0o644)
    assert "group or others" in refusal()
    write_private(path, "")
    path.chmod(0o600)
    assert "empty" in refusal()
    path.write_text(f"{SECRET} {SECRET}")
    assert "malformed" in refusal()
    path.write_bytes(b"\xff\xfe" + SECRET.encode())
    assert "malformed" in refusal()
    if os.geteuid() != 0:  # root reads any file
        path.chmod(0o000)
        assert "not readable" in refusal()
        path.chmod(0o600)
    path.unlink()
    path.symlink_to(tmp_path / "elsewhere")
    assert "symlink" in refusal()


def test_deploy_check_reports_secret_files_without_reading_them(tmp_path):
    from tessera_control import deploy_check_cli

    env, _client, _owner = _world(tmp_path)
    assert connector_secrets_finding(env.state).status == "ok"
    # Contents are not checked, so a malformed value still passes here.
    _secret_path(env).write_text("two words")
    assert connector_secrets_finding(env.state).status == "ok"
    _secret_path(env).unlink()
    finding = connector_secrets_finding(env.state)
    assert finding.status == "warn"
    assert finding.detail["problems"] == ["test.keyed: research-data-secrets/keyed-key is missing"]
    _configure(env, keyed={"secrets": {}})
    assert connector_secrets_finding(env.state).detail["problems"] == [
        "test.keyed: no secret ref for api_key"
    ]
    gathered = deploy_check_cli.gather(
        state_dir=env.state,
        executor_configs=[],
        live_configs=[],
        providers_file=None,
        max_backup_bytes=None,
        smoke=False,
    )
    assert [f.status for f in gathered if f.check_id == "config.connector_secrets"] == ["warn"]
    write_private(env.state / "research-data.json", "{")
    assert connector_secrets_finding(env.state).status == "fail"
    (env.state / "research-data.json").unlink()
    assert connector_secrets_finding(env.state).status == "skipped"


# -- the owner CLI -------------------------------------------------------------------------


def test_owner_cli_validates_replays_and_clears(tmp_path, capsys):
    env, client, owner = _world(tmp_path)
    header = ["--owner-header", str(env.state / "owner.header")]
    window = ["--start", DAY["start"], "--end", DAY["end"]]
    code, checked = _cli(
        client,
        ["data", "validate", "test.keyed", "--request-json", '{"series": "a"}', *window, *header],
        capsys,
    )
    assert code == 0 and checked["status"] == "validated"
    code, row = _cli(
        client,
        ["data", "replay", "test.keyed", "--ingest-id", checked["ingest_id"], *header],
        capsys,
    )
    assert code == 0 and row["status"] == "succeeded"
    code, listed = _cli(client, ["data", "connectors", *header], capsys)
    (keyed,) = [c for c in listed["connectors"] if c["connector_id"] == "test.keyed"]
    assert keyed["suggested_next_window"]["start"] == "2026-01-03"
    stuck = _strand(env, client, owner, "p1", "2026-01-01T00:00:00Z")
    code, cleared = _cli(
        client, ["data", "clear-stale", "--max-age-seconds", "600", *header], capsys
    )
    assert code == 0 and cleared["cleared"] == [stuck]


def test_no_new_action_is_an_agent_tool():
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES

    words = ("validate", "replay", "clear")
    assert not [name for name in DATA_TOOL_SCOPES if any(word in name for word in words)]
