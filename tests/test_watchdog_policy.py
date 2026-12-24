"""Work package B: the agent watchdog policy (pure). One named test per rule, plus replays."""

from __future__ import annotations

import pytest

from tessera_agent.watchdog_policy import (
    EMPTY_SHA256,
    EXIT1_FAILURE_CODE,
    GB,
    GIVE_UP,
    LOST_LEASE,
    NOOP,
    PAUSE,
    RECOMMEND_END_HUNG,
    REPORT,
    REPORT_HANG,
    RERUN,
    RESUME,
    Attempt,
    Event,
    Snapshot,
    WatchdogConfig,
    decide,
)

NOW = 1_000_000.0
C = "camp-1"
HEALTHY = dict(ram_available_bytes=4 * GB, swap_used_bytes=0)


def snap(**kw):
    base = dict(now=NOW, campaigns=(C,), events=(), **HEALTHY)
    base.update(kw)
    return Snapshot(**base)


def kinds(decisions, campaign=C):
    return [d.kind for d in decisions if d.campaign_id in (campaign, None) and d.kind != NOOP]


def give_up(i, at=NOW - 60, campaign=C):
    return Event(f"g{i}", GIVE_UP, campaign, at)


def test_defaults_are_fables():
    cfg = WatchdogConfig()
    assert (cfg.poll_seconds, cfg.give_up_window_seconds, cfg.give_up_pause_count) == (300, 600, 3)
    assert (cfg.swap_pause_bytes, cfg.ram_pause_below_bytes) == (10 * GB, GB // 2)
    assert (cfg.resume_calm_seconds, cfg.resume_ram_at_least_bytes) == (300, GB)
    assert (cfg.route_window_seconds, cfg.end_hung_after_clear_seconds) == (7200, 1800)
    assert cfg.exit1_max_reruns_per_campaign == 2


@pytest.mark.parametrize(
    "case, kw, expect",
    [
        (
            "three_distinct_give_ups_pause",
            dict(events=(give_up(1), give_up(2), give_up(3))),
            [PAUSE],
        ),
        ("two_give_ups_do_not", dict(events=(give_up(1), give_up(2))), []),
        (
            "duplicate_give_up_counts_once",
            dict(events=(give_up(1), give_up(1), give_up(1), give_up(2))),
            [],
        ),
        (
            "give_ups_outside_ten_minutes_do_not",
            dict(events=(give_up(1, NOW - 700), give_up(2), give_up(3))),
            [],
        ),
        (
            "other_campaigns_give_ups_do_not",
            dict(events=(give_up(1, campaign="x"), give_up(2, campaign="x"), give_up(3))),
            [],
        ),
        (
            "lost_lease_on_healthy_stage_pauses",
            dict(events=(Event("l1", LOST_LEASE, C, NOW - 10, stage_healthy=True),)),
            [PAUSE],
        ),
        (
            "lost_lease_on_unhealthy_stage_does_not",
            dict(events=(Event("l1", LOST_LEASE, C, NOW - 10, stage_healthy=False),)),
            [],
        ),
        (
            "lost_lease_health_unknown_does_not",
            dict(events=(Event("l1", LOST_LEASE, C, NOW - 10),)),
            [],
        ),
        ("swap_10gb_pauses", dict(swap_used_bytes=10 * GB), [PAUSE]),
        ("swap_just_under_does_not", dict(swap_used_bytes=10 * GB - 1), []),
        ("ram_below_half_gb_pauses", dict(ram_available_bytes=GB // 2 - 1), [PAUSE]),
        ("ram_at_half_gb_does_not", dict(ram_available_bytes=GB // 2), []),
        (
            "host_ram_pauses_even_with_events_unknown",
            dict(events=None, ram_available_bytes=0),
            [PAUSE],
        ),
        (
            "unknown_events_and_ram_never_pause",
            dict(events=None, ram_available_bytes=None, swap_used_bytes=None),
            [],
        ),
        (
            "503_burst_only_reports",
            dict(events=tuple(Event(f"h{i}", "http_503", C, NOW - i) for i in range(20))),
            [REPORT],
        ),
        (
            "database_busy_and_operational_error_only_report",
            dict(
                events=(
                    Event("d", "database_busy", C, NOW),
                    Event("o", "operational_error", C, NOW),
                )
            ),
            [REPORT],
        ),
        (
            "lone_hung_attempt_never_pauses",
            dict(
                attempts=(
                    Attempt(
                        C,
                        "s1",
                        1,
                        "running",
                        hung=True,
                        lease_fenced=True,
                        first_lease_issued_at=NOW - 60,
                    ),
                )
            ),
            [REPORT_HANG],
        ),
        (
            "already_paused_is_not_paused_again",
            dict(paused=frozenset({C}), swap_used_bytes=11 * GB),
            [],
        ),
    ],
)
def test_pause_rules(case, kw, expect):
    assert kinds(decide(snap(**kw))) == expect, case


def test_never_pause_twice_for_the_same_events():
    events = (give_up(1), give_up(2), give_up(3))
    history = (
        {
            "campaign_id": C,
            "action": "pause",
            "outcome": "done",
            "at": NOW - 400,
            "event_ids": ["g1", "g2", "g3"],
        },
        {"campaign_id": C, "action": "resume", "outcome": "done", "at": NOW - 30},
    )
    assert kinds(decide(snap(events=events, history=history))) == []


@pytest.mark.parametrize(
    "case, kw, expect",
    [
        ("five_calm_minutes_and_1gb_resume", dict(ram_available_bytes=GB), [RESUME]),
        ("ram_under_1gb_does_not_resume", dict(ram_available_bytes=GB - 1), []),
        ("ram_unknown_does_not_resume", dict(ram_available_bytes=None), []),
        ("events_unknown_does_not_resume", dict(events=None), []),
        ("not_calm_yet", dict(now=NOW - 1), []),
    ],
)
def test_resume_rules(case, kw, expect):
    history = ({"campaign_id": C, "action": "pause", "outcome": "done", "at": NOW - 300},)
    base = dict(paused=frozenset({C}), history=history)
    base.update(kw)
    assert kinds(decide(snap(**base))) == expect, case


def test_no_thirty_minutes_after_a_crash_rule():
    # A pause long ago, a give-up event 4 minutes ago: not calm, no matter how long the pause.
    history = ({"campaign_id": C, "action": "pause", "outcome": "done", "at": NOW - 3600},)
    out = decide(snap(paused=frozenset({C}), history=history, events=(give_up(9, NOW - 240),)))
    assert kinds(out) == []


HUNG = Attempt(
    C, "s1", 1, "running", hung=True, lease_fenced=True, first_lease_issued_at=NOW - 7200 - 1800
)


def test_hang_predicted_clear_is_first_lease_plus_two_hours():
    out = decide(snap(attempts=(HUNG,)))
    assert out[0].kind == REPORT_HANG and out[0].predicted_clear_at == NOW - 1800


def test_hang_reported_once():
    history = (
        {"campaign_id": C, "stage_key": "s1", "attempt": 1, "action": "report_hang"},
        {"campaign_id": C, "stage_key": "s1", "attempt": 1, "action": "recommend_end_hung"},
    )
    assert kinds(decide(snap(attempts=(HUNG,), history=history))) == []


@pytest.mark.parametrize(
    "offset, fenced, expect",
    [(0, True, True), (-1, True, False), (0, False, False), (0, None, False)],
)
def test_recommend_end_hung_boundary(offset, fenced, expect):
    attempt = Attempt(
        C,
        "s1",
        1,
        "running",
        hung=True,
        lease_fenced=fenced,
        first_lease_issued_at=NOW - 9000 - offset,
    )
    assert (RECOMMEND_END_HUNG in kinds(decide(snap(attempts=(attempt,))))) is expect


def test_hang_with_unknown_lease_time_does_nothing():
    attempt = Attempt(C, "s1", 1, "running", hung=True, lease_fenced=True)
    assert kinds(decide(snap(attempts=(attempt,)))) == []


def test_hang_blocks_only_its_own_campaign():
    out = decide(snap(campaigns=(C, "other"), attempts=(HUNG,)))
    assert all(d.campaign_id == C for d in out if d.kind != NOOP)
    assert PAUSE not in [d.kind for d in out]


# -- exit-1 rerun rule -------------------------------------------------------------------------

SHA79 = "a" * 64


def crash(
    stage="s1",
    attempt=1,
    exit_code=1,
    out_bytes=0,
    sha=EMPTY_SHA256,
    stop=True,
    exposure=False,
    campaign=C,
):
    return Attempt(
        campaign,
        stage,
        attempt,
        "failed_permanent",
        failure_code=EXIT1_FAILURE_CODE,
        exit_code=exit_code,
        stop_confirmed=stop,
        exposure_open=exposure,
        output_bytes=out_bytes,
        output_sha256=sha,
    )


def rerun_record(n, campaign=C):
    return {
        "campaign_id": campaign,
        "action": "retry",
        "rule": "exit1_identical",
        "outcome": "done",
        "stage_key": f"old{n}",
        "attempt": 1,
        "watchdog": "exit1",
    }


@pytest.mark.parametrize(
    "case, attempt, seen, history, expect",
    [
        ("exit1_empty_reruns", crash(), (), (), RERUN),
        ("exit1_seen_sha_reruns", crash(out_bytes=79, sha=SHA79), (SHA79,), (), RERUN),
        ("exit1_new_sha_reports_only", crash(out_bytes=79, sha=SHA79), (), (), REPORT),
        ("exit2_none", crash(exit_code=2), (), (), REPORT),
        ("stop_unconfirmed_none", crash(stop=None), (), (), REPORT),
        ("exposure_open_none", crash(exposure=True), (), (), REPORT),
        ("output_unknown_none", crash(out_bytes=None, sha=None), (), (), REPORT),
        ("third_crash_reports_only", crash(), (), (rerun_record(1), rerun_record(2)), REPORT),
        (
            "other_campaigns_reruns_do_not_count",
            crash(),
            (),
            (rerun_record(1, "x"), rerun_record(2, "x")),
            RERUN,
        ),
    ],
)
def test_exit1_rerun_rule(case, attempt, seen, history, expect):
    out = decide(snap(attempts=(attempt,), seen_exit1_sha256=frozenset(seen), history=history))
    assert kinds(out) == [expect], case


def test_exit1_counter_survives_restart():
    # A fresh policy call sees only the persisted audit: two reruns already done -> report only.
    history = (rerun_record(1), rerun_record(2))
    out = decide(snap(attempts=(crash(stage="s9"),), history=history))
    assert [d.kind for d in out] == [REPORT] and out[0].detail["why"] == "rerun_limit"


def test_exit1_not_handled_twice():
    history = (
        {
            "campaign_id": C,
            "stage_key": "s1",
            "attempt": 1,
            "watchdog": "exit1",
            "action": "retry",
            "rule": "exit1_identical",
            "outcome": "done",
        },
    )
    assert kinds(decide(snap(attempts=(crash(),), history=history))) == []


def test_exit1_replay_of_the_three_real_cases():
    """Empty-log crash, a 79-byte crash twice with the same sha, then a different crash."""
    history: list[dict] = []

    def tick(attempt):
        out = decide(snap(attempts=(attempt,), history=tuple(history)))
        for d in out:
            if d.kind in (RERUN, REPORT):
                history.append(
                    {
                        "campaign_id": d.campaign_id,
                        "stage_key": d.stage_key,
                        "attempt": d.detail["attempt"],
                        "watchdog": "exit1",
                        "action": "retry" if d.kind == RERUN else "report",
                        "rule": "exit1_identical" if d.kind == RERUN else None,
                        "outcome": "done" if d.kind == RERUN else "reported",
                        "output_sha256": d.detail["output_sha256"],
                    }
                )
        return out

    first = tick(crash(stage="s89-seg1"))
    assert [(d.kind, d.rerun_number) for d in first] == [(RERUN, 1)]
    second = tick(crash(stage="avail_check", out_bytes=79, sha=SHA79))
    assert [d.kind for d in second] == [REPORT]  # first sight of this output: report only
    third = tick(crash(stage="avail_check", attempt=2, out_bytes=79, sha=SHA79))
    assert [(d.kind, d.rerun_number) for d in third] == [(RERUN, 2)]
    fourth = tick(crash(stage="other", out_bytes=120, sha="b" * 64))
    assert [d.kind for d in fourth] == [REPORT]
    fifth = tick(crash(stage="again"))
    assert [d.kind for d in fifth] == [REPORT] and fifth[0].detail["why"] == "rerun_limit"


# -- replay of last night's mistakes ---------------------------------------------------------


def test_replay_last_night():
    # 503 burst, no lease lost: no pause.
    burst = tuple(Event(f"h{i}", "http_503", C, NOW - 30 * i) for i in range(10))
    assert PAUSE not in kinds(decide(snap(events=burst)))
    # 23:30: one give-up seen three times (the flapping bug): counts once, no pause.
    dup = (give_up(1, NOW - 50), give_up(1, NOW - 40), give_up(1, NOW - 30))
    assert PAUSE not in kinds(decide(snap(events=dup)))
    # Three distinct give-ups within 10 minutes: pause.
    distinct = (give_up(1, NOW - 500), give_up(2, NOW - 200), give_up(3, NOW - 10))
    out = decide(snap(events=distinct))
    assert kinds(out) == [PAUSE] and out[0].event_ids == ("g1", "g2", "g3")
    history = (
        {
            "campaign_id": C,
            "action": "pause",
            "outcome": "done",
            "at": NOW,
            "event_ids": list(out[0].event_ids),
        },
    )
    # 5 calm minutes later at RAM >= 1 GB: resume.
    later = decide(
        snap(
            now=NOW + 300,
            events=distinct,
            paused=frozenset({C}),
            history=history,
            ram_available_bytes=GB,
        )
    )
    assert kinds(later) == [RESUME]
    # The hang is reported once.
    hung = Attempt(
        C, "s1", 1, "running", hung=True, lease_fenced=True, first_lease_issued_at=NOW - 100
    )
    first = decide(snap(attempts=(hung,)))
    assert kinds(first) == [REPORT_HANG]
    seen = ({"campaign_id": C, "stage_key": "s1", "attempt": 1, "action": "report_hang"},)
    assert kinds(decide(snap(attempts=(hung,), history=seen))) == []
