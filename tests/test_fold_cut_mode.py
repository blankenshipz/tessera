"""Fold-cut builder v2: a set with a ``mode`` and one or more connectors (pure derivation).

Synthetic placeholder symbol, dates and values only.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_fold_cut_builder import (
    MODULE,
    POLICY,
    SEALED,
    SEALED_AS_OF,
    SESSIONS,
    SUMMER,
    WINTER,
    _plain_lock,
    bar,
    body,
    cut_count,
    dry_run,
    execute,
    make_lock,
    make_world,
    propose,
    read,
    refusal,
    seed_rows,
)

from tessera_control import fold_cut_builder as builder
from tessera_control import plan_enforcement, research_split_checks
from tessera_control.research_data_api import DATA_CONFLICT_CODES, ProposeFoldCuts

PRICES, NEWS = "local.files", "test.keyed"
CONTRACT = {"cut_mode": "vintages", "cut_format": "segmented"}
# plan_digests computed by the builder as it was before v2 existed.
V1_PLAIN = "14b2b6252009ec7c431164d6e8090e55c90dba4ef2b154ee44603f13d2edcc73"
V1_FULL = "0bd4c83f9bc82c679a44be80ddad2376a6d149d2bdbe67209cdb48942487f609"
# Codes of the verifying read's checks, which refuse nothing.
READ_CHECKS = (
    "FOLD_CUT_LAST_KEY_MISSING",
    "FOLD_CUT_MANIFEST_MISMATCH",
    "FOLD_CUT_AVAILABILITY_MISMATCH",
)
FULL: dict[str, Any] = {
    "roles": ["train", "test", "pre_test", "sealed"],
    "pre_test_last": "2030-12-31",
    "fields": {"train": ["close"]},
    "entities": ["SYNA"],
    "recorded_by": "2033-01-01T00:00:00Z",
    "require_last_key": True,
    "last_key_fields": ["close"],
}


@pytest.fixture(scope="module")
def locks():
    return [_plain_lock("lock_b", WINTER), _plain_lock("lock_a", SUMMER)]


def request(**extra) -> dict[str, Any]:
    payload = {"roles": ["train", "test", "sealed"], "sealed_as_of": SEALED_AS_OF, **extra}
    if "connector_ids" not in payload:
        payload.setdefault("connector_id", PRICES)
    return payload


def derive(locks, payload, *, policy=POLICY, **facts):
    return builder.derive(
        connector_id=payload.get("connector_id"),
        module_id=MODULE,
        sessions=SESSIONS,
        sessions_pin="sessions",
        policy=policy,
        locks=locks,
        request=payload,
        **facts,
    )


def store(derived, payload) -> list[dict[str, Any]]:
    return [builder.stored_request(derived, cut, payload) for cut in derived["cuts"]]


def executed(stored, index=0, status="succeeded", **manifest) -> dict[str, Any]:
    result = None
    if status == "succeeded":
        keys = ("mode", "as_of", "event_bound", "event_floor")
        result = {
            "manifest": {**{key: stored.get(key) for key in keys}, **manifest},
            "available_at": stored["as_of"],
            "row_date_coverage": {"last": stored["fold_cut"]["last_key"]},
        }
    return {
        "id": f"dreq_{index}",
        "request": stored,
        "request_digest": "d" * 64,
        "status": status,
        "result": result,
        "created_at": "2033-01-01T00:00:00Z",
    }


def refused(locks, payload, **facts) -> str:
    with pytest.raises(builder.FoldCutRefused) as raised:
        derive(locks, payload, **facts)
    assert str(raised.value).startswith(raised.value.code + ": ")
    return raised.value.code


# -- v1 is unchanged -------------------------------------------------------------------------


@pytest.mark.parametrize(("extra", "digest"), [({}, V1_PLAIN), (FULL, V1_FULL)])
def test_v1_request_keeps_its_digest_names_and_stored_shape(locks, extra, digest):
    payload = request(**extra)
    derived = derive(locks, payload)
    assert derived["plan_digest"] == digest
    assert derive(locks, payload, data_contract=None) == derived
    assert set(derived) == {"plan_digest", "sessions_sha256", "cuts"}
    assert "train:lock_a" in [cut["name"] for cut in derived["cuts"]]
    for cut, stored in zip(derived["cuts"], store(derived, payload), strict=True):
        assert "connector_id" not in cut
        assert "mode" not in stored and "connector_ids" not in stored["fold_cut"]
        assert builder.cut_from_request(stored) == cut


def test_v1_set_reads_as_before(locks):
    derived = derive(locks, request())
    rows = [executed(stored, i) for i, stored in enumerate(store(derived, request()))]
    shown = builder.read_set(rows)
    assert set(shown) == {"plan_digest", "sessions_sha256", "cuts", "complete"}
    assert shown["complete"] is True
    assert [cut["name"] for cut in shown["cuts"]] == [cut["name"] for cut in derived["cuts"]]


# -- mode and the data contract --------------------------------------------------------------


def test_declared_contract_requires_a_mode(locks):
    assert refused(locks, request(), data_contract=CONTRACT) == "fold_cut_mode_required"
    several = request(connector_ids=[PRICES, NEWS])
    assert refused(locks, several, data_contract=CONTRACT) == "fold_cut_mode_required"
    derived = derive(locks, request(mode="vintages"), data_contract=CONTRACT)
    assert derived["mode"] == "vintages"


def test_latest_under_a_contract_needs_a_stored_reason(locks):
    code = "fold_cut_latest_reason_required"
    assert refused(locks, request(mode="latest"), data_contract=CONTRACT) == code
    blank = request(mode="latest", allow_latest_reason="  ")
    assert refused(locks, blank, data_contract=CONTRACT) == code
    payload = request(mode="latest", allow_latest_reason="synthetic comparison")
    derived = derive(locks, payload, data_contract=CONTRACT)
    for stored in store(derived, payload):
        assert stored["mode"] == "latest"
        assert stored["fold_cut"]["allow_latest_reason"] == "synthetic comparison"
    # Without a contract no reason is needed, and an unset one is not stored.
    plain = derive(locks, request(mode="latest"))
    assert plain["plan_digest"] != derived["plan_digest"]
    assert all(
        "allow_latest_reason" not in stored["fold_cut"]
        for stored in store(plain, request(mode="latest"))
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"mode": "newest"},
        {"mode": "vintages", "allow_latest_reason": "unused"},
        {"allow_latest_reason": "no mode"},
    ],
)
def test_bad_mode_or_stray_reason_is_refused(locks, extra):
    assert refused(locks, request(**extra)) == "fold_cut_mode_invalid"


def test_mode_moves_the_digest_and_is_stored(locks):
    vintages, latest = request(mode="vintages"), request(mode="latest")
    first, second = derive(locks, vintages), derive(locks, latest)
    assert len({V1_PLAIN, first["plan_digest"], second["plan_digest"]}) == 3
    assert {stored["mode"] for stored in store(first, vintages)} == {"vintages"}
    assert {stored["mode"] for stored in store(second, latest)} == {"latest"}
    assert first["cuts"][0]["name"] == f"train:lock_a@{PRICES}"
    assert first["cuts"][-1]["name"] == f"sealed@{PRICES}"


# -- connectors ------------------------------------------------------------------------------


def test_two_connectors_derive_the_same_cuts_each(locks):
    payload = request(
        mode="vintages",
        connector_ids=[NEWS, PRICES],
        fields={PRICES: {"train": ["close"]}, NEWS: {"train": ["count"], "test": ["count"]}},
    )
    derived = derive(locks, payload)
    names = [cut["name"] for cut in derived["cuts"]]
    assert names[:4] == [
        f"train:lock_a@{PRICES}",
        f"train:lock_a@{NEWS}",
        f"test:lock_a@{PRICES}",
        f"test:lock_a@{NEWS}",
    ]
    assert names[-2:] == [f"sealed@{PRICES}", f"sealed@{NEWS}"]
    stored = dict(zip(names, store(derived, payload), strict=True))
    prices, news = stored[names[0]], stored[names[1]]
    assert (prices["connector_id"], prices["fields"]) == (PRICES, ["close"])
    assert (news["connector_id"], news["fields"]) == (NEWS, ["count"])
    assert prices["as_of"] == news["as_of"] and prices["event_bound"] == news["event_bound"]
    assert "fields" not in stored[names[2]]  # prices names no test fields: every field
    for cut in derived["cuts"]:
        assert builder.cut_from_request(stored[cut["name"]]) == cut
    # The connectors' order does not matter, and naming one of them again changes nothing.
    same = {**payload, "connector_ids": [PRICES, NEWS], "connector_id": PRICES}
    assert derive(locks, same) == derived


def test_connector_ids_alone_is_v2_and_states_the_default_mode(locks):
    payload = request(connector_ids=[PRICES])
    derived = derive(locks, payload)
    assert derived["plan_digest"] != V1_PLAIN
    assert {stored["mode"] for stored in store(derived, payload)} == {"latest"}
    assert derived == derive(locks, request(mode="latest"))


@pytest.mark.parametrize(
    "extra",
    [
        {"connector_ids": []},
        {"connector_ids": PRICES},
        {"connector_ids": [PRICES, PRICES]},
        {"connector_ids": [f"vendor.c{i}" for i in range(9)]},
        {"connector_ids": [NEWS], "connector_id": PRICES},
        {"connector_ids": [PRICES], "fields": {"train": ["close"]}},
        {"connector_ids": [PRICES], "fields": {PRICES: ["close"]}},
        {"connector_id": None},
    ],
)
def test_bad_connectors_or_fields_are_refused(locks, extra):
    assert refused(locks, request(**extra)) == "fold_cut_connectors_invalid"


# -- test look-back and connector coverage ---------------------------------------------------


@pytest.mark.parametrize("tail", [30, None])
def test_lookback_sets_the_test_cuts_event_floor(tail):
    locks = [_plain_lock("lock_a", SUMMER, tail=tail), _plain_lock("lock_b", WINTER, tail=tail)]
    policy = {**POLICY, "test_input_tail_days": tail}
    payload = request(mode="vintages")
    without = derive(locks, payload, data_contract=CONTRACT, policy=policy)
    contract = {**CONTRACT, "test_lookback_sessions": 5}
    derived = derive(locks, payload, data_contract=contract, policy=policy)
    assert derived["plan_digest"] != without["plan_digest"]
    # Five sessions before the first test key: the embargoed and purged keys count too.
    floors = {"lock_a": "2031-06-09", "lock_b": "2031-12-08"}
    for cut, plain, stored in zip(
        derived["cuts"], without["cuts"], store(derived, payload), strict=True
    ):
        if cut["role"] == "test":
            assert plain["event_floor"] is None
            assert cut == {**plain, "event_floor": floors[cut["lock_id"]]}
            assert stored["event_floor"] == floors[cut["lock_id"]]
        else:
            assert cut == plain
        assert builder.cut_from_request(stored) == cut


def test_lookback_is_clamped_to_the_first_lock_key(locks):
    keys = SESSIONS[: SESSIONS.index(SUMMER[0])]

    def floor(lock, lookback):
        contract = {**CONTRACT, "test_lookback_sessions": lookback}
        payload = request(mode="vintages", roles=["test"])
        return derive([lock], payload, data_contract=contract)["cuts"][0]["event_floor"]

    summer = locks[1]
    assert floor(summer, len(keys) - 1) == SESSIONS[1]
    assert floor(summer, len(keys)) == SESSIONS[0]
    assert floor(summer, 10_000) == SESSIONS[0]
    # A fold that starts after the first pinned session is clamped to its own first key.
    members = {**summer["members"], "train": summer["members"]["train"][10:]}
    assert floor({**summer, "members": members}, 10_000) == SESSIONS[10]


def test_train_before_a_connectors_coverage_start_is_refused(locks):
    code = "fold_cut_before_coverage_start"
    first, second = SESSIONS[0], SESSIONS[1]
    one = request()
    assert refused(locks, one, coverage_starts={PRICES: second}) == code
    assert refused(locks, one, coverage_starts={PRICES: "soon"}) == code
    # On the first day, or with nothing declared, the set (and its v1 digest) is unchanged.
    for starts in ({PRICES: first}, {PRICES: None}, {}, None):
        assert derive(locks, one, coverage_starts=starts)["plan_digest"] == V1_PLAIN
    # Only train cuts are guarded.
    derive(locks, request(roles=["test"]), coverage_starts={PRICES: second})
    # Every connector of the set is checked, whichever is short.
    several = request(mode="vintages", connector_ids=[PRICES, NEWS])
    derive(locks, several, coverage_starts={PRICES: first, NEWS: first})
    for short, other in ((PRICES, NEWS), (NEWS, PRICES)):
        with pytest.raises(builder.FoldCutRefused, match=short) as raised:
            derive(locks, several, coverage_starts={short: second, other: first})
        assert raised.value.code == code


# -- the verifying read ----------------------------------------------------------------------


@pytest.fixture
def two(locks):
    payload = request(mode="vintages", connector_ids=[PRICES, NEWS])
    derived = derive(locks, payload)
    return derived, [executed(stored, i) for i, stored in enumerate(store(derived, payload))]


def test_two_connector_set_is_complete_when_every_cut_is_executed(two):
    derived, rows = two
    shown = builder.read_set(list(reversed(rows)))
    assert shown["complete"] is True and shown["missing"] == []
    assert [cut["name"] for cut in shown["cuts"]] == [cut["name"] for cut in derived["cuts"]]
    assert all(cut["request_count"] == 1 for cut in shown["cuts"])


@pytest.mark.parametrize("status", ["proposed", "failed", "rejected"])
def test_set_with_one_connector_cut_not_executed_is_not_complete(two, status):
    _, rows = two
    rows[1] = executed(rows[1]["request"], 1, status=status)
    shown = builder.read_set(rows)
    assert shown["complete"] is False and shown["missing"] == []
    assert shown["cuts"][1]["status"] == status


def test_set_with_one_connector_cut_absent_is_not_complete(two):
    derived, rows = two
    for index, cut in enumerate(derived["cuts"]):
        shown = builder.read_set(rows[:index] + rows[index + 1 :])
        assert shown["complete"] is False and shown["missing"] == [cut["name"]]


def test_manifest_with_another_mode_is_not_complete(two):
    _, rows = two
    rows[0] = executed(rows[0]["request"], 0, mode="latest")
    shown = builder.read_set(rows)
    assert shown["complete"] is False
    failed = [check["code"] for check in shown["cuts"][0]["checks"] if not check["ok"]]
    assert failed == ["fold_cut_manifest_mismatch"]


# -- the cut format ----------------------------------------------------------------------------


def test_inline_format_changes_nothing(locks):
    for extra in ({}, {"mode": "vintages"}):
        plain, inline = request(**extra), request(**extra, format="inline")
        assert derive(locks, inline) == derive(locks, plain)
        assert store(derive(locks, inline), inline) == store(derive(locks, plain), plain)
        assert not any("format" in stored for stored in store(derive(locks, plain), plain))
    assert derive(locks, request(format="inline"))["plan_digest"] == V1_PLAIN


@pytest.mark.parametrize("extra", [{}, {"mode": "vintages"}])
def test_segmented_format_is_stored_and_moves_the_digest(locks, extra):
    plain, payload = request(**extra), request(**extra, format="segmented")
    derived = derive(locks, payload)
    assert derived["plan_digest"] != derive(locks, plain)["plan_digest"]
    assert derived["cuts"] == derive(locks, plain)["cuts"]
    assert {stored["format"] for stored in store(derived, payload)} == {"segmented"}


def test_a_contracts_cut_format_is_the_default(locks):
    payload = request(mode="vintages")
    derived = derive(locks, payload, data_contract=CONTRACT)
    assert {stored["format"] for stored in store(derived, payload)} == {"segmented"}
    for body_, contract_ in (
        (payload, CONTRACT | {"cut_format": "inline"}),
        (payload | {"format": "inline"}, CONTRACT),
    ):
        derived = derive(locks, body_, data_contract=contract_)
        assert not any("format" in stored for stored in store(derived, body_))


# -- the store and the route -------------------------------------------------------------------


@pytest.fixture
def api_world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


@pytest.fixture
def contract(monkeypatch):
    """The locked plan declares ``CONTRACT``. Core still refuses to build cuts for such a plan
    (``plan_enforcement``), so that check is lifted here."""
    declared = research_split_checks.declared_split_policy
    monkeypatch.setattr(
        research_split_checks,
        "declared_split_policy",
        lambda *args: declared(*args) | {"data_contract": CONTRACT},
    )
    monkeypatch.setattr(plan_enforcement, "plan_enforcement_problem", lambda *_a, **_k: None)


def both(locks, **extra) -> dict[str, Any]:
    payload = body(locks, connector_ids=[NEWS, PRICES], mode="vintages", **extra)
    del payload["connector_id"]
    return payload


def test_v1_body_dumps_as_before():
    dumped = ProposeFoldCuts(**body(["lock_a"])).model_dump(mode="json", exclude_none=True)
    assert dumped == body(["lock_a"]) | {"fields": {}, "require_last_key": False}
    fields = {"train": ["close"]}
    dumped = ProposeFoldCuts(**body(["lock_a"], fields=fields))
    assert dumped.model_dump(mode="json", exclude_none=True)["fields"] == fields


def test_v1_responses_have_no_v2_keys(api_world):
    made = propose(api_world, body([make_lock(api_world, WINTER)])).json()
    found = read(api_world, made["plan_digest"]).json()
    assert "missing" not in found
    assert not any("connector_id" in cut for cut in [*made["cuts"], *found["cuts"]])
    assert not any("mode" in row["request"] for row in made["requests"])


def test_two_connector_set_is_proposed_and_read_through_the_api(api_world):
    payload = both([make_lock(api_world, WINTER)], fields={PRICES: {"train": ["close"]}})
    planned = dry_run(api_world, payload).json()
    made = propose(api_world, payload)
    assert made.status_code == 201, made.text
    made = made.json()
    assert made["cuts"] == planned["cuts"] and made["plan_digest"] == planned["plan_digest"]
    assert len(made["requests"]) == cut_count(api_world) == 6
    for cut, row in zip(made["cuts"], made["requests"], strict=True):
        assert row["connector_id"] == row["request"]["connector_id"] == cut["connector_id"]
        assert row["request"]["mode"] == "vintages"
        filtered = (cut["connector_id"], cut["role"]) == (PRICES, "train")
        assert row["request"].get("fields") == (["close"] if filtered else None)
    found = read(api_world, made["plan_digest"]).json()
    assert [cut["name"] for cut in found["cuts"]] == [cut["name"] for cut in made["cuts"]]
    assert found["missing"] == [] and found["complete"] is False


def test_segmented_set_is_proposed_executed_and_read_through_the_api(api_world):
    seed_rows(api_world, [bar(day) for day in SESSIONS])
    payload = body(
        [make_lock(api_world, WINTER)],
        mode="vintages",
        format="segmented",
        require_last_key=True,
        last_key_fields=["close"],
    )
    made = propose(api_world, payload)
    assert made.status_code == 201, made.text
    made = made.json()
    for index, row in enumerate(made["requests"]):
        assert row["request"]["format"] == "segmented"
        done = execute(api_world, row, f"run-{index}")
        assert done["result"]["manifest"]["version"] == "tessera-dated-rows-v2"
        # Dated from the segments, as an inline cut is dated from its rows file.
        assert (
            done["result"]["field_last_dates"]["close"]
            == (done["result"]["manifest"]["row_date_coverage"]["last"][:10])
        )
    found = read(api_world, made["plan_digest"]).json()
    # Every cut executed; the last-key check is the same one an inline set gets.
    assert found["missing"] == []
    assert all(cut["status"] == "succeeded" for cut in found["cuts"])
    assert all(
        cut["last_key_covered"] == (cut["row_date_coverage"]["last"][:10] >= cut["last_key"])
        for cut in found["cuts"]
    )


def test_every_connector_is_checked(api_world, monkeypatch):
    from tessera_control import sealed_windows

    lock = make_lock(api_world, WINTER)
    unknown = both([lock]) | {"connector_ids": [PRICES, "vendor.nope"]}
    assert refusal(dry_run(api_world, unknown)) == "connector_unknown"
    outside = body([lock], connector_id="vendor.nope", connector_ids=[PRICES], mode="vintages")
    assert refusal(dry_run(api_world, outside)) == "fold_cut_connectors_invalid"

    window = sealed_windows.SealedWindow
    names = {field: "x" for field in window.__dataclass_fields__}
    sealed = window(**names | {"connector_id": NEWS, "start": SEALED[0], "end": SEALED[1]})
    monkeypatch.setattr(sealed_windows, "read_windows", lambda connection: [sealed])
    assert refusal(propose(api_world, both([lock]))) == "sealed_window_refused"
    assert cut_count(api_world) == 0
    only_prices = body([lock], connector_ids=[PRICES], mode="vintages")
    assert propose(api_world, only_prices).status_code == 201


def test_the_plans_contract_reaches_the_builder(api_world, contract):
    lock = make_lock(api_world, WINTER)
    assert refusal(dry_run(api_world, body([lock]))) == "fold_cut_mode_required"
    latest = body([lock], mode="latest")
    assert refusal(dry_run(api_world, latest)) == "fold_cut_latest_reason_required"
    made = propose(api_world, latest | {"allow_latest_reason": "no vintages exist"}).json()
    assert {row["request"]["fold_cut"]["allow_latest_reason"] for row in made["requests"]} == {
        "no vintages exist"
    }
    assert dry_run(api_world, body([lock], mode="vintages")).status_code == 200


def test_a_connectors_coverage_start_reaches_the_builder(api_world, monkeypatch):
    from test_research_data_api import KeyedConnector

    lock = make_lock(api_world, WINTER)
    monkeypatch.setattr(KeyedConnector, "coverage_start", "2031-06-02", raising=False)
    refused = dry_run(api_world, both([lock]))
    assert refusal(refused) == "fold_cut_before_coverage_start"
    assert NEWS in refused.json()["detail"]
    assert dry_run(api_world, body([lock])).status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"connector_id": None},
        {"connector_ids": []},
        {"connector_ids": [PRICES, PRICES]},
        {"connector_ids": [f"tests.c{n}" for n in range(9)]},
        {"mode": "newest"},
        {"fields": {PRICES: {"train": ["close"]}}},
        {"connector_ids": [PRICES], "fields": {"train": ["close"]}},
        {"connector_ids": [PRICES], "fields": {PRICES: {"pre_test": ["close"]}}},
    ],
)
def test_a_malformed_v2_body_is_422(api_world, change):
    assert refusal(dry_run(api_world, body(["lock_a"], **change)), 422) == "invalid_request"


def test_v2_codes_are_documented():
    codes = {
        value
        for name, value in vars(builder).items()
        if name.startswith("FOLD_CUT_") and name not in READ_CHECKS
    }
    assert codes <= set(DATA_CONFLICT_CODES)
