"""L10: an agent runs three research rounds on its own, end to end and in process (synthetic).

What is real and what stands in for it is stated in ``autonomous_rounds_support``: the model is
a scripted playbook and the container a formula, so nothing here is evidence about a live model
or a live provider, and nothing is spent.

A round is what the platform supports today: the agent expands a wave as a dry run, submits the
expanded specs one by one (a hosted run has no wave submit), and the delegated approver decides
each campaign on its own (there is no single approval of a whole wave).

Acceptance items covered: T1 to T14, each named in its test. For T7 the stand-in container reports
exit 137 once; the retry, its recorded origin and the receipt are the platform's own. For T9 the
owner reads the control route; its MCP tool is tested in ``test_agent_memory_control_read``.
Three items are covered only as far as the platform goes. T1: the live provider's
``build`` refuses a run budget below two calls when it is given one, but the agent supervisor does
not pass the profile's ``budget_cents_per_run`` to it, so a hosted profile with such a budget is not
refused at load today; only the provider's build check is asserted. T4: an
escalation is recorded and readable by the submitting agent, but no wake reason carries
``outside_delegation`` to it, so none is asserted. T2: the three coded problems are in the HTTP
answer to the agent's call, but the agent loop passes the model only the answer's code and
detail, so the codes are asserted on the wire and the scripted correction does not claim to have
been derived from them.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import autonomous_rounds_support as rounds
import pytest
from autonomous_rounds_support import (
    APPROVE,
    CALL_CENTS,
    CAMPAIGN_CAP,
    EXPAND,
    GET,
    LATER_SEEDS,
    RUN_BUDGET_CENTS,
    SEEDS,
    SUBMIT,
    VALIDATE,
    WAVE_RESULTS,
    WORST_CALL_CENTS,
    Approver,
    ConnectionReuse,
    Host,
    RoundsWorld,
    call,
    results,
    rounds_playbook,
    synthetic_score,
)

from tessera_agent import delegated_approver as da
from tessera_agent.agent_loop import WAIT_TOOL, replay
from tessera_agent.agent_loop_anthropic import AnthropicLoopProvider, ProviderNotAdmitted
from tessera_control.self_approval import RUN_HEADER, RUN_ROOT_HEADER

ROUND_SIZES = {
    "round-1": 2 * len(SEEDS),
    "round-2": 2 * len(LATER_SEEDS),
    "round-3": 2 * len(LATER_SEEDS),
}
# What three rounds are charged against the agent's day, and exactly its daily compute cap.
THREE_ROUNDS_CENTS = CAMPAIGN_CAP * sum(ROUND_SIZES.values())


def run_until(host, approver, done, *, limit=40):
    """Agent host, approver, executor, in turn, until ``done()``. Returns the host tick after
    which each wave was first seen ended."""
    world, ended = host.world, {}
    for _ in range(limit):
        host.tick()
        approver.tick()
        world.executor.drain()
        for label in {c["spec"]["metadata"]["wave_label"] for c in world.campaigns()}:
            if world.finished(label):
                ended.setdefault(label, host.ticks)
        if done():
            return ended
    raise AssertionError(f"not done after {limit} ticks: {host.printed[-5:]}")


def readers(host, label):
    """The runs that read ``label``'s results once the wave had finished, oldest first."""
    return [
        run_id
        for run_id in host.started
        for found in host.calls(run_id, WAVE_RESULTS)
        if found["output"]["wave_label"] == label and found["output"]["finished"]
    ]


def assert_replays(host):
    """T13 for one host: every chain verifies and every run replays to the same digests."""
    runs = host.log.runs(every=True)
    assert runs
    for run in runs:
        assert host.log.verify(run["id"])
        replay(host.store, run["id"], host.world.registry())


@pytest.fixture
def world(tmp_path):
    found = RoundsWorld(tmp_path)
    yield found
    found.close()


# -- the test world itself ------------------------------------------------------------------------


def test_a_world_that_fails_to_build_undoes_its_process_wide_set_up(tmp_path, monkeypatch):
    connect, threads = sqlite3.connect, set(threading.enumerate())

    def broken(world):
        raise RuntimeError("late set-up failure")

    monkeypatch.setattr(rounds, "Executor", broken)
    with pytest.raises(RuntimeError, match="late set-up failure"):
        RoundsWorld(tmp_path)
    assert sqlite3.connect is connect
    assert set(threading.enumerate()) <= threads


def test_a_reused_connection_still_refuses_use_after_close(tmp_path):
    reuse = ConnectionReuse(tmp_path)
    try:

        def opened():
            return sqlite3.connect(tmp_path / "db", timeout=1, isolation_level=None)

        first = opened()
        first.execute("CREATE TABLE t (x)")
        first.execute("INSERT INTO t VALUES (1)")
        cursor = first.execute("SELECT x FROM t")
        pooled = first.__dict__["_pooled"]
        first.close()
        first.close()  # closing twice is allowed, and hands the connection back once
        second, third = opened(), opened()
        assert second.__dict__["_pooled"] is pooled is not third.__dict__["_pooled"]
        assert second.total_changes == 0
        # The first handle stays closed although its connection is open again under another.
        for use in (lambda: first.execute("SELECT 1"), first.__enter__, cursor.fetchone):
            with pytest.raises(sqlite3.ProgrammingError):
                use()
        assert second.execute("SELECT x FROM t").fetchall() == [(1,)]
        second.close()
        third.close()
    finally:
        reuse.close()


# -- three rounds, then a fourth the daily cap refuses --------------------------------------------


@pytest.fixture(scope="module")
def story(tmp_path_factory):
    """One autonomous history, read by the tests below: the owner says "start" once; the agent
    then goes round after round until its own daily compute cap refuses the fourth."""
    # The whole story runs here, in set-up, and the tests only read it. It cannot go on inside a
    # test: the autouse fixture ``_campaign_providers_default`` (conftest) resets the process-wide
    # provider registrations after the first test that uses this module-scoped world.
    world = RoundsWorld(tmp_path_factory.mktemp("rounds"))
    try:
        delegation = world.delegation(ceiling=THREE_ROUNDS_CENTS, per_run=CAMPAIGN_CAP)
        host = Host(
            world,
            rounds_playbook(world),
            delegation_id=delegation,
            caps={"compute_cents_per_day": THREE_ROUNDS_CENTS},
        )
        approver = Approver(world, delegation)
        world.say("Start the search.")
        commands, cursor = world.person_commands(), world.head()

        def settled():
            return bool(readers(host, "round-3")) and not host.supervisor.book.pending(rounds.AGENT)

        ended = run_until(host, approver, settled)
        yield SimpleNamespace(
            world=world,
            host=host,
            approver=approver,
            commands=commands,
            cursor=cursor,
            ended=ended,
            delegation=delegation,
        )
    finally:
        world.close()


def test_t1_one_run_makes_eight_model_calls_on_four_times_the_call_ceiling(story):
    host = story.host
    first = next(iter(host.started))
    assert host.hosted.profile.limits.budget_cents == RUN_BUDGET_CENTS == 4 * WORST_CALL_CENTS
    calls = host.model_calls(first)
    assert calls >= 8
    # What the run's own log and the ledger recorded, at the harness's made-up prices.
    assert host.fold(first).spent_cents == calls * CALL_CENTS
    ledger = list(host.spend.control.reservations.values())
    assert len(ledger) == sum(host.model_calls(run_id) for run_id in host.started)
    assert {row["status"] for row in ledger} == {"settled"}
    assert {row["reserved_micro_cents"] for row in ledger} == {WORST_CALL_CENTS * 1_000_000}
    assert {row["settled_micro_cents"] for row in ledger} == {CALL_CENTS * 1_000_000}
    assert host.fold(first).state == "completed"
    assert host.provider.synthetic is True


def test_t3_one_expander_call_yields_a_labelled_wave_submitted_spec_by_spec(story):
    host = story.host
    first = next(iter(host.started))
    (expanded,) = host.calls(first, EXPAND)
    plan = expanded["output"]["campaigns"]
    assert {(c["arm"], c["seed"]) for c in plan} == {
        (arm, seed) for arm in ("arm-0", "arm-1") for seed in SEEDS
    }
    submits = host.calls(first, SUBMIT)
    assert len(submits) == len(plan) == 6 and not any(s["code"] for s in submits)
    wave = story.world.campaigns("round-1")
    assert {c["id"] for c in wave} == {s["output"]["result"]["id"] for s in submits}
    assert {c["submitted_by_principal_id"] for c in wave} == {story.world.run_actor["id"]}


def test_t4_every_campaign_is_approved_under_the_delegation_and_no_person_acts(story):
    world, approver = story.world, story.approver
    campaigns = world.campaigns()
    assert len(campaigns) == sum(ROUND_SIZES.values())
    approvals = [e for e in approver.outcomes() if e["result"] == "approved"]
    # One approval per campaign, all of them the approver's.
    assert Counter(e["campaign_id"] for e in approvals) == Counter(c["id"] for c in campaigns)
    assert len(approver.outcomes()) == len(approvals)
    decided = world.env.query(
        "SELECT d.actor_principal_id, a.delegation_id FROM campaign_approvals a "
        "JOIN delegated_decisions d ON d.approval_id=a.id WHERE d.outcome='approved'"
    )
    assert {tuple(row) for row in decided} == {(approver.actor["id"], story.delegation)}
    assert len(decided) == len(campaigns)
    # No approval exists without such a decision, and only the approver wrote approval events.
    assert len(world.env.query("SELECT 1 FROM campaign_approvals")) == len(campaigns)
    events = world.env.query(
        "SELECT actor_principal_id FROM events WHERE event_type='campaign.approved'"
    )
    assert [row[0] for row in events] == [approver.actor["id"]] * len(campaigns)
    assert sum(c["spec"]["budget_cap_cents"] for c in campaigns) <= THREE_ROUNDS_CENTS
    assert world.person_commands() == story.commands
    # The owner's one message is a person's event; after it there is none.
    assert world.person_events()[-1] == "agent.owner_message"
    assert world.person_events(story.cursor) == []


def test_t6_two_stages_run_at_the_same_time(story):
    # Counted in control's own operation records while both workers were in ``running``.
    assert story.world.executor.peak_running >= 2


def test_t8_the_agent_wakes_within_two_ticks_and_reads_the_wave_in_two_calls(story):
    host = story.host
    for label in ROUND_SIZES:
        run_id = readers(host, label)[0]
        assert host.started[run_id] - story.ended[label] <= 2, label
        reads = [c["tool"] for c in host.calls(run_id) if c["tool"] in (GET, WAVE_RESULTS)]
        assert len(reads) <= 2
        (digest,) = host.calls(run_id, WAVE_RESULTS)
        read = [
            stage["final_metrics"]["score"]
            for campaign in digest["output"]["campaigns"]
            for stage in campaign["stages"]
        ]
        recorded = [v for scores in story.world.scores(label).values() for v in scores]
        assert sorted(read) == sorted(recorded) and len(read) == ROUND_SIZES[label]


def test_t10_each_round_follows_from_the_metrics_of_the_one_before(story):
    world = story.world
    for label, size in ROUND_SIZES.items():
        assert Counter(c["status"] for c in world.campaigns(label)) == {"succeeded": size}
    tried = [sorted(world.scores(label)) for label in ROUND_SIZES]
    # Recomputed here from control's measurement rows, not from what the agent logged.
    for label, before, after in zip(ROUND_SIZES, tried, tried[1:], strict=False):
        scores = world.scores(label)
        best = max(before, key=lambda rate: sum(scores[rate]) / len(scores[rate]))
        step = (before[1] - before[0]) / 4
        assert after == pytest.approx([best - step, best + step])
        assert after != before
    # A different result would have led elsewhere: the rule is not a fixed schedule.
    digest = {
        "campaigns": [
            {"arm": f"arm-{i}", "stages": [{"final_metrics": {"score": score}}]}
            for i, score in enumerate((0.9, 0.1))
        ]
    }
    assert list(rounds.next_rates(digest, tried[0])) != pytest.approx(tried[1])
    assert world.scores("round-1")[0.5] == [synthetic_score(0.5, seed) for seed in SEEDS]


def test_t11_the_fourth_round_is_refused_by_the_daily_cap_and_the_agent_stops(story):
    world, host = story.world, story.host
    charged = sum(c["spec"]["budget_cap_cents"] for c in world.campaigns())
    assert charged == THREE_ROUNDS_CENTS == host.hosted.budget.policy.compute_cents_per_day
    # The host's own count for the day, which its refusal is decided on.
    assert host.hosted.budget.compute_charged()[0] == THREE_ROUNDS_CENTS
    last = readers(host, "round-3")[-1]
    (refused,) = host.calls(last, SUBMIT)
    assert refused["code"] == "agent_cap_compute_day"
    assert world.campaigns("round-4") == []
    assert {host.fold(run_id).state for run_id in host.started} == {"completed"}
    runs = len(host.started)
    assert [host.tick() for _ in range(5)] == ["idle"] * 5 and len(host.started) == runs


def test_t13_every_run_of_the_story_verifies_and_replays(story):
    assert len(story.host.started) >= 4
    assert_replays(story.host)


# -- T1, T2: refusals before any spend ------------------------------------------------------------


@pytest.mark.parametrize("budget", [99, 100])
def test_t1_provider_build_check_refuses_a_run_budget_below_two_calls(tmp_path, budget):
    """The live provider's own check, given the budget directly. The supervisor's load does not
    give it the profile's budget (see the module docstring). The transport raises if used."""
    credentials = tmp_path / "credentials"
    credentials.mkdir(mode=0o700)
    marker = tmp_path / "reasoning.admitted"
    expires = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    files = {
        credentials / "anthropic-api-key": "sk-ant-" + "synthetic-test-value-0123456789",
        marker: json.dumps(
            {
                "kind": "tessera.reasoning_admission",
                "version": 1,
                "admission_id": "synthetic-admission",
                "record_digest": "a" * 64,
                "project_id": "project-1",
                "expires_at": expires,
            }
        ),
    }
    for path, text in files.items():
        path.write_text(text)
        path.chmod(0o600)

    class NoNetwork:
        def post_json(self, *args, **kwargs):
            raise AssertionError("a build check sends nothing")

    profile = {
        "model": {"providerID": "anthropic", "id": "claude-opus-5-5"},
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "limits": {
            "max_output_tokens_per_call": 8192,
            "max_input_tokens_per_call": 100_000,
            "max_cost_cents_per_call": 50,
            "daily_token_cap": 2_000_000,
            "daily_cost_cap_cents": 500,
        },
        "pricing_cents_per_mtok": {
            "input": 500,
            "output": 2500,
            "cache_write": 625,
            "cache_read": 50,
        },
    }

    def build():
        return AnthropicLoopProvider.build(
            profile,
            admission_marker=marker,
            project_id="project-1",
            credentials_dir=credentials,
            transport=NoNetwork(),
            budget_cents_per_run=budget,
        )

    if budget >= 100:
        assert build().provider_id == "anthropic"
    else:
        with pytest.raises(ProviderNotAdmitted, match="run_budget_below_two_calls"):
            build()


def one_spec(world, label="single", **wave):
    """One valid campaign spec, expanded by the platform itself."""
    body = world.wave(label, rounds.FIRST_RATES, seeds=(0,), **wave)
    status, _, plan = world.run_transport().request(
        "POST", f"/projects/{world.project_id}/campaign-waves/expand", body, None
    )
    assert status == 200 and plan["valid"], plan
    return plan["campaigns"][0]["spec"]


def test_t2_three_defects_come_back_from_one_validate_and_the_fix_submits(world):
    good = one_spec(world)
    bad = json.loads(json.dumps(good))
    bad["stages"][0]["metrics"][0]["path"] = "missing.json"
    bad["stages"][0]["max_exposure_cents"] = CAMPAIGN_CAP + 1
    bad["stages"].append(
        {
            **json.loads(json.dumps(good["stages"][0])),
            "key": "second",
            "inputs": [{"kind": "stage", "name": "up", "stage": "nowhere", "outputs": ["data"]}],
        }
    )
    expected = {
        ("metric_path_not_output", "stages[0].metrics[0].path"),
        ("hold_over_campaign_cap", "stages[0].max_exposure_cents"),
        ("unknown_stage", "stages[1].inputs[0].stage"),
    }

    def playbook(messages):
        checked = results(messages, VALIDATE)
        if not checked:
            return call(VALIDATE, spec=bad)
        if results(messages, SUBMIT):
            return {"text": "Submitted the corrected spec."}
        return call(SUBMIT, spec=good)

    host = Host(world, playbook)
    world.say("Propose one campaign.")
    host.tick()
    (run_id,) = host.started
    assert [(c["tool"], bool(c["code"])) for c in host.calls(run_id)] == [
        (VALIDATE, True),
        (SUBMIT, False),
    ]
    # The coded list, from the HTTP answer to the agent's one validate call.
    (answer,) = [a for path, status, a in host.wire.answers if status == 422]
    assert {(p["code"], p["path"]) for p in answer["problems"]} == expected
    assert answer["problem_count"] == 3
    assert len(world.campaigns()) == 1
    assert_replays(host)


# -- T4, T5: what the approver does not approve ---------------------------------------------------


def submit_one(world, cap=CAMPAIGN_CAP, *, then=None, **options):
    """A host whose agent submitted one campaign (and then played ``then``)."""
    spec = one_spec(world, cap=cap)

    def playbook(messages):
        if not results(messages, SUBMIT):
            return call(SUBMIT, spec=spec)
        extra = then(messages) if then else None
        return extra or {"text": "Submitted."}

    host = Host(world, playbook, **options)
    world.say("Propose one campaign.")
    host.tick()
    (campaign,) = world.campaigns()
    return host, campaign


def test_t4_one_cent_over_the_delegation_is_escalated_and_not_approved(world):
    delegation = world.delegation(ceiling=100, per_run=CAMPAIGN_CAP)
    over = CAMPAIGN_CAP + 1
    host, campaign = submit_one(
        world, over, delegation_id=delegation, caps={"compute_cents_per_campaign": over}
    )
    approver = Approver(world, delegation)
    commands, cursor = world.person_commands(), world.head()
    for _ in range(3):
        approver.tick(seconds=7200)
    (outcome,) = approver.outcomes()
    assert (outcome["result"], outcome["code"]) == ("escalated", "outside_delegation")
    assert outcome["reasons"] == ["per_run_cap_exceeded"]
    assert world.campaigns()[0]["status"] == "submitted"
    assert world.env.query("SELECT 1 FROM campaign_approvals") == []
    assert world.person_commands() == commands and world.person_events(cursor) == []
    # The submitting agent's own credential can read why (see the module docstring: no wake).
    status, _, seen = host.wire.request(
        "GET", f"/projects/{world.project_id}/delegation-escalations", None, None
    )
    assert status == 200
    assert [(e["campaign_id"], e["reasons"]) for e in seen["escalations"]] == [
        (campaign["id"], ["per_run_cap_exceeded"])
    ]


def test_t5_an_agent_cannot_approve_its_own_campaign_at_any_layer(tmp_path):
    # The credential is given the decide scope on purpose: only the self-approval rule is left.
    world = RoundsWorld(tmp_path, run_scopes=[rounds.DECIDE_SCOPE])
    try:
        delegation = world.delegation(ceiling=100, per_run=CAMPAIGN_CAP)

        def ask(messages):
            if results(messages, APPROVE):
                return None
            submitted = results(messages, SUBMIT)[0]["output"]["result"]["id"]
            return call(APPROVE, campaign_id=submitted, delegation_id=delegation)

        host, campaign = submit_one(world, then=ask, delegation_id=delegation)
        (run_id,) = host.started
        # A hosted run is never offered the tool ...
        assert host.calls(run_id, APPROVE)[0]["code"] == "tool_not_allowed"
        # ... the policy wrapper refuses it even if it were ...
        wrapped = host.hosted.loop.router.remote.direct(
            SimpleNamespace(name=APPROVE),
            {"campaign_id": campaign["id"], "delegation_id": delegation},
            idempotency_key="own-attempt",
            run_id=run_id,
        )
        assert wrapped.refusal.code == "self_approval"
        # ... and so does the server, asked directly.
        status, _, answer = host.wire.request(
            "POST",
            f"/campaigns/{campaign['id']}/delegated-approval",
            {
                "delegation_id": delegation,
                "expected_revision": campaign["revision"],
                "expected_spec_digest": campaign["spec_digest"],
            },
            "own-attempt",
            {RUN_HEADER: run_id, RUN_ROOT_HEADER: run_id},
        )
        assert (status, answer["code"]) == (409, "self_approval")

        # An approver process that was handed the agent's credential does not start, and would
        # be refused if it did.
        shared = Approver(world, delegation, headers=world.run_headers)
        with pytest.raises(da.StartupBlocked, match="approver_credential_can_submit"):
            da.check_credential(shared.wire, shared.config)
        shared.tick()
        assert [(o["result"], o["code"]) for o in shared.outcomes()] == [
            ("refused", "self_approval")
        ]
        assert world.campaigns()[0]["status"] == "submitted"
    finally:
        world.close()


# -- T7: an infrastructure failure is retried in place ---------------------------------------------


def test_t7_a_killed_container_is_retried_in_place_under_the_original_approval(world):
    delegation = world.delegation(ceiling=100, per_run=CAMPAIGN_CAP)
    playbook = rounds_playbook(
        world,
        last_round=1,
        first=(0.1,),
        seeds=(0,),
        retry={"max_attempts": 1, "infra_retries": 1},
    )
    host = Host(world, playbook, delegation_id=delegation)
    approver = Approver(world, delegation)
    world.say("Start the search.")
    commands = world.person_commands()
    host.tick()
    approver.tick()
    (campaign,) = world.campaigns("round-1")
    (approval,) = world.env.query("SELECT * FROM campaign_approvals")

    world.executor.exit_codes = [137]  # the engine or the kernel killed the container
    failed = None
    for _ in range(120):
        world.executor.step()
        failed = next((a for a in world.failures() if a["failure_class"]), None)
        if failed:
            break
    assert failed, "the killed attempt was never classified"
    assert (failed["status"], failed["failure_class"]) == (
        "failed_transient",
        "infra_container_killed",
    )
    # The host sees the campaign between the two attempts: no failure for the agent to act on.
    for _ in range(2):
        host.tick()
    run_until(host, approver, lambda: bool(readers(host, "round-1")))
    assert "campaign_failed" not in {r for wake in host.wakes() for r in wake["reasons"]}

    # The same campaign, its one approval, a second attempt, and nothing asked of a person.
    (ended,) = world.campaigns()
    assert (ended["id"], ended["status"]) == (campaign["id"], "succeeded")
    assert ended["spec_digest"] == campaign["spec_digest"]
    (kept,) = world.env.query("SELECT * FROM campaign_approvals")
    assert kept["id"] == approval["id"]
    assert [o["result"] for o in approver.outcomes()] == ["approved"]
    assert world.person_commands() == commands
    attempts = world.env.query(
        "SELECT attempt, status FROM campaign_stage_attempts ORDER BY attempt"
    )
    assert [tuple(row) for row in attempts] == [(1, "failed_transient"), (2, "succeeded")]
    (retry,) = world.env.events("campaign.stage_infra_retry")
    assert retry["payload"]["retry_code"] == "in_place_infra_retry"
    assert (retry["payload"]["infra_retries_used"], retry["payload"]["infra_retries_max"]) == (1, 1)

    # The origin was recorded when the attempt failed, and is on that attempt's receipt entry only.
    (origin,) = world.env.events("campaign.attempt_failure_origin")
    assert origin["payload"]["campaign_id"] == campaign["id"]
    assert (origin["payload"]["attempt"], origin["payload"]["failure_origin"]) == (
        1,
        "infrastructure",
    )
    (stored,) = world.env.query("SELECT receipt_json FROM campaign_receipts")
    (stage,) = json.loads(stored["receipt_json"])["stages"]
    assert [a.get("failure_origin") for a in stage["attempts"]] == ["infrastructure", None]

    # What the agent reads: one succeeded stage with its score, after two attempts.
    (digest,) = host.calls(readers(host, "round-1")[0], WAVE_RESULTS)
    (read,) = digest["output"]["campaigns"][0]["stages"]
    assert (read["status"], read["attempt_count"]) == ("succeeded", 2)
    assert read["final_metrics"] == {"score": synthetic_score(0.1, 0)}
    assert_replays(host)


# -- T8, T12: a stopped wave, and an outage in mid-round ------------------------------------------


def test_t8_a_wave_that_ends_stopped_wakes_the_agent_too(world):
    delegation = world.delegation(ceiling=100, per_run=CAMPAIGN_CAP)
    playbook = rounds_playbook(
        world,
        last_round=1,
        first=(0.1,),
        seeds=(0,),
        stop_when=[{"metric": "score", "op": "lt", "value": 2}],
    )
    host = Host(world, playbook, delegation_id=delegation)
    approver = Approver(world, delegation)
    world.say("Start the search.")
    ended = run_until(host, approver, lambda: bool(readers(host, "round-1")))
    assert Counter(c["status"] for c in world.campaigns()) == {"stopped": 1}
    run_id = readers(host, "round-1")[0]
    assert host.started[run_id] - ended["round-1"] <= 2
    assert "campaign_stopped" in {r for wake in host.wakes() for r in wake["reasons"]}
    assert len(host.calls(run_id)) <= 2
    assert_replays(host)


def test_t12_a_minute_without_control_delays_the_round_and_nothing_else(world):
    delegation = world.delegation(ceiling=100, per_run=CAMPAIGN_CAP)
    playbook = rounds_playbook(world, last_round=1, first=(0.1,), seeds=(0,), wait=True)
    host = Host(world, playbook, delegation_id=delegation)
    approver = Approver(world, delegation)
    world.say("Start the search.")
    assert host.tick() == "waiting_campaign"
    (run_id,) = host.started

    # Sixty simulated seconds in which every connection of the host and approver is refused.
    # The host is polled every second, so the spacing seen is its own back-off.
    down_from = host.now
    host.wire.down = approver.wire.down = True
    for _ in range(60):
        host.tick(seconds=1)
        assert host.fold(run_id).state == "waiting_campaign"
    approver.tick()
    refused = [at for at, method, path in host.wire.sent if at > down_from and "/report" in path]
    gaps = [later - earlier for earlier, later in zip(refused, refused[1:], strict=False)]
    assert len(gaps) >= 2 and gaps == sorted(gaps) and gaps[-1] >= 2 * gaps[0]
    assert len(refused) <= 6
    assert world.campaigns("round-1")[0]["status"] == "submitted"

    host.wire.down = approver.wire.down = False
    run_until(host, approver, lambda: bool(readers(host, "round-1")))
    assert Counter(c["status"] for c in world.campaigns()) == {"succeeded": 1}
    assert host.calls(run_id, WAIT_TOOL)[-1]["code"] is None
    assert readers(host, "round-1") == [run_id]  # the run that waited went on; no other started
    assert {host.fold(found).state for found in host.started} == {"completed"}
    assert_replays(host)


# -- T9: agent memory, visible through control ----------------------------------------------------


def test_t9_the_owner_reads_the_agents_memory_and_notes_through_control(world):
    note = "Rate 0.3 looked best in the first look."

    def playbook(messages):
        read = results(messages, "read_memory")
        if not read:
            return call("read_memory")
        held = read[0]["output"]["values"].get("best-rate")
        if not results(messages, "write_memory"):
            value = f"{held['value']}, confirmed" if held else "0.3"
            return call("write_memory", key="best-rate", value=value)
        if held is None and not results(messages, "write_note"):
            return call("write_note", scope="program", text=note)
        return {"text": "Remembered."}

    tools = [*rounds.TOOLS, "read_memory", "write_memory", "write_note"]
    host = Host(world, playbook, profile={"tools": tools})

    def mirrored(query=""):
        path = f"/projects/{world.project_id}/agent-memory{query}"
        found = world._owner("GET", path)
        assert found["status"] == 200, found
        assert found["body"]["untrusted"] is True
        return found["body"]["entries"]

    def run_once(text):
        """One run woken by the owner, then a minute for the host's next report."""
        before = set(host.started)
        world.say(text)
        host.tick()
        (run_id,) = set(host.started) - before
        assert host.fold(run_id).state == "completed"
        host.tick(seconds=60)
        return run_id

    assert mirrored() == mirrored("?kind=notes") == []
    first = run_once("Look once.")
    assert not any(c["code"] for c in host.calls(first))
    (entry,) = mirrored()
    assert (entry["agent"], entry["key"], entry["value"], entry["version"], entry["run_id"]) == (
        rounds.AGENT,
        "best-rate",
        "0.3",
        1,
        first,
    )
    (written,) = mirrored("?kind=notes")
    assert (written["agent"], written["scope"], written["text"]) == (rounds.AGENT, "program", note)

    # A later run reads what the first one wrote; the owner then sees the new value only.
    second = run_once("Look again.")
    (recalled,) = host.calls(second, "read_memory")
    assert recalled["output"]["values"]["best-rate"]["value"] == "0.3"
    (entry,) = mirrored(f"?agent={rounds.AGENT}&key=best-rate")
    assert (entry["value"], entry["version"], entry["run_id"]) == ("0.3, confirmed", 2, second)
    assert len(mirrored("?kind=notes")) == 1

    # The route is the owner's: the agent's own credential is refused.
    status, _, answer = host.wire.request(
        "GET", f"/projects/{world.project_id}/agent-memory", None, None
    )
    assert (status, answer["code"]) == (403, "owner_route_denied")
    assert_replays(host)


# -- T14: an idle host is quiet -------------------------------------------------------------------


def test_t14_an_idle_agent_writes_at_most_once_a_minute(world):
    host = Host(world, lambda messages: {"text": "Nothing to do."})
    host.tick()  # the schedule's first run
    runs = dict(host.started)
    host.wire.sent.clear()
    began = host.now
    states = {host.tick() for _ in range(101)}
    writes = host.wire.writes()
    assert states == {"idle"} and host.started == runs
    assert 1 <= len(writes) <= (host.now - began) / 60 + 1
    assert all(b - a >= 60 for a, b in zip(writes, writes[1:], strict=False))
