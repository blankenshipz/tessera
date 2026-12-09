"""Several stages of one campaign at once (``max_parallel_stages``).

Real stores and runner; the Salad executor and the human are played by the test (the same
doubles as the Salad runner tests). No network, no live Salad, nothing paid."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from salad_campaign_fixture import (  # noqa: F401
    HOLD,
    SaladWorld,
    salad_provider_reset,
    salad_spec_v2,
    salad_stage,
    salad_stage_v2,
)

from tessera_control.campaign_models import normalize, parse_spec, spec_digest
from tessera_control.campaign_runner import (
    PARALLEL_BUDGET_WAIT,
    PARALLEL_WAITING_EVENT,
    CampaignRunner,
    _Waiting,
)
from tessera_control.store import canonical_digest


class ParallelWorld(SaladWorld):
    """``SaladWorld`` whose executor and human doubles act on one chosen stage at a time."""

    focus = "g1"
    # The project's own execution limits are an operator setting, separate from the spec: the
    # fixture's one grant at a time is raised so the campaign's bound is what is tested.
    project_concurrency = 8

    def start(self):
        campaign = super().start()
        self.env.execute(
            "UPDATE execution_project_limits SET max_concurrency=?, monetary_limit_cents=1000",
            self.project_concurrency,
        )
        return campaign

    def salad(self, stage_key: str | None = None, attempt: int | None = None):
        return super().salad(stage_key or self.focus, attempt)

    def on(self, stage_key: str) -> ParallelWorld:
        self.focus = stage_key
        return self

    def lease_and_package(self, stage_key: str | None = None):
        """Lease the chosen stage's grant: the fixture leases the first listed one, so the
        other stages' waiting grants are hidden from it for the call."""
        key = stage_key or self.focus
        store = self.env.store
        listed = store.list_salad_work
        mine = self.attempt(key)["id"]

        def only_mine(worker):
            return [w for w in listed(worker) if w["attempt_id"] == mine]

        store.list_salad_work = only_mine
        try:
            return super().lease_and_package(key)
        finally:
            del store.list_salad_work

    def sourced(self, stage_key: str) -> bool:
        return (
            self.row(
                "SELECT 1 FROM campaign_salad_stages WHERE campaign_id=? AND stage_key=? "
                "AND source_id IS NOT NULL",
                self.campaign_id,
                stage_key,
            )
            is not None
        )

    def assess(self, stage_key: str) -> None:
        self.tick_until(lambda: self.sourced(stage_key))
        self.assess_source(stage_key)

    def route_started(self, stage_key: str) -> None:
        """Drive one stage from an assessed source to ``route_started``."""
        self.on(stage_key)
        self.tick_until_phase("awaiting_lease", stage_key)
        self.lease_and_package(stage_key)
        self.tick_until_phase("awaiting_review", stage_key)
        self.resolve_decisions()
        self.tick_until_phase("route_started", stage_key)

    def executing(self, stage_key: str) -> None:
        """The executor starts the stage's route (it is then running, never released)."""
        self.on(stage_key)
        row = self.salad()
        self.env.store.mark_salad_executing(self.worker, row["attempt_id"], self.key("executing"))
        self.claim("create")
        self.claim("start")

    def run_to_outcome(self, **kwargs):
        """The fixture's executor double; a route already started by ``executing`` is not
        marked or claimed a second time."""
        if self.phase(self.focus) != "executing":
            return super().run_to_outcome(**kwargs)
        store = self.env.store
        store.mark_salad_executing = lambda *args, **kw: None
        self.claim = lambda *args, **kw: None
        try:
            return super().run_to_outcome(**kwargs)
        finally:
            del store.mark_salad_executing
            del self.claim

    def campaign_row(self):
        return self.row("SELECT * FROM campaigns WHERE id=?", self.campaign_id)

    def check_cap(self) -> None:
        campaign = self.campaign_row()
        assert campaign["held_cents"] + campaign["settled_cents"] <= campaign["budget_cap_cents"]


def stages(count: int):
    return lambda env: [salad_stage(env, f"g{n}") for n in range(1, count + 1)]


def world(tmp_path, count: int, parallel: int | None, **spec_over) -> ParallelWorld:
    if parallel is not None:
        spec_over["max_parallel_stages"] = parallel
    return ParallelWorld(tmp_path, stages=stages(count), spec_over=spec_over)


# -- the spec option -------------------------------------------------------------------


@pytest.mark.parametrize("version", [1, 2])
def test_absent_option_keeps_every_digest_and_means_one(tmp_path, version):
    w = world(tmp_path, 1, None)
    spec = w.spec if version == 1 else salad_spec_v2(w.env, [salad_stage_v2(w.env, "g1")])
    parsed = parse_spec(spec)
    assert "max_parallel_stages" not in parsed.model_dump(mode="json")
    assert normalize(parsed).max_parallel_stages == 1
    assert normalize(parsed).parallel is False
    with_option = parse_spec({**spec, "max_parallel_stages": 4})
    assert with_option.model_dump(mode="json")["max_parallel_stages"] == 4
    assert spec_digest(with_option) != spec_digest(parsed)
    assert spec_digest(parse_spec(spec)) == spec_digest(parsed)
    assert normalize(with_option).max_parallel_stages == 4
    assert normalize(with_option).parallel is True


@pytest.mark.parametrize("bad", [0, 65, -1, "4", 2.0, True])
def test_option_is_an_integer_from_one_to_sixty_four(tmp_path, bad):
    w = world(tmp_path, 1, None)
    with pytest.raises(ValidationError):
        parse_spec({**w.spec, "max_parallel_stages": bad})


def test_option_one_is_accepted_and_runs_like_absent(tmp_path):
    w = world(tmp_path, 1, None)
    spec = parse_spec({**w.spec, "max_parallel_stages": 1})
    assert normalize(spec).parallel is False


# -- default: one stage at a time (unchanged) ------------------------------------------


@pytest.mark.parametrize("parallel", [None, 1])
def test_default_keeps_a_running_sibling_blocking_new_holds(tmp_path, parallel):
    w = world(tmp_path, 2, parallel)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.assess("g2")
    w.tick(6)
    assert w.attempt("g2") is None, w.dump()
    assert w.events("campaign.stage_waiting_exposure")[0]["stage_key"] == "g2"
    assert not w.events(PARALLEL_WAITING_EVENT)


# -- parallel dispatch -----------------------------------------------------------------


def test_a_ready_stage_starts_beside_a_running_sibling_with_its_own_hold_and_grant(tmp_path):
    w = world(tmp_path, 2, 2)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.executing("g1")
    w.assess("g2")
    w.route_started("g2")
    assert w.phase("g1") == "route_started" or w.phase("g1") == "executing"
    first, second = w.attempt("g1"), w.attempt("g2")
    assert first["grant_id"] and second["grant_id"] and first["grant_id"] != second["grant_id"]
    assert w.salad("g1")["lease_id"] != w.salad("g2")["lease_id"]
    assert first["hold_cents"] == second["hold_cents"] == HOLD
    assert w.campaign_row()["held_cents"] == 2 * HOLD
    assert not w.events("campaign.stage_waiting_exposure"), w.dump()
    w.check_cap()


def test_the_bound_holds_further_ready_stages_back(tmp_path):
    w = world(tmp_path, 3, 2, budget_cap_cents=200)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.assess("g2")
    w.route_started("g2")
    w.assess("g3")
    w.tick(6)
    assert w.attempt("g3") is None, w.dump()
    waits = w.events(PARALLEL_WAITING_EVENT)
    assert waits and waits[0]["stage_key"] == "g3" and waits[0]["limit"] == 2
    assert waits[0]["running_stages"] == 2
    assert len(waits) == 1  # one event per wait, not one per pass
    # g1 finishes and settles: g3 takes the freed place.
    w.on("g1").run_to_outcome()
    w.tick_until_phase("awaiting_charge", "g1")
    w.record_charge(5, "g1")
    w.tick_until(lambda: w.attempt("g3") is not None)
    assert w.attempt("g2")["status"] not in {"failed_permanent", "cancelled"}
    w.check_cap()


def test_a_steering_limit_below_the_spec_bound_still_binds(tmp_path):
    w = world(tmp_path, 2, 4)
    w.start()
    body = {
        "expected_revision": w.campaign_row()["revision"],
        "max_concurrent_stages": 1,
        "reason": "operator narrows the campaign",
    }
    w.env.store.limit_campaign_concurrency(
        w.human, w.campaign_id, w.key("limit"), canonical_digest(body), body
    )
    w.assess("g1")
    w.route_started("g1")
    w.assess("g2")
    w.tick(6)
    assert w.attempt("g2") is None, w.dump()
    assert w.events("campaign.stage_waiting_concurrency")[0]["stage_key"] == "g2"


# -- money -----------------------------------------------------------------------------


def test_an_unresolved_sibling_cost_still_blocks_new_holds(tmp_path):
    w = world(tmp_path, 2, 2)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.run_to_outcome()
    w.tick_until_phase("awaiting_charge", "g1")
    w.assess("g2")
    w.tick(6)
    assert w.attempt("g2") is None, w.dump()
    assert w.events("campaign.stage_waiting_exposure")[0]["stage_key"] == "g2"
    w.record_charge(4, "g1")
    w.tick_until(lambda: w.attempt("g2") is not None)


def test_sibling_holds_that_fill_the_cap_make_a_stage_wait_not_refuse(tmp_path):
    w = world(tmp_path, 3, 3, budget_cap_cents=2 * HOLD + 1)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.assess("g2")
    w.route_started("g2")
    w.assess("g3")
    w.tick(6)
    assert w.attempt("g3") is None, w.dump()
    assert w.status() == "running"
    assert w.campaign_row()["held_cents"] == 2 * HOLD
    assert w.campaign_row()["stop_reason"] is None
    waits = [e for e in w.events("campaign.reservation_waiting") if e["stage_key"] == "g3"]
    assert waits and waits[0]["reason"] == PARALLEL_BUDGET_WAIT
    assert not w.events("campaign.stage_refused")
    w.check_cap()
    # g1 settles at 1 cent: 20 + 1 + 20 fits the cap of 41, so g3 reserves.
    w.on("g1").run_to_outcome()
    w.tick_until_phase("awaiting_charge", "g1")
    w.record_charge(1, "g1")
    w.tick_until(lambda: w.attempt("g3") is not None)
    assert w.attempt("g3")["status"] != "refused_budget"
    w.check_cap()


def test_with_no_sibling_hold_left_the_cap_refuses_as_before(tmp_path):
    w = world(tmp_path, 2, 2, budget_cap_cents=HOLD + HOLD // 2)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.assess("g2")
    w.tick(6)
    assert w.attempt("g2") is None, w.dump()
    assert w.status() == "running"
    # g1 settles at its whole hold: nothing else is held, so g2 is refused, never over the cap.
    w.on("g1").run_to_outcome()
    w.tick_until_phase("awaiting_charge", "g1")
    w.record_charge(HOLD, "g1")
    w.tick_until(lambda: w.attempt("g2") is not None)
    assert w.attempt("g2")["status"] == "refused_budget"
    assert w.campaign_row()["stop_reason"] == "budget_refused:g2"
    w.check_cap()


def test_the_default_refuses_at_once_when_the_cap_is_full(tmp_path):
    # Unchanged: no wait reason is ever used by a campaign that did not opt in.
    runner = CampaignRunner.__new__(CampaignRunner)
    ctx = type("C", (), {"spec": normalize(parse_spec(world(tmp_path, 1, None).spec))})()
    assert runner._siblings_may_free(ctx, {"held_cents": 40}) is False


# -- failure ---------------------------------------------------------------------------


def test_a_permanent_failure_stops_new_dispatch_and_a_running_sibling_finishes(tmp_path):
    # Spec version 1 keeps the fail-fast stop: a failed stage ends new dispatch.
    w = world(tmp_path, 3, 3, budget_cap_cents=200)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.executing("g1")
    w.assess("g2")
    w.route_started("g2")
    w.executing("g2")
    sibling = w.attempt("g2")
    # g1 fails permanently while g2 runs; g3 has not started.
    w.on("g1").run_to_outcome(passed=False, outputs=False)
    w.tick_until_phase("awaiting_charge", "g1")
    w.record_charge(4, "g1")
    w.tick_until(lambda: w.attempt("g1")["status"] == "failed_permanent")
    w.tick_until(lambda: w.campaign_row()["stop_reason"] is not None)
    assert w.campaign_row()["stop_reason"].startswith("stage_failed")
    w.tick(4)
    assert w.attempt("g3") is None
    # The sibling keeps its own grant and lease: nothing revoked or released it.
    assert w.attempt("g2")["id"] == sibling["id"]
    assert w.attempt("g2")["status"] not in {"cancelled", "failed_transient", "failed_permanent"}
    grant = w.row("SELECT status FROM execution_grants WHERE id=?", sibling["grant_id"])
    assert grant["status"] == "active"
    assert w.phase("g2") in {"route_started", "executing"}
    # It finishes and settles its own money; the campaign then ends.
    w.on("g2").run_to_outcome()
    w.tick_until_phase("awaiting_charge", "g2")
    w.record_charge(6, "g2")
    w.tick_until(lambda: w.status() in {"failed", "stopped"})
    assert w.attempt("g2")["status"] == "succeeded"
    stages_ = {
        r["stage_key"]: r["status"]
        for r in w.env.query(
            "SELECT stage_key, status FROM campaign_stages WHERE campaign_id=?", w.campaign_id
        )
    }
    assert stages_ == {"g1": "failed", "g2": "succeeded", "g3": "skipped"}
    campaign = w.campaign_row()
    assert campaign["held_cents"] == 0 and campaign["settled_cents"] == 10


# -- restart -----------------------------------------------------------------------------


def test_a_new_runner_process_carries_on_with_every_in_flight_stage(tmp_path):
    w = world(tmp_path, 2, 2)
    w.start()
    w.assess("g1")
    w.route_started("g1")
    w.executing("g1")
    w.assess("g2")
    w.route_started("g2")
    w.executing("g2")
    before = {k: w.attempt(k)["id"] for k in ("g1", "g2")}
    # The control service crashed and restarted: the old runner's lease has lapsed.
    w.env.execute("UPDATE campaign_runner_lease SET expires_at='2000-01-01T00:00:00Z'")
    w.runner = CampaignRunner(w.env.state)
    for key in ("g1", "g2"):
        w.on(key).run_to_outcome()
        w.tick_until_phase("awaiting_charge", key)
        w.record_charge(3, key)
    w.tick_until(lambda: w.status() == "succeeded")
    assert {k: w.attempt(k)["id"] for k in ("g1", "g2")} == before
    campaign = w.campaign_row()
    assert campaign["held_cents"] == 0 and campaign["settled_cents"] == 6


# -- a shared input snapshot under a short deadline ---------------------------------------
# The fixture's grant lifetime is 21600 s; a deadline of 3600 s caps every release at the
# approval's expiry, far inside ``ttl + slack``. A sibling must reuse that release, not revoke it.


def _intents(w: ParallelWorld, step: str) -> list:
    return w.env.query(
        "SELECT stage_key, ordinal, status FROM campaign_step_intents "
        "WHERE campaign_id=? AND step=?",
        w.campaign_id,
        step,
    )


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _granted(w: ParallelWorld, key: str) -> bool:
    attempt = w.attempt(key)
    return attempt is not None and attempt["grant_id"] is not None


def test_parallel_stages_sharing_a_snapshot_under_a_short_deadline_share_one_release(tmp_path):
    w = world(tmp_path, 2, 2, deadline_seconds=3600)
    w.start()
    w.assess("g1")
    w.assess("g2")
    w.tick_until(lambda: _granted(w, "g1") and _granted(w, "g2"))
    first, second = w.attempt("g1"), w.attempt("g2")
    assert not _intents(w, "revoke_release"), w.dump()
    assert first["release_id"] is not None and first["release_id"] == second["release_id"]
    assert {first["status"], second["status"]}.isdisjoint({"failed_permanent"}), w.dump()
    release = w.row("SELECT * FROM snapshot_releases WHERE id=?", first["release_id"])
    assert release["status"] == "active"
    for attempt in (first, second):
        grant = w.row("SELECT * FROM execution_grants WHERE id=?", attempt["grant_id"])
        assert grant["status"] == "active"
        assert grant["snapshot_release_id"] == release["id"]
        assert _at(grant["expires_at"]) <= _at(release["expires_at"])


@pytest.mark.parametrize("reach", ["at_cap", "held_short"])
def test_a_sibling_never_revokes_a_release_a_live_grant_holds(tmp_path, reach):
    w = world(tmp_path, 2, 2, deadline_seconds=7200 if reach == "held_short" else 3600)
    if reach == "held_short":
        # g1's release is cut short by the worker's credential; the credential is then renewed,
        # so a fresh release could end later. g1's live grant still holds the short one.
        soon = (datetime.now(UTC) + timedelta(seconds=5400)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w.env.execute(
            "UPDATE credentials SET expires_at=? WHERE principal_id=?", soon, w.worker["id"]
        )
    w.start()
    w.assess("g1")
    w.tick_until(lambda: _granted(w, "g1"))
    held = w.attempt("g1")
    if reach == "held_short":
        later = (datetime.now(UTC) + timedelta(seconds=10800)).strftime("%Y-%m-%dT%H:%M:%SZ")
        w.env.execute(
            "UPDATE credentials SET expires_at=? WHERE principal_id=?", later, w.worker["id"]
        )
    w.assess("g2")

    def waiting() -> bool:
        return any(e["stage_key"] == "g2" for e in w.events("campaign.stage_waiting_release"))

    def settled() -> bool:
        attempt = w.attempt("g2")
        return attempt is not None and (
            attempt["grant_id"] is not None
            or attempt["status"] in {"failed_permanent", "failed_transient"}
            or _intents(w, "revoke_release")
            or waiting()
        )

    w.tick_until(settled)
    w.tick(3)
    assert not _intents(w, "revoke_release"), w.dump()
    sibling = w.attempt("g2")
    assert sibling["status"] not in {"failed_permanent", "failed_transient"}, w.dump()
    if reach == "at_cap":
        assert sibling["release_id"] == held["release_id"]
    else:
        assert sibling["release_id"] is None and sibling["grant_id"] is None
        waits = [e for e in w.events("campaign.stage_waiting_release") if e["stage_key"] == "g2"]
        assert waits and waits[0]["release_id"] == held["release_id"], w.dump()
    release = w.row("SELECT * FROM snapshot_releases WHERE id=?", held["release_id"])
    assert release["status"] == "active"
    grant = w.row("SELECT * FROM execution_grants WHERE id=?", held["grant_id"])
    assert grant["status"] == "active" and grant["snapshot_release_id"] == release["id"]
    # The grant is still usable: g1's worker leases and packages it.
    w.route_started("g1")
    assert w.attempt("g1")["status"] not in {"failed_permanent", "failed_transient"}


@pytest.mark.parametrize("holder", ["live_grant", "pre_grant"])
def test_a_shared_release_too_short_to_renew_never_yields_a_grant_cut_short(tmp_path, holder):
    # The shared release is left far shorter than a stage needs while a new one could reach
    # further (the credential that capped it is renewed). It is never revoked under a sibling
    # that still needs it: a stage waits for a sibling's live grant, and beside a sibling not
    # yet granted it fails closed before its own grant. No grant is ever cut short.
    w = world(tmp_path, 2, 2, deadline_seconds=7200)
    w.start()
    w.assess("g1")
    if holder == "live_grant":
        w.tick_until(lambda: _granted(w, "g1"))
    ensure = w.runner._ensure_release
    shortened: list[str] = []

    def ensure_then_shorten(ctx, stage, spec_stage, attempt):
        done = ensure(ctx, stage, spec_stage, attempt)
        first, second = w.attempt("g1"), w.attempt("g2")
        shared = first and second and first["release_id"]
        if not shortened and shared and second["release_id"] == shared:
            now = datetime.now(UTC)
            late = (now + timedelta(seconds=10800)).strftime("%Y-%m-%dT%H:%M:%SZ")
            soon = (now + timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
            w.env.execute(
                "UPDATE credentials SET expires_at=? WHERE principal_id=?", late, w.worker["id"]
            )
            w.env.execute("UPDATE snapshot_releases SET expires_at=? WHERE id=?", soon, shared)
            shortened.append(shared)
        return done

    w.runner._ensure_release = ensure_then_shorten
    if holder == "pre_grant":
        # Neither stage is granted until the shared release has been shortened.
        issue = w.runner._issue_grant

        def gated_issue(ctx, stage, spec_stage, attempt):
            if not shortened:
                raise _Waiting
            return issue(ctx, stage, spec_stage, attempt)

        w.runner._issue_grant = gated_issue
    w.assess("g2")
    w.tick_until(lambda: bool(shortened))
    shared = shortened[0]
    if holder == "pre_grant":
        assert w.attempt("g1")["grant_id"] is None and w.attempt("g2")["grant_id"] is None
    w.tick(8)
    required = timedelta(seconds=3000 + 300)  # max_duration + settle margin
    for key in ("g1", "g2"):
        attempt = w.attempt(key)
        if attempt["grant_id"] is None:
            continue
        grant = w.row("SELECT * FROM execution_grants WHERE id=?", attempt["grant_id"])
        if grant["snapshot_release_id"] == shared and holder == "live_grant" and key == "g1":
            continue  # issued before the release was shortened (the test's own edit)
        release = w.row("SELECT * FROM snapshot_releases WHERE id=?", grant["snapshot_release_id"])
        assert _at(grant["expires_at"]) <= _at(release["expires_at"])
        assert _at(grant["expires_at"]) - _at(grant["created_at"]) >= required, w.dump()
    if holder == "live_grant":
        sibling = w.attempt("g2")
        assert sibling["grant_id"] is None and sibling["status"] == "reserved", w.dump()
        waits = [e for e in w.events("campaign.stage_waiting_release") if e["stage_key"] == "g2"]
        assert waits and waits[0]["release_id"] == shared
        assert not _intents(w, "revoke_release"), w.dump()
        assert w.row("SELECT status FROM snapshot_releases WHERE id=?", shared)["status"] == (
            "active"
        )
    else:
        failed = [w.attempt(k) for k in ("g1", "g2")]
        failed = [a for a in failed if a["status"] == "failed_permanent"]
        assert failed, w.dump()
        for attempt in failed:
            assert attempt["failure_class"] == "deadline_too_short" and attempt["grant_id"] is None
        # The release was revoked only once no unfinished, ungranted sibling held it.
        for row in _intents(w, "revoke_release"):
            other = "g1" if row["stage_key"] == "g2" else "g2"
            assert w.attempt(other)["status"] == "failed_permanent", w.dump()
