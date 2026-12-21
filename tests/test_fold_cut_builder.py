"""The public fold-cut builder (ADR 0342): every cut of a walk-forward plan, derived.

A synthetic module declares a purged walk-forward plan (its ``split_policy`` hook), pins a
session list (its ``gate_pinned_inputs`` hook) and binds a locked plan; the owner records
fold locks over a synthetic weekday calendar. The synthetic connector's daily close is
stamped the next day at 01:00Z in winter months and 00:00Z otherwise, so a training cut at a
December training end lacks its last session's bar while a June one holds it.

Synthetic placeholder symbol, dates and values only.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import test_research_data_api as api

from tessera_control import fold_cut_builder as builder
from tessera_control import research_data_commands
from tessera_control.dated_rows import CUT_MANIFEST, CUT_ROWS, DatedRowLog, NewObservation
from tessera_control.split_policy import purged_walk_forward
from tessera_control.store import canonical_digest

MODULE = "synthetic.folds"
PAYLOAD = "c" * 64
SYMBOL = "SYNA"


def weekdays(start: str, end: str) -> list[str]:
    day, last, out = date.fromisoformat(start), date.fromisoformat(end), []
    while day <= last:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


SESSIONS = weekdays("2030-12-02", "2032-01-30")
WINTER = ("2031-12-15", "2031-12-31")  # train ends 2031-12-11; embargo 2031-12-12, 2032-01-01
SUMMER = ("2031-06-16", "2031-06-30")  # train ends 2031-06-12; embargo 2031-06-13, 2031-07-01
SEALED = ("2032-01-19", "2032-01-30")
SEALED_AS_OF = "2032-01-31T00:00:00Z"


# -- the synthetic plan --------------------------------------------------------------------


class Plan:
    """The module's locked plan as its hooks declare it; tests edit it in place."""

    def __init__(self, monkeypatch, **values: Any) -> None:
        import tessera_control.research_experiments as research_experiments
        import tessera_control.research_module_state as research_module_state
        import tessera_control.research_modules as research_modules

        self.tail: int | str | None = 30
        self.horizon = 1
        self.embargo = 1
        self.sealed = SEALED
        self.snapshot: dict[str, str] | None = None
        self.pins: dict[str, str] = {"sessions": builder.sessions_sha256(SESSIONS)}
        self.broken = False
        self.test_dates: list[str] = []
        self.__dict__.update(values)

        def split_policy(config, resolve):
            if self.broken:
                raise RuntimeError("the locked plan cannot be read")
            policy: dict[str, Any] = {
                "kind": "purged_walk_forward",
                "embargo_sessions": self.embargo,
                "label_horizon_sessions": self.horizon,
                "holdout": {"start": self.sealed[0], "end": self.sealed[1]},
                "test_years": [2031],
                "start": SESSIONS[0],
                "end": self.sealed[1],
            }
            if self.snapshot is not None:
                policy["holdout"]["snapshot"] = self.snapshot
            if self.tail is not None:
                policy["test_input_tail_days"] = str(self.tail)
            return policy

        target = SimpleNamespace(
            split_policy=split_policy, gate_pinned_inputs=lambda config, resolve: dict(self.pins)
        )
        monkeypatch.setattr(
            research_modules, "get_module", lambda module_id: SimpleNamespace(target=target)
        )
        monkeypatch.setattr(
            research_module_state,
            "enabled_rows",
            lambda connection: [{"module_id": MODULE, "enabled": True, "config": {}}],
        )
        monkeypatch.setattr(
            research_module_state,
            "get_state",
            lambda connection, module_id: {
                "config": {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}
            },
        )
        monkeypatch.setattr(
            research_experiments,
            "check_experiment_binding",
            lambda connection, experiment_id, digest: {
                "content_json": json.dumps({"dates": {"test_dates": self.test_dates}})
            },
        )


def fold_partitions(window, *, tail=30, sealed_keys=SEALED, embargo=1, horizon=1):
    fold = purged_walk_forward(
        SESSIONS,
        test_start=window[0],
        test_end=window[1],
        embargo_sessions=embargo,
        label_horizon=horizon,
        test_input_tail_days=tail or 0,
    )
    parts = {name: list(part.keys) for name, part in fold.partitions().items()}
    parts["holdout"] = [day for day in SESSIONS if sealed_keys[0] <= day <= sealed_keys[1]]
    return parts


# -- the API world ---------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


def make_world(tmp_path, monkeypatch):
    """The data API with the synthetic plan, a proposer and a reader (both experiments:read)."""
    monkeypatch.setitem(research_data_commands.BUILTIN_CONNECTORS, "test.keyed", api.KeyedConnector)
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: ())
    env, client, owner = api._world(tmp_path)
    plan = Plan(monkeypatch)
    proposer = api._agent(env, ["data:read", "data:propose", "experiments:read"], "proposer")
    reader = api._agent(env, ["data:read", "experiments:read"], "reader")
    return SimpleNamespace(
        env=env, client=client, owner=owner, plan=plan, proposer=proposer, reader=reader
    )


def make_lock(world, window, *, name=None, project_id=None, **kwargs) -> str:
    parts = fold_partitions(window, **kwargs)
    project = project_id or world.env.project["id"]
    response = api._post(
        world.client,
        f"/projects/{project}/split-locks",
        {
            "name": name or f"fold {window[0]}",
            "partitions": {k: {"keys": v} for k, v in parts.items()},
        },
        world.owner,
        "lock-" + (name or window[0]) + project,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def winter_month(day: str) -> bool:
    return int(day[5:7]) in (1, 2, 3, 11, 12)


def bar(day: str, field: str = "close", value: float = 10.0) -> NewObservation:
    known = date.fromisoformat(day) + timedelta(days=1)
    stamp = "01:00:00" if winter_month(day) else "00:00:00"
    return NewObservation(
        entity=SYMBOL,
        field=field,
        event_time=f"{day}T21:00:00Z",
        known_at=f"{known.isoformat()}T{stamp}Z",
        source="local.files",
        payload_sha256=PAYLOAD,
        value=value,
    )


def seed_rows(world, observations) -> None:
    log = world.client.app.state.research_data.storage().log("local.files")
    log.append(list(observations), recorded_at="2033-01-01T00:00:00Z")


def body(locks, **extra) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "connector_id": "local.files",
        "module_id": MODULE,
        "split_lock_ids": locks,
        "sessions": SESSIONS,
        "sessions_pin": "sessions",
        "roles": ["train", "test", "sealed"],
        "sealed_as_of": SEALED_AS_OF,
    }
    payload.update(extra)
    if "sealed" not in payload["roles"]:
        payload.pop("sealed_as_of", None)
    return payload


def propose(world, payload, key="fold-1", headers=None):
    return api._post(world.client, "/data/fold-cuts", payload, headers or world.proposer, key)


def dry_run(world, payload, headers=None):
    return world.client.post("/data/fold-cuts/plan", headers=headers or world.reader, json=payload)


def read(world, plan_digest, headers=None):
    return world.client.get(f"/data/fold-cuts/{plan_digest}", headers=headers or world.reader)


def execute(world, request, key):
    path = f"/data/cuts/{request['id']}/execute"
    done = api._decide(world.client, path, request, world.owner, key).json()
    assert done["status"] == "succeeded", done
    return done


def by_name(payload) -> dict[str, dict[str, Any]]:
    return {cut["name"]: cut for cut in payload["cuts"]}


def request_for(payload, name) -> dict[str, Any]:
    index = [cut["name"] for cut in payload["cuts"]].index(name)
    return payload["requests"][index]


def refusal(response, status=409):
    assert response.status_code == status, response.text
    return response.json()["code"]


def cut_count(world) -> int:
    return world.env.query("SELECT count(*) AS n FROM research_data_requests WHERE kind='cut'")[0][
        "n"
    ]


def audit_count(world) -> int:
    return world.env.query(
        "SELECT count(*) AS n FROM operator_audit_events"
        " WHERE event_type='research_data.cut_proposed'"
    )[0]["n"]


# -- pure derivation -------------------------------------------------------------------------


def _plain_lock(lock_id, window, **kwargs):
    from tessera_control.split_policy import lock_policy_record

    members = fold_partitions(window, **kwargs)
    return {
        "lock_id": lock_id,
        "membership_digest": canonical_digest({"lock": lock_id, "members": members}),
        "members": members,
        "record": lock_policy_record(members),
    }


POLICY = {
    "holdout_window": SEALED,
    "label_horizon_sessions": 1,
    "first_test_day": "2031-01-01",
    "test_input_tail_days": 30,
}


def _derive(locks, **request):
    payload = {"connector_id": "local.files", "roles": ["train", "test", "sealed"]}
    payload["sealed_as_of"] = SEALED_AS_OF
    payload.update(request)
    return builder.derive(
        connector_id="local.files",
        module_id=MODULE,
        sessions=SESSIONS,
        sessions_pin="sessions",
        policy=POLICY,
        locks=locks,
        request=payload,
    )


def test_plan_is_pure_and_digest_stable():
    winter, summer = _plain_lock("lock_b", WINTER), _plain_lock("lock_a", SUMMER)
    first = _derive([winter, summer])
    again = _derive([summer, winter])
    assert first == again  # the caller's lock order does not matter; folds sort by test start
    assert [cut["name"] for cut in first["cuts"]] == [
        "train:lock_a",
        "test:lock_a",
        "train:lock_b",
        "test:lock_b",
        "sealed",
    ]
    cuts = by_name(first)
    assert cuts["train:lock_b"] == {
        "name": "train:lock_b",
        "role": "train",
        "lock_id": "lock_b",
        "as_of": "2031-12-12T00:00:00Z",
        "event_bound": "2031-12-11",
        "event_floor": None,
        "ceiling": "2031-12-12T00:00:00Z",
        "declared_test_input": False,
        "clamped_by_sealed_window": False,
        "last_key": "2031-12-11",
    }
    # The test cut: test end (2032-01-01) plus the 30-day tail; bound at the label limit.
    assert cuts["test:lock_b"]["as_of"] == "2032-01-31T00:00:00Z"
    assert cuts["test:lock_b"]["event_bound"] == "2032-01-01"
    assert cuts["sealed"]["event_floor"] == SEALED[0] and cuts["sealed"]["ceiling"] is None
    assert first["sessions_sha256"] == builder.sessions_sha256(SESSIONS)
    # The digest is the canonical digest, and moves with any fact or request it binds.
    assert builder.plan_digest_of({"a": [1, "b"]}) == canonical_digest({"a": [1, "b"]})
    assert (
        _derive([winter, summer], recorded_by="2033-01-01T00:00:00Z")["plan_digest"]
        != (first["plan_digest"])
    )
    assert _derive([winter])["plan_digest"] != first["plan_digest"]


def test_sessions_canonical_bytes_are_compact_json_and_newline():
    days = ["2031-01-02", "2031-01-03"]
    assert builder.sessions_canonical_bytes(days) == b'["2031-01-02","2031-01-03"]\n'
    import hashlib

    assert (
        builder.sessions_sha256(days)
        == hashlib.sha256(b'["2031-01-02","2031-01-03"]\n').hexdigest()
    )


def test_builder_test_cut_is_admitted_by_check_spec_availability(tmp_path, monkeypatch):
    """The builder's test cut, written from a synthetic log, against the real admission."""
    from campaign_fixture import Env
    from test_availability_inputs import _db, _test_input_spec

    from tessera_control.availability import check_spec_availability
    from tessera_control.dated_rows import write_cut

    Plan(monkeypatch)
    lock = _plain_lock("lock_fold1", WINTER)
    test_cut = by_name(_derive([lock], roles=["test"]))["test:lock_fold1"]
    log = DatedRowLog(tmp_path / "rows.jsonl")
    log.append(
        [bar(day) for day in SESSIONS if "2031-12-01" <= day <= "2032-01-30"],
        recorded_at="2033-01-01T00:00:00Z",
    )
    write_cut(log, tmp_path / "cut", as_of=test_cut["as_of"], event_bound=test_cut["event_bound"])
    files = {name: (tmp_path / "cut" / name).read_bytes() for name in (CUT_MANIFEST, CUT_ROWS)}
    (tmp_path / "env").mkdir()
    env = Env(tmp_path / "env")
    spec = _test_input_spec(env).model_copy(
        update={"as_of": "2032-02-01T00:00:00Z", "module_id": MODULE}
    )
    check_spec_availability(_cut_db(env, _db, lock, files), spec)
    days = {json.loads(line)["event_time"][:10] for line in files[CUT_ROWS].splitlines()}
    assert "2031-12-31" in days and max(days) == test_cut["event_bound"]


def _cut_db(env, make_db, lock, files):
    partitions = {name: {"keys": keys} for name, keys in lock["members"].items()}
    connection = make_db(env, locks=[("lock_fold1", json.dumps(partitions))])
    connection.executemany(
        "INSERT INTO snapshot_files VALUES ('snap_test_cut', ?, ?)", list(files.items())
    )
    connection.execute("CREATE TABLE IF NOT EXISTS source_snapshots (id, manifest_json)")
    entries = [{"relative_path": path} for path in files]
    connection.execute(
        "INSERT INTO source_snapshots VALUES ('snap_test_cut', ?)",
        (json.dumps({"entries": entries}),),
    )
    return connection


# -- the API ---------------------------------------------------------------------------------


def test_no_request_field_sets_as_of(world):
    lock = make_lock(world, WINTER)
    for name, value in (
        ("as_of", "2031-12-31T00:00:00Z"),
        ("event_bound", "2031-12-31"),
        ("event_floor", "2031-12-01"),
        ("mode", "vintages"),
        ("kind", "as_of_cut"),
    ):
        response = propose(world, body([lock]) | {name: value}, key=f"k-{name}")
        assert refusal(response, 422) == "invalid_request", name
    assert cut_count(world) == 0


def test_test_cut_with_tail_holds_december_bar_and_is_admitted(world, tmp_path):
    lock = make_lock(world, WINTER)
    seed_rows(world, [bar(day) for day in SESSIONS if "2031-12-01" <= day <= "2032-01-30"])
    proposed = propose(world, body([lock], roles=["train", "test"]))
    assert proposed.status_code == 201, proposed.text
    payload = proposed.json()
    test_cut = by_name(payload)[f"test:{lock}"]
    assert (test_cut["as_of"], test_cut["event_bound"]) == ("2032-01-31T00:00:00Z", "2032-01-01")
    assert test_cut["declared_test_input"] is True
    request = request_for(payload, f"test:{lock}")
    assert request["request"]["fold_cut"]["plan_digest"] == payload["plan_digest"]
    executed = execute(world, request, "x-test")
    rows = world.client.get(f"/data/cuts/{request['id']}/export", headers=world.reader).json()
    content = {item["relative_path"]: item["content"].encode() for item in rows["files"]}
    days = {json.loads(line)["event_time"][:10] for line in content[CUT_ROWS].splitlines()}
    assert "2031-12-31" in days and "2032-01-02" not in days  # the December bar, nothing later
    assert executed["result"]["available_at"] == test_cut["as_of"]
    shown = by_name(read(world, payload["plan_digest"]).json())[f"test:{lock}"]
    assert shown["last_key_covered"] is True and all(check["ok"] for check in shown["checks"])
    # The real admission path accepts the executed cut as the fold's declared test input.
    from test_availability_inputs import _db, _test_input_spec

    from tessera_control.availability import check_spec_availability
    from tessera_control.split_policy import lock_policy_record

    members = fold_partitions(WINTER)
    plain = {"members": members, "record": lock_policy_record(members)}
    spec = _test_input_spec(world.env).model_copy(
        update={"as_of": "2032-02-01T00:00:00Z", "module_id": MODULE}
    )
    check_spec_availability(_cut_db(world.env, _db, plain, content), spec)


def test_train_cut_december_reports_last_key_not_covered(world):
    lock = make_lock(world, WINTER)
    seed_rows(world, [bar(day) for day in SESSIONS if "2031-12-01" <= day <= "2031-12-12"])
    payload = propose(world, body([lock], roles=["train"], require_last_key=True)).json()
    train = by_name(payload)[f"train:{lock}"]
    assert (train["as_of"], train["event_bound"]) == ("2031-12-12T00:00:00Z", "2031-12-11")
    before = by_name(read(world, payload["plan_digest"]).json())[f"train:{lock}"]
    assert before["status"] == "proposed" and before["last_key_covered"] is False
    assert before["checks"] == []
    execute(world, request_for(payload, f"train:{lock}"), "x-train")
    shown = read(world, payload["plan_digest"]).json()
    cut = by_name(shown)[f"train:{lock}"]
    # The 2031-12-11 bar is stamped 2031-12-12T01:00Z, an hour after the training end.
    assert cut["row_date_coverage"]["last"] == "2031-12-10T21:00:00Z"
    assert cut["last_key_covered"] is False
    checks = {check["code"]: check["ok"] for check in cut["checks"]}
    assert checks == {
        "fold_cut_manifest_mismatch": True,
        "fold_cut_availability_mismatch": True,
        "fold_cut_last_key_missing": False,
    }
    assert shown["complete"] is False


def test_june_train_cut_is_covered(world):
    lock = make_lock(world, SUMMER)
    seed_rows(world, [bar(day) for day in SESSIONS if "2031-06-01" <= day <= "2031-06-13"])
    payload = propose(world, body([lock], roles=["train"])).json()
    execute(world, request_for(payload, f"train:{lock}"), "x-train")
    shown = read(world, payload["plan_digest"]).json()
    cut = by_name(shown)[f"train:{lock}"]
    assert cut["row_date_coverage"]["last"] == "2031-06-12T21:00:00Z"
    assert cut["last_key_covered"] is True and shown["complete"] is True


def test_require_last_key_fails_the_read_check(world):
    winter, summer = make_lock(world, WINTER), make_lock(world, SUMMER)
    seed_rows(world, [bar(day) for day in SESSIONS if "2031-06-01" <= day <= "2031-12-12"])
    payload = propose(world, body([winter, summer], roles=["train"], require_last_key=True)).json()
    for name in (f"train:{winter}", f"train:{summer}"):
        execute(world, request_for(payload, name), "x-" + name)
    shown = read(world, payload["plan_digest"]).json()
    missing = {
        cut["name"]: next(
            c["ok"] for c in cut["checks"] if c["code"] == "fold_cut_last_key_missing"
        )
        for cut in shown["cuts"]
    }
    assert missing == {f"train:{winter}": False, f"train:{summer}": True}
    assert shown["complete"] is False


def test_last_key_fields_catch_a_sparse_field_covering_the_day(world):
    lock = make_lock(world, SUMMER)
    closes = [bar(day) for day in SESSIONS if "2031-06-01" <= day <= "2031-06-11"]
    seed_rows(world, [*closes, bar("2031-06-12", field="dividend", value=0.1)])
    plain = propose(world, body([lock], roles=["train"]), key="plain").json()
    strict = propose(
        world, body([lock], roles=["train"], last_key_fields=["close"]), key="strict"
    ).json()
    assert plain["plan_digest"] != strict["plan_digest"]
    for payload, key in ((plain, "x-plain"), (strict, "x-strict")):
        executed = execute(world, request_for(payload, f"train:{lock}"), key)
        assert executed["result"]["field_last_dates"] == {
            "close": "2031-06-11",
            "dividend": "2031-06-12",
        }
    # The cut-level coverage reaches the last key through the dividend row alone.
    assert by_name(read(world, plain["plan_digest"]).json())[f"train:{lock}"]["last_key_covered"]
    cut = by_name(read(world, strict["plan_digest"]).json())[f"train:{lock}"]
    assert cut["last_key_covered"] is False


def test_last_fold_bound_is_clamped_before_sealed_start(world):
    # The sealed window starts on the fold's embargo session, so the label limit reaches it.
    world.plan.sealed = ("2032-01-01", "2032-01-30")
    lock = make_lock(world, WINTER, sealed_keys=("2032-01-05", "2032-01-30"))
    response = dry_run(world, body([lock], roles=["test"]))
    assert response.status_code == 200, response.text
    cut = by_name(response.json())[f"test:{lock}"]
    assert cut["event_bound"] == "2031-12-31" and cut["last_key"] == "2031-12-31"
    assert cut["clamped_by_sealed_window"] is True
    assert response.json()["requests"] is None
    # Proposed, executed and passed to the real admission, the clamped cut is admitted.
    seed_rows(world, [bar(day) for day in SESSIONS if "2031-12-01" <= day <= "2032-01-30"])
    payload = propose(world, body([lock], roles=["test"]), key="clamped").json()
    request = request_for(payload, f"test:{lock}")
    assert request["request"]["fold_cut"]["clamped_by_sealed_window"] is True
    execute(world, request, "x-clamped")
    rows = world.client.get(f"/data/cuts/{request['id']}/export", headers=world.reader).json()
    content = {item["relative_path"]: item["content"].encode() for item in rows["files"]}
    days = {json.loads(line)["event_time"][:10] for line in content[CUT_ROWS].splitlines()}
    assert max(days) == "2031-12-31"
    from test_availability_inputs import _db, _test_input_spec

    from tessera_control.availability import check_spec_availability
    from tessera_control.split_policy import lock_policy_record

    members = fold_partitions(WINTER, sealed_keys=("2032-01-05", "2032-01-30"))
    plain = {"members": members, "record": lock_policy_record(members)}
    spec = _test_input_spec(world.env).model_copy(
        update={"as_of": "2032-02-01T00:00:00Z", "module_id": MODULE}
    )
    check_spec_availability(_cut_db(world.env, _db, plain, content), spec)


def test_sealed_cut_holds_only_window_rows(world):
    lock = make_lock(world, WINTER)
    after_end = NewObservation(
        entity=SYMBOL,
        field="close",
        event_time="2032-01-31T12:00:00Z",
        known_at="2032-01-31T13:00:00Z",
        source="local.files",
        payload_sha256=PAYLOAD,
        value=11.0,
    )
    seed_rows(
        world,
        [*(bar(day) for day in SESSIONS if "2032-01-05" <= day <= "2032-01-30"), after_end],
    )
    # A row dated after the sealed end, known before sealed_as_of, is still excluded.
    # The last window bar is stamped 2032-01-31T01:00Z (winter), so wait past it.
    late = "2032-02-02T00:00:00Z"
    payload = propose(world, body([lock], roles=["sealed"], sealed_as_of=late)).json()
    sealed = by_name(payload)["sealed"]
    assert (sealed["as_of"], sealed["event_floor"], sealed["event_bound"]) == (
        late,
        SEALED[0],
        SEALED[1],
    )
    assert sealed["lock_id"] is None and sealed["ceiling"] is None
    request = request_for(payload, "sealed")
    assert request["request"]["event_floor"] == SEALED[0]
    executed = execute(world, request, "x-sealed")
    assert executed["result"]["event_floor"] == SEALED[0]
    assert executed["result"]["manifest"]["event_floor"] == SEALED[0]
    coverage = executed["result"]["row_date_coverage"]
    assert coverage["first"] == "2032-01-19T21:00:00Z"
    assert coverage["last"] == "2032-01-30T21:00:00Z"
    shown = by_name(read(world, payload["plan_digest"]).json())["sealed"]
    assert all(check["ok"] for check in shown["checks"]) and shown["last_key_covered"] is True


def test_sessions_digest_must_match_plan_pin(world):
    lock = make_lock(world, WINTER)
    world.plan.pins = {"sessions": "0" * 64}
    assert refusal(propose(world, body([lock]))) == "fold_cut_sessions_unpinned"
    world.plan.pins = {"calendar": builder.sessions_sha256(SESSIONS)}
    assert refusal(propose(world, body([lock]), key="k2")) == "fold_cut_sessions_unpinned"
    world.plan.pins = {"sessions": builder.sessions_sha256(SESSIONS)}
    # A session list missing a lock key, re-pinned, is a mismatch, not a silent derivation.
    short = [day for day in SESSIONS if day != "2031-12-17"]
    world.plan.pins = {"sessions": builder.sessions_sha256(short)}
    response = propose(world, body([lock], sessions=short), key="k3")
    assert refusal(response) == "fold_cut_sessions_mismatch"
    assert cut_count(world) == 0


def test_all_or_nothing_insert(world, monkeypatch):
    winter, summer = make_lock(world, WINTER), make_lock(world, SUMMER)
    original = research_data_commands.ResearchDataStore._insert
    calls = {"n": 0}

    def failing(self, connection, live, kind, stored):
        calls["n"] += 1
        if calls["n"] == 3:
            from tessera_control.store import Conflict

            raise Conflict("storage_unavailable: synthetic failure on the third row")
        return original(self, connection, live, kind, stored)

    monkeypatch.setattr(research_data_commands.ResearchDataStore, "_insert", failing)
    assert refusal(propose(world, body([winter, summer]))) == "storage_unavailable"
    assert calls["n"] == 3 and cut_count(world) == 0
    assert audit_count(world) == 0  # the first two inserts' audit rows rolled back too
    monkeypatch.setattr(research_data_commands.ResearchDataStore, "_insert", original)
    proposed = propose(world, body([winter, summer]), key="fold-2")
    assert proposed.status_code == 201, proposed.text
    assert cut_count(world) == 5 == len(proposed.json()["requests"])
    assert audit_count(world) == 5


def test_reader_gets_403_before_409(world):
    unknown = body(["split_lock_missing"], connector_id="vendor.nope")
    assert refusal(propose(world, unknown, headers=world.reader), 403) == "forbidden"
    lock = make_lock(world, WINTER)
    assert refusal(propose(world, body([lock], connector_id="vendor.nope"))) == (
        "connector_unknown"
    )


def test_reader_gets_403_before_422(world):
    invalid = {"connector_id": "local.files", "as_of": "2031-12-31T00:00:00Z"}
    assert refusal(propose(world, invalid, headers=world.reader), 403) == "forbidden"
    assert refusal(propose(world, invalid), 422) == "invalid_request"
    data_only = api._agent(world.env, ["data:read"], "data-only")
    assert refusal(dry_run(world, invalid, headers=data_only), 403) == "forbidden"
    assert refusal(dry_run(world, invalid), 422) == "invalid_request"


def test_unknown_or_foreign_lock_is_404_before_409(world):
    lock = make_lock(world, WINTER)
    missing = body([lock, "split_lock_" + "0" * 32], connector_id="vendor.nope")
    assert refusal(propose(world, missing), 404) == "not_found"
    other = api._post(world.client, "/projects", {"name": "second"}, world.owner, "p2").json()
    foreign = make_lock(world, SUMMER, project_id=other["id"])
    assert refusal(dry_run(world, body([lock, foreign])), 404) == "not_found"
    # The owner sees both projects' locks; a set spanning projects is not one plan's folds.
    response = dry_run(world, body([lock, foreign]), headers=world.owner)
    assert refusal(response) == "fold_cut_lock_not_policy_fold"


def test_agent_without_experiments_read_is_403(world):
    lock = make_lock(world, WINTER)
    no_plan = api._agent(world.env, ["data:read", "data:propose"], "no-plan")
    assert refusal(propose(world, body([lock]), headers=no_plan), 403) == "forbidden"
    assert refusal(dry_run(world, body([lock]), headers=no_plan), 403) == "forbidden"
    payload = propose(world, body([lock])).json()
    # The read lists stored requests only; data:read is enough.
    assert read(world, payload["plan_digest"], headers=no_plan).status_code == 200


def test_plan_digest_survives_a_relock_that_changes_only_the_snapshot_pin(world):
    lock = make_lock(world, WINTER)
    first = dry_run(world, body([lock])).json()["plan_digest"]
    world.plan.snapshot = {"snapshot_id": "snap_sealed", "digest": "d" * 64}
    assert dry_run(world, body([lock])).json()["plan_digest"] == first
    assert dry_run(world, body([lock], sessions_pin="calendar")).status_code == 409
    world.plan.pins["calendar"] = world.plan.pins["sessions"]
    moved = dry_run(world, body([lock], sessions_pin="calendar")).json()["plan_digest"]
    assert moved != first


def test_lock_tail_that_differs_from_the_plan_is_refused(world):
    lock = make_lock(world, WINTER, tail=30)
    world.plan.tail = 20
    assert refusal(dry_run(world, body([lock]))) == "fold_cut_lock_not_policy_fold"
    world.plan.tail = None
    assert refusal(dry_run(world, body([lock]))) == "fold_cut_lock_not_policy_fold"
    untailed = make_lock(world, SUMMER, tail=0)
    world.plan.tail = 30
    assert refusal(dry_run(world, body([untailed]))) == "fold_cut_lock_not_policy_fold"
    world.plan.tail = None
    cut = by_name(dry_run(world, body([untailed])).json())[f"test:{untailed}"]
    assert (cut["as_of"], cut["event_bound"]) == ("2031-07-01T00:00:00Z", "2031-06-30")


def test_unreadable_tail_refuses_the_set(world):
    lock = make_lock(world, WINTER)
    for tail in ("thirty", "-5", 121):
        world.plan.tail = tail
        assert refusal(dry_run(world, body([lock]))) == "plan_unresolvable", tail
    world.plan.tail = 30
    world.plan.broken = True
    assert refusal(dry_run(world, body([lock]))) == "plan_unresolvable"
    world.plan.broken = False
    assert dry_run(world, body([lock])).status_code == 200


def test_pre_test_last_on_or_after_first_test_day_is_refused(world):
    lock = make_lock(world, WINTER)
    late = body([lock], roles=["pre_test"], pre_test_last="2031-01-01")
    assert refusal(dry_run(world, late)) == "fold_cut_pre_test_reaches_test"
    ok = dry_run(world, body([lock], roles=["pre_test"], pre_test_last="2030-12-31")).json()
    cut = by_name(ok)["pre_test"]
    assert (cut["as_of"], cut["event_bound"], cut["lock_id"]) == (
        "2031-01-01T00:00:00Z",
        "2030-12-31",
        None,
    )
    # The plan's own test dates move the first test day earlier.
    world.plan.test_dates = ["2030-12-20"]
    assert refusal(
        dry_run(world, body([lock], roles=["pre_test"], pre_test_last="2030-12-23"))
    ) == ("fold_cut_pre_test_reaches_test")
    not_a_session = body([lock], roles=["pre_test"], pre_test_last="2030-12-14")
    assert refusal(dry_run(world, not_a_session)) == "fold_cut_sessions_mismatch"
    assert refusal(dry_run(world, body([lock], roles=["pre_test"])), 422) == "invalid_request"


def test_sealed_as_of_before_window_end_is_refused(world):
    lock = make_lock(world, WINTER)
    early = body([lock], roles=["sealed"], sealed_as_of="2032-01-30T23:00:00Z")
    assert refusal(dry_run(world, early)) == "fold_cut_sealed_incomplete"
    assert dry_run(world, body([lock], roles=["sealed"])).status_code == 200


def test_fold_reaching_the_sealed_window_is_refused(world):
    world.plan.sealed = ("2031-12-29", "2032-01-30")
    lock = make_lock(world, WINTER, sealed_keys=("2032-01-05", "2032-01-30"))
    world.plan.tail = None
    untailed = make_lock(
        world, WINTER, tail=0, name="untailed", sealed_keys=("2032-01-05", "2032-01-30")
    )
    assert refusal(dry_run(world, body([untailed], roles=["test"]))) == (
        "fold_cut_reaches_sealed_window"
    )
    world.plan.tail = 30
    assert refusal(dry_run(world, body([lock], roles=["test"]))) == (
        "fold_cut_reaches_sealed_window"
    )


def test_read_picks_the_best_row_per_slot(world):
    lock = make_lock(world, SUMMER)
    seed_rows(world, [bar(day) for day in SESSIONS if "2031-06-01" <= day <= "2031-06-13"])
    first = propose(world, body([lock], roles=["train"]), key="a").json()
    rejected = request_for(first, f"train:{lock}")
    path = f"/data/requests/{rejected['id']}/reject"
    assert api._decide(world.client, path, rejected, world.owner, "r").status_code == 200
    second = propose(world, body([lock], roles=["train"]), key="b").json()
    assert second["plan_digest"] == first["plan_digest"]
    shown = by_name(read(world, first["plan_digest"]).json())[f"train:{lock}"]
    assert shown["request_count"] == 2 and shown["status"] == "proposed"
    assert shown["request_id"] == request_for(second, f"train:{lock}")["id"]
    execute(world, request_for(second, f"train:{lock}"), "x")
    third = propose(world, body([lock], roles=["train"]), key="c").json()
    shown = by_name(read(world, first["plan_digest"]).json())[f"train:{lock}"]
    assert shown["request_count"] == 3 and shown["status"] == "succeeded"
    assert shown["request_id"] == request_for(second, f"train:{lock}")["id"]
    assert shown["request_id"] != request_for(third, f"train:{lock}")["id"]


def test_dry_run_stores_nothing(world):
    lock = make_lock(world, WINTER)

    def counts():
        return (
            cut_count(world),
            world.env.query("SELECT count(*) AS n FROM idempotency")[0]["n"],
            world.env.query("SELECT count(*) AS n FROM operator_audit_events")[0]["n"],
        )

    before = counts()
    response = dry_run(world, body([lock]))
    assert response.status_code == 200 and response.json()["requests"] is None
    assert counts() == before
    assert refusal(read(world, response.json()["plan_digest"]), 404) == "not_found"
    assert refusal(read(world, "zz"), 422) == "invalid_request"


def test_idempotent_replay_returns_the_same_set(world):
    lock = make_lock(world, WINTER)
    first = propose(world, body([lock]), key="same")
    again = propose(world, body([lock]), key="same")
    assert first.status_code == again.status_code == 201
    assert again.json() == first.json() and cut_count(world) == 3
    changed = propose(world, body([lock], roles=["train"]), key="same")
    assert changed.status_code == 409 and cut_count(world) == 3


def test_owner_cli_proposes_plans_and_reads_fold_cuts(world, capsys):
    lock = make_lock(world, SUMMER)
    header = ["--owner-header", str(world.env.state / "owner.header")]
    request = json.dumps(body([lock], roles=["train"]))
    code, planned = api._cli(
        world.client, ["data", "plan-fold-cuts", "--request-json", request, *header], capsys
    )
    assert code == 0 and planned["requests"] is None, planned
    code, proposed = api._cli(
        world.client, ["data", "propose-fold-cuts", "--request-json", request, *header], capsys
    )
    assert code == 0 and proposed["plan_digest"] == planned["plan_digest"], proposed
    code, shown = api._cli(
        world.client, ["data", "fold-cuts", proposed["plan_digest"], *header], capsys
    )
    assert code == 0 and [cut["status"] for cut in shown["cuts"]] == ["proposed"]
    from tessera_control.research_owner_cli import _READS

    assert {("data", "plan-fold-cuts"), ("data", "fold-cuts")} <= _READS
    assert ("data", "propose-fold-cuts") not in _READS


def test_mcp_tools_forward_the_fold_cut_body(world, tmp_path):
    import asyncio

    import httpx

    from tessera_control.api import create_app
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES
    from tessera_mcp.server import create_server

    lock = make_lock(world, SUMMER)
    reference = tmp_path / "agent.token"
    reference.write_text("synthetic-proposer-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, world.env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(world.env.state)),
    )
    server = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert {"tessera_data_propose_fold_cuts", "tessera_data_plan_fold_cuts"} <= set(tools)
    assert "as_of" not in tools["tessera_data_propose_fold_cuts"].inputSchema["properties"]

    def call(name, arguments):
        result = asyncio.run(server.call_tool(name, arguments))
        return result[1] if isinstance(result, tuple) else result

    arguments = {
        "connector_id": "local.files",
        "module_id": MODULE,
        "split_lock_ids": [lock],
        "sessions": SESSIONS,
        "sessions_pin": "sessions",
        "roles": ["train"],
    }
    planned = call("tessera_data_plan_fold_cuts", arguments)
    proposed = call("tessera_data_propose_fold_cuts", arguments | {"idempotency_key": "m1"})
    assert proposed["plan_digest"] == planned["plan_digest"] and len(proposed["requests"]) == 1
    shown = call("tessera_data_fold_cuts", {"plan_digest": proposed["plan_digest"]})
    assert shown["cuts"][0]["name"] == f"train:{lock}" and shown["cursor"]


def test_stored_request_carries_only_set_keys():
    derived = _derive([_plain_lock("lock_a", SUMMER)], roles=["train"])
    cut = derived["cuts"][0]
    stored = builder.stored_request(derived, cut, {"connector_id": "local.files"})
    assert stored == {
        "connector_id": "local.files",
        "kind": "as_of_cut",
        "as_of": "2031-06-13T00:00:00Z",
        "event_bound": "2031-06-12",
        "fold_cut": {
            "plan_digest": derived["plan_digest"],
            "role": "train",
            "lock_id": "lock_a",
            "last_key": "2031-06-12",
            "sessions_sha256": derived["sessions_sha256"],
            "ceiling": "2031-06-13T00:00:00Z",
        },
    }
    assert builder.cut_from_request(stored) == cut


def test_core_does_not_import_the_trading_package():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(builder))
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any("trading" in name for name in imported)
    assert imported <= {
        "__future__",
        "hashlib",
        "json",
        "collections.abc",
        "datetime",
        "typing",
        "fold_input_tail",
    }


# -- review fixes ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "window",
    [("2032-01-19T00:00:00Z", "2032-01-30"), ("2032-01-19", "2032-01-30T00:00:00Z"),
     ("2032-01-19", "2032-02-31")],
)  # fmt: skip
def test_a_sealed_window_that_is_not_two_days_is_plan_unresolvable(world, window):
    lock = make_lock(world, WINTER)
    world.plan.sealed = window
    for roles in (["test"], ["train", "test", "sealed"]):
        response = dry_run(world, body([lock], roles=roles))
        assert refusal(response) == "plan_unresolvable", (window, roles)
        assert "plan_unresolvable: plan_unresolvable" not in response.text
    response = propose(world, body([lock]))
    assert refusal(response) == "plan_unresolvable" and cut_count(world) == 0


def test_plan_unresolvable_detail_has_one_prefix(world):
    lock = make_lock(world, WINTER)
    world.plan.tail = "thirty"
    response = dry_run(world, body([lock]))
    assert refusal(response) == "plan_unresolvable"
    assert "plan_unresolvable: plan_unresolvable" not in response.text


def test_pre_test_reaching_the_sealed_window_is_refused():
    policy = POLICY | {"holdout_window": ("2030-12-10", "2030-12-20")}
    with pytest.raises(builder.FoldCutRefused) as raised:
        builder.derive(
            connector_id="local.files",
            module_id=MODULE,
            sessions=SESSIONS,
            sessions_pin="sessions",
            policy=policy,
            locks=[],
            request={"roles": ["pre_test"], "pre_test_last": "2030-12-31"},
        )
    assert raised.value.code == builder.FOLD_CUT_REACHES_SEALED_WINDOW
    before = builder.derive(
        connector_id="local.files",
        module_id=MODULE,
        sessions=SESSIONS,
        sessions_pin="sessions",
        policy=POLICY,
        locks=[],
        request={"roles": ["pre_test"], "pre_test_last": "2030-12-31"},
    )
    assert by_name(before)["pre_test"]["event_bound"] == "2030-12-31"


def test_impossible_instants_are_422(world):
    lock = make_lock(world, WINTER)
    bad = "2032-01-31T99:99:99Z"
    assert refusal(dry_run(world, body([lock], sealed_as_of=bad)), 422) == "invalid_request"
    assert refusal(dry_run(world, body([lock], recorded_by=bad)), 422) == "invalid_request"
    assert refusal(propose(world, body([lock], sealed_as_of=bad)), 422) == "invalid_request"
    assert cut_count(world) == 0


def test_last_key_field_excluded_by_role_fields_is_422(world):
    lock = make_lock(world, WINTER)
    excluded = body(
        [lock], roles=["train"], fields={"train": ["close"]}, last_key_fields=["dividend"]
    )
    assert refusal(dry_run(world, excluded), 422) == "invalid_request"
    covered = body([lock], roles=["train"], fields={"train": ["close"]}, last_key_fields=["close"])
    assert dry_run(world, covered).status_code == 200


def test_fold_routes_refuse_403_then_400_then_422(world):
    invalid = {"connector_id": "local.files", "as_of": "2031-12-31T00:00:00Z"}
    no_key = world.client.post("/data/fold-cuts", headers=world.reader, json=invalid)
    assert no_key.status_code == 403, no_key.text
    no_key = world.client.post("/data/fold-cuts", headers=world.proposer, json=invalid)
    assert no_key.status_code == 400, no_key.text
    assert refusal(propose(world, invalid), 422) == "invalid_request"
    assert cut_count(world) == 0


def test_builder_rows_are_checked_like_propose_cut(world, monkeypatch):
    lock = make_lock(world, WINTER)
    original = builder.stored_request

    def broken(derived, cut, request):
        return original(derived, cut, request) | {"event_bound": "2031-12-99"}

    monkeypatch.setattr(builder, "stored_request", broken)
    assert refusal(propose(world, body([lock]))) == "plan_unresolvable"
    assert cut_count(world) == 0
