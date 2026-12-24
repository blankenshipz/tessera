"""``POST /data/sealed-windows/release``: one planned, owner-only release after scoring, and what
it opens (one connector's window and segment files) and leaves sealed (everything else).

Synthetic fixtures only (``CardWorld``). The plan's window is sealed on two connectors."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import uuid

import pytest
from campaign_runner_harness import dump
from fastapi.testclient import TestClient
from synthetic_module_fixture import (
    insert_locked_synthetic_plan,
    install_synthetic,
    synthetic,
    synthetic_plan_content,
)
from test_cut_manifest_reader import store_cut
from test_holdout_admission_exemption import (  # noqa: F401 (card is a fixture)
    AS_OF,
    CONNECTOR,
    OTHER_CONNECTOR,
    WINDOW,
    card,
    segments,
    snapshot,
)

from tessera_control import campaign_holdout, research_modules, sealed_windows
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.dated_rows import CUT_MANIFEST
from tessera_control.plan_seals import PlanSeal, PlanSealRefused, candidate_sealed_windows
from tessera_control.sealed_window_releases import (
    GENESIS_HASH,
    RELEASE_PATH,
    RELEASED_EVENT,
    released_windows,
)
from tessera_control.store import Conflict, canonical_digest

LABELS = ["holdout", "walk"]
WALK = {"start": "2000-01-01", "end": "2006-12-30", "test_years": [2005]}


def _program(card, campaign: str, labels) -> None:  # noqa: F811
    """A program whose first slice the campaign spent; ``labels`` in slice order, or ``None``
    for an unlabelled program. An empty list is a damaged record, which no program is created
    with, so it is put in place after the spend."""
    from tessera_control.attempt_ledger import create_program, spend_test

    actor = card.env.human()
    with card.env.store.runner_connection() as connection:
        slices = [{"label": label, "alpha": 0.05} for label in labels] if labels else None
        program = create_program(connection, actor, name="holdout", slices=slices).id
        first = labels[0] if labels else None
        spend_test(connection, program, actor=actor, campaign_id=campaign, slice_label=first)
        if labels == []:
            connection.execute("DROP TRIGGER research_attempt_programs_no_update")
            connection.execute(
                "UPDATE research_attempt_programs SET slice_labels_json='[]' WHERE id=?",
                (program,),
            )


def _releasable(card) -> str:  # noqa: F811
    """The scored claim's id; its campaign spent the card's slice."""
    if "releasable" not in card.saved:
        campaign = card.scored()
        _program(card, campaign, LABELS)
        card.save("releasable")
    card.restore("releasable")
    return card.claims()[0]["id"]


def _post(card, claim: str, key: str = "release", headers=None, **changes):  # noqa: F811
    client = TestClient(create_app(card.env.state), raise_server_exceptions=False)
    if headers is None:
        name, value = (card.env.state / "owner.header").read_text().strip().split(": ", 1)
        headers = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    body = {"experiment_id": card.ref[0], "connector_id": CONNECTOR, "claim_id": claim} | changes
    extra = {} if key is None else {"Idempotency-Key": key}
    return client.post(RELEASE_PATH, json=body, headers=headers | extra)


def _refused(response, code: str, text: str = "") -> None:
    assert response.status_code == 409, response.text
    assert response.json()["code"] == code, response.text
    assert text in response.json()["detail"], response.text


def _read(card, function, *args):  # noqa: F811
    connection = card.connect()
    try:
        return function(connection, *args)
    finally:
        connection.close()


def _windows(card) -> set[tuple[str, str]]:  # noqa: F811
    found = _read(card, sealed_windows.read_windows)
    return {(window.experiment_id, window.connector_id) for window in found}


def _corrupt(card) -> None:  # noqa: F811
    card.env.execute("DROP TRIGGER sealed_window_releases_no_update")
    card.env.execute("UPDATE sealed_window_releases SET window_end='2007-06-30'")


# -- the release ------------------------------------------------------------------------------


def test_one_release_is_recorded_audited_chained_and_permanent(card):  # noqa: F811
    claim = _releasable(card)
    # Another experiment seals the same days of one of the connectors.
    holdout = {"start": WINDOW[0], "end": WINDOW[1], "connectors": [CONNECTOR]}
    other = insert_locked_synthetic_plan(
        card.database, sealed_holdout=holdout, walk_forward=WALK
    ).split("@")[0]
    mine = card.ref[0]
    everything = {(mine, CONNECTOR), (mine, OTHER_CONNECTOR), (other, CONNECTOR)}
    assert _windows(card) == everything
    revision = _read(card, sealed_windows.revision_bytes)
    assert _read(card, sealed_windows.revision_bytes) == revision

    first = _post(card, claim)
    assert first.status_code == 201, first.text
    row = first.json()
    (stored,) = card.env.query("SELECT * FROM sealed_window_releases")
    assert dict(stored) == row
    entry = card.world.row("SELECT * FROM research_attempt_entries WHERE kind='confirmatory_test'")
    expected = {
        "seq": 1,
        "experiment_id": mine,
        "plan_content_digest": card.ref[1],
        "connector_id": CONNECTOR,
        "window_start": WINDOW[0],
        "window_end": WINDOW[1],
        "claim_id": claim,
        "claim_status": "scored",
        "statistic_digest": canonical_digest(json.loads(card.claims()[0]["statistic_json"])),
        "ledger_entry_hash": entry["entry_hash"],
        "released_by": card.env.owner["id"],
        "prev_hash": GENESIS_HASH,
    }
    assert expected.items() <= row.items()
    assert (
        card.world.row(
            "SELECT receipt_digest FROM campaign_receipts WHERE campaign_id=?",
            card.claims()[0]["campaign_id"],
        )["receipt_digest"]
        == row["receipt_digest"]
    )
    (event,) = card.env.query(
        "SELECT * FROM operator_audit_events WHERE event_type=? AND org_id=?",
        RELEASED_EVENT,
        card.env.owner["org_id"],
    )
    assert json.loads(event["payload_json"])["release_id"] == row["id"]

    # Only this experiment's window on this connector is lifted.
    assert _windows(card) == everything - {(mine, CONNECTOR)}
    assert _read(card, sealed_windows.revision_bytes) != revision
    ceiling = sealed_windows.read_ceiling(card.database, [CONNECTOR])
    assert ceiling is not None and ceiling.start == WINDOW[0]  # the other experiment's

    # The same command replays; a new one is refused; nothing is written twice.
    assert _post(card, claim).json() == row
    _refused(_post(card, claim, "again"), "sealed_window_already_released")
    second = _post(card, claim, "news", connector_id=OTHER_CONNECTOR).json()
    assert (second["seq"], second["prev_hash"]) == (2, row["entry_hash"])
    assert _windows(card) == {(other, CONNECTOR)}
    assert len(_read(card, released_windows)) == 2
    for statement in (
        "UPDATE sealed_window_releases SET connector_id='x.y'",
        "DELETE FROM sealed_window_releases",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            card.env.execute(statement)

    # The snapshot was opened once: no second claim, released or not.
    with pytest.raises(Conflict) as again:
        card.env.submit(spec=card.spec("again"))
    assert again.value.code == "holdout_already_claimed"


def test_read_ceiling_lifts_when_the_only_window_is_released(card):  # noqa: F811
    claim = _releasable(card)
    assert sealed_windows.read_ceiling(card.database, [CONNECTOR]).start == WINDOW[0]
    assert _post(card, claim).status_code == 201
    assert sealed_windows.read_ceiling(card.database, [CONNECTOR]) is None
    assert sealed_windows.read_ceiling(card.database, [OTHER_CONNECTOR]).start == WINDOW[0]


# -- who may ask, and the four preconditions --------------------------------------------------


def test_only_the_owner_releases_and_only_with_an_idempotency_key(card):  # noqa: F811
    claim = _releasable(card)
    card.env.agent(["data:read", "data:propose"], name="reader")
    agent = {
        "Authorization": "Bearer synthetic-reader-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    assert _post(card, claim, headers=agent).status_code == 403
    assert _post(card, claim, headers={}).status_code == 401
    assert _post(card, claim, key=None).status_code in {400, 422}
    assert _post(card, claim, extra="x").status_code in {400, 422}
    assert card.env.query("SELECT * FROM sealed_window_releases") == []


def test_a_release_the_plan_did_not_register_is_refused(card):  # noqa: F811
    claim = _releasable(card)
    missing = _post(card, "holdout_claim_" + "0" * 32)
    assert missing.status_code == 404, missing.text
    _refused(_post(card, claim, experiment_id="rexp_" + "a" * 32), "release_not_planned")
    _refused(_post(card, claim, connector_id="vendor.other"), "release_not_planned", "list")
    # A card that no longer hashes to the claim's: the release rule cannot be swapped later.
    card.policy["gate_card"]["post_score_release"]["after"] = "scored_or_spent"
    _refused(_post(card, claim), "release_not_planned", "digest")
    card.reset()
    # The plan's pin is not the snapshot the claim opened.
    module = synthetic()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "plan_sealed_inputs", lambda _extension: [])
        _refused(_post(card, claim), "release_not_planned", "pin")
    # The plan seals no such window.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "plan_sealed_windows", lambda _extension: [])
        _refused(_post(card, claim), "release_not_planned", "window")
    assert card.env.query("SELECT * FROM sealed_window_releases") == []
    assert _post(card, claim).status_code == 201


def _close(card, campaign: str, periods: int) -> str:  # noqa: F811
    measured = [{"name": "test_score", "value": 3.0}, {"name": "test_periods", "value": periods}]
    attempt = {"attempt": 1, "measurements_json": json.dumps(measured)}
    with card.env.store.runner_connection() as connection:
        campaign_holdout.score_claim(connection, campaign, "final", attempt, AS_OF)
    (row,) = card.claims()
    return row["status"]


def test_an_open_or_unscored_claim_is_not_final(card):  # noqa: F811
    campaign = card.opened()
    claim = card.claims()[0]["id"]
    _refused(_post(card, claim), "release_claim_not_final", "opened")
    assert _close(card, campaign, 1) == "spent"
    _refused(_post(card, claim), "release_claim_not_final", "spent")
    # ``scored_or_spent`` gets past that rule to the next: the campaign has not finished.
    card.approved()
    card.policy["gate_card"]["post_score_release"]["after"] = "scored_or_spent"
    campaign = card.opened()
    claim = card.claims()[0]["id"]
    _refused(_post(card, claim), "release_claim_not_final", "opened")
    assert _close(card, campaign, 1) == "spent"
    _refused(_post(card, claim), "release_claim_not_final", "has not finished")


def test_a_spent_claim_is_released_only_when_the_card_says_so(card):  # noqa: F811
    world = card.world
    campaign = card.approved()
    card.policy["gate_card"]["post_score_release"]["after"] = "scored_or_spent"
    usual = world.default_scenario
    world.default_scenario = (0, {"data.json": json.dumps({"score": 3, "periods": 10})})
    try:
        world.tick_all(campaign)
    finally:
        world.default_scenario = usual
    assert world.status(campaign) == "succeeded", dump(world, campaign)
    (claim,) = card.claims()
    assert (claim["status"], claim["close_reason"]) == ("spent", "below_min_periods")
    _program(card, campaign, LABELS)
    released = _post(card, claim["id"])
    assert released.status_code == 201, released.text
    assert released.json()["claim_status"] == "spent"


def test_the_campaign_must_be_terminal_with_a_verified_receipt(card):  # noqa: F811
    claim = _releasable(card)
    campaign = card.claims()[0]["campaign_id"]
    card.env.execute("UPDATE campaigns SET status='running' WHERE id=?", campaign)
    _refused(_post(card, claim), "release_claim_not_final", "has not finished")
    card.restore("releasable")
    guards = card.env.query(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='campaign_receipts'"
    )
    for guard in guards:
        card.env.execute(f"DROP TRIGGER {guard['name']}")
    card.env.execute(
        "UPDATE campaign_receipts SET receipt_json=replace(receipt_json, 'pass', 'fail') "
        "WHERE campaign_id=?",
        campaign,
    )
    _refused(_post(card, claim), "receipt_digest_mismatch")
    card.env.execute("DELETE FROM campaign_receipts WHERE campaign_id=?", campaign)
    _refused(_post(card, claim), "release_claim_not_final", "no receipt")
    assert card.env.query("SELECT * FROM sealed_window_releases") == []


@pytest.mark.parametrize("labels", ["no program", None, ["walk", "holdout"], []])
def test_the_cards_slice_must_be_the_one_spent(card, labels):  # noqa: F811
    """A slice named elsewhere in the program, or never named, was not spent on this holdout."""
    campaign = card.scored()
    if labels != "no program":
        _program(card, campaign, labels)
    _refused(_post(card, card.claims()[0]["id"]), "release_slice_not_spent", "holdout")


def test_a_slice_spent_by_another_campaign_does_not_count(card):  # noqa: F811
    card.scored()
    _program(card, card.source, LABELS)
    _refused(_post(card, card.claims()[0]["id"]), "release_slice_not_spent")


# -- a damaged record opens nothing -----------------------------------------------------------


def test_a_corrupted_release_makes_the_windows_unreadable(card):  # noqa: F811
    claim = _releasable(card)
    assert _post(card, claim).status_code == 201
    _corrupt(card)
    with pytest.raises(PlanSealRefused) as refused:
        _read(card, released_windows)
    assert refused.value.code == "plan_seal_unreadable"
    with pytest.raises(Conflict, match="plan_seal_unreadable"):
        _read(card, sealed_windows.read_windows)
    with pytest.raises(Conflict, match="plan_seal_unreadable"):
        sealed_windows.read_ceiling(card.database, [CONNECTOR])
    assert _read(card, sealed_windows.revision_bytes) == b"sealed-windows:unreadable"
    response = _post(card, claim, "news", connector_id=OTHER_CONNECTOR)
    _refused(response, "plan_seal_unreadable")
    assert len(card.env.query("SELECT * FROM sealed_window_releases")) == 1


# -- the byte seal ----------------------------------------------------------------------------


def _shas(files: dict[str, bytes]) -> dict[str, str]:
    import hashlib

    return {path: hashlib.sha256(content).hexdigest() for path, content in files.items()}


def test_only_the_released_connectors_segments_leave_the_sealed_files(card):  # noqa: F811
    claim = _releasable(card)
    parts = _shas(segments())
    prices, news = (
        parts[f"segments/{name}/2007-06.jsonl"] for name in (CONNECTOR, OTHER_CONNECTOR)
    )

    def seal(pair: tuple[str, str], experiment: str = card.ref[0]) -> PlanSeal:
        return PlanSeal("tessera.synthetic", experiment, *pair)

    def sealed(*seals: PlanSeal) -> frozenset[str]:
        return _read(card, campaign_holdout._sealed_file_shas, list(seals))

    def inventory(pair: tuple[str, str]) -> dict[str, str]:
        row = card.world.row("SELECT manifest_json FROM source_snapshots WHERE id=?", pair[0])
        return {
            e["relative_path"]: e["sha256"] for e in json.loads(row["manifest_json"])["entries"]
        }

    inside = card.store_v2()
    outside = card.store_v2(bound="2008-01-01")
    before = card.store_v2(floor="2006-12-31")
    v1 = card.store_v2(version="tessera-dated-rows-v1")
    broken = card.store_v2(note="broken")
    card.env.execute(
        "UPDATE snapshot_files SET content=x'7b7d' WHERE snapshot_id=? AND relative_path=?",
        broken[0],
        CUT_MANIFEST,
    )
    card.save("segmented")
    whole = frozenset(inventory(inside).values())
    assert {prices, news} < whole and sealed(seal(inside)) == whole

    assert _post(card, claim).status_code == 201
    assert sealed(seal(inside)) == whole - {prices}  # the manifest and the other connector stay
    # Another experiment's seal on the same bytes holds.
    assert sealed(seal(inside), seal(inside, "rexp_" + "b" * 32)) == whole
    # Not wholly inside the released days, not segmented, or not readable: every file stays.
    for name, pair in {"outside": outside, "before": before, "v1": v1, "broken": broken}.items():
        assert sealed(seal(pair)) == frozenset(inventory(pair).values()), name
    _corrupt(card)
    assert sealed(seal(inside)) == whole


def test_a_successor_cut_may_share_a_released_segment_but_never_the_snapshot(card):  # noqa: F811
    claim = _releasable(card)
    project = card.env.project["id"]
    files = segments()
    paths = {name: f"segments/{name}/2007-06.jsonl" for name in (CONNECTOR, OTHER_CONNECTOR)}

    def successor(name: str) -> tuple[str, str]:
        content = {paths[name]: files[paths[name]], "own.txt": b"successor"}
        ident = store_cut(card.env, content, chunked=False)
        row = card.world.row("SELECT digest FROM source_snapshots WHERE id=?", ident)
        return ident, row["digest"]

    def refusal(pair: tuple[str, str]) -> str | None:
        spec = card.training_spec("successor")
        spec["stages"][0]["inputs"] = [snapshot("cut", pair)]
        stage = normalize(parse_spec(spec)).stages[0]
        reason = _read(card, campaign_holdout.sealed_input_refusal, project, stage)
        return None if reason is None else reason.split(":")[0]

    prices, news = successor(CONNECTOR), successor(OTHER_CONNECTOR)
    held = card.store_v2()
    refused = "plan_sealed_input_refused"

    def answers() -> list[str | None]:
        # The plan also seals ``held``, a segmented cut sharing both connectors' segments. The
        # release below is of the claim's own snapshot, so the pin is off while it is asked for.
        card.holdout_pin = held
        try:
            return [refusal(pair) for pair in (prices, news, held, (prices[0], held[1]))]
        finally:
            card.holdout_pin = None

    assert answers() == [refused] * 4
    assert _post(card, claim).status_code == 201
    assert answers() == [None, refused, refused, refused]


# -- a later lock -----------------------------------------------------------------------------


def test_released_days_cannot_be_sealed_again(card):  # noqa: F811
    claim = _releasable(card)
    assert _post(card, claim).status_code == 201

    def candidate(start: str, end: str, *connectors: str, checked: bool = True) -> int:
        holdout = {"start": start, "end": end, "connectors": list(connectors)}
        extension = synthetic_plan_content(sealed_holdout=holdout, walk_forward=WALK)
        content = {"extensions": {"synthetic": extension}}
        experiment = "rexp_" + "c" * 32
        if not checked:
            return len(candidate_sealed_windows(experiment, content))
        connection = card.connect()
        try:
            return len(candidate_sealed_windows(experiment, content, connection))
        finally:
            connection.close()

    for days in (WINDOW, ("2007-12-31", "2009-12-31"), ("2006-12-31", "2007-01-01")):
        with pytest.raises(PlanSealRefused) as refused:
            candidate(*days, OTHER_CONNECTOR, CONNECTOR)
        assert refused.value.code == "sealed_window_already_released"
        assert candidate(*days, OTHER_CONNECTOR) == 1  # not released on this connector
        assert candidate(*days, CONNECTOR, checked=False) == 1  # content alone still reads
    assert candidate("2008-01-01", "2009-12-31", CONNECTOR) == 1
    _corrupt(card)
    with pytest.raises(PlanSealRefused) as refused:
        candidate("2008-01-01", "2009-12-31", CONNECTOR)
    assert refused.value.code == "plan_seal_unreadable"


@pytest.fixture
def installed(monkeypatch):
    """A lock re-checks every enabled module, which drops one that is not installed."""
    install_synthetic(monkeypatch)
    yield
    research_modules._DISCOVERY.clear()


def _lock_route(card):  # noqa: F811
    """``(propose, preview, lock)`` over the owner's HTTP routes."""
    from test_research_experiments import content

    client = TestClient(create_app(card.env.state), raise_server_exceptions=False)
    name, value = (card.env.state / "owner.header").read_text().strip().split(": ", 1)
    headers = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}

    def post(path: str, body: dict):
        return client.post(path, json=body, headers=headers | {"Idempotency-Key": uuid.uuid4().hex})

    def propose(days, connector: str, amends: str | None = None) -> dict:
        holdout = {"start": days[0], "end": days[1], "connectors": [connector]}
        extension = synthetic_plan_content(sealed_holdout=holdout, walk_forward=WALK)
        body = {"content": content(extensions={"synthetic": extension})}
        if amends is None:
            created = post("/experiments", body)
        else:
            amendment = {"expected_current_version": 1, "reason": "seal the released days again"}
            created = post(f"/experiments/{amends}/versions", body | amendment)
        assert created.status_code == 201, created.text
        return created.json()["version"] if amends is None else created.json()

    def preview(version: dict) -> dict:
        path = f"/experiments/versions/{version['id']}/lock-preview"
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    def lock(version: dict):
        body = {"expected_content_digest": version["content_digest"]}
        return post(f"/experiments/versions/{version['id']}/lock", body)

    return propose, preview, lock


def test_the_lock_route_refuses_a_window_over_released_days(card, installed):  # noqa: F811
    """The lock decision and its preview pass their own connection, so the rule holds there."""
    claim = _releasable(card)
    propose, preview, lock = _lock_route(card)
    pending = propose(WINDOW, CONNECTOR)
    assert preview(pending)["blockers"] == []  # nothing is released yet
    assert _post(card, claim).status_code == 201

    overlap = ("2007-12-31", "2009-12-31")
    refused = {
        "proposed before the release": pending,
        "another experiment": propose(overlap, CONNECTOR),
        "the same experiment": propose(overlap, CONNECTOR, amends=card.ref[0]),
    }
    for name, version in refused.items():
        assert preview(version)["blockers"] == ["experiment_content_invalid"], name
        response = lock(version)
        _refused(response, "experiment_content_invalid", "sealed_window_already_released: ")
        row = card.world.row(
            "SELECT status FROM experiment_definition_versions WHERE id=?", version["id"]
        )
        assert row["status"] == "proposed", name

    later = ("2008-01-01", "2009-12-31")
    for days, connector in ((later, CONNECTOR), (overlap, OTHER_CONNECTOR)):
        version = propose(days, connector)
        assert preview(version)["blockers"] == []
        locked = lock(version)
        assert locked.status_code == 200, locked.text
        assert (version["experiment_id"], connector) in _windows(card)


def test_a_damaged_release_record_blocks_the_lock_route(card, installed):  # noqa: F811
    claim = _releasable(card)
    assert _post(card, claim).status_code == 201
    _corrupt(card)
    propose, preview, lock = _lock_route(card)
    version = propose(("2008-01-01", "2009-12-31"), CONNECTOR)
    assert preview(version)["blockers"] == ["experiment_content_invalid"]
    _refused(lock(version), "experiment_content_invalid", "plan_seal_unreadable: ")


def test_the_lock_check_reads_released_days_on_the_connection_it_is_given(card):  # noqa: F811
    from tessera_control import research_experiment_commands as commands

    claim = _releasable(card)
    holdout = {"start": WINDOW[0], "end": WINDOW[1], "connectors": [CONNECTOR]}
    extension = synthetic_plan_content(sealed_holdout=holdout, walk_forward=WALK)
    content = {"extensions": {"synthetic": extension}}
    version = {"experiment_id": "rexp_" + "c" * 32}

    def renamed_caller() -> str | None:
        any_name = card.connect()  # nothing depends on what a caller calls it
        try:
            return commands._unreadable_windows(any_name, version, content)
        finally:
            any_name.close()

    assert renamed_caller() is None  # nothing is released yet
    assert _post(card, claim).status_code == 201
    assert renamed_caller().startswith("sealed_window_already_released: ")


def test_the_released_window_is_matched_on_its_exact_days(card):  # noqa: F811
    """A release of one window says nothing about another window of the same experiment."""
    claim = _releasable(card)
    assert _post(card, claim).status_code == 201
    module = synthetic()
    real = module.plan_sealed_windows

    def wider(extension):
        return [{**item, "end": "2008-01-31"} for item in real(extension)]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "plan_sealed_windows", wider)
        assert _windows(card) == {(card.ref[0], CONNECTOR), (card.ref[0], OTHER_CONNECTOR)}
    (item,) = _read(card, released_windows)
    assert item.key == (card.ref[0], CONNECTOR, *WINDOW)
    assert dataclasses.is_dataclass(item)
