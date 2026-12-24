"""`tessera campaign status` against the real control API: what each stream holds, the exit codes,
and that nothing else about the campaign verbs changes.

The harness is the one of ``test_cli_campaign_ops``: ``cli.main`` runs, only the socket is
replaced."""

# ruff: noqa: F811 - the imported fixtures are used by their names

from __future__ import annotations

import json
import shlex

import pytest
from test_campaign_status_docs import COMMAND, commands
from test_cli_campaign_ops import control, finished  # noqa: F401

from tessera_control import campaign_status_guide, cli
from tessera_control.owner_identity import LABEL_ENV

SUMMARY_KEYS = {
    "campaign_id",
    "status",
    "state",
    "revision",
    "as_of",
    "headline",
    "reasons",
    "next_steps",
    "needs_you",
    "stages",
    "budget",
}
STAGE_KEYS = {"stage_key", "status", "state", "attempts_used", "text", "next_step"}
# What a second read of an unchanged campaign may answer differently: the clock.
CLOCK = {
    "as_of",
    "age_seconds",
    "renewed_age_seconds",
    "expires_in_seconds",
    "expired",
    "heartbeat_age_seconds",
    "heartbeat_stale",
}


def steady(value):
    """An answer without the fields that move with the clock."""
    if isinstance(value, dict):
        return {key: steady(item) for key, item in value.items() if key not in CLOCK}
    return [steady(item) for item in value] if isinstance(value, list) else value


def flat(text: str) -> str:
    """The summary on one line, with its continued commands joined as a shell would."""
    return " ".join(text.replace("\\\n", " ").split())


def status(control, campaign: str, *options: str):
    return control.run("campaign", "status", "--campaign-id", campaign, *options)


def direct(control, path: str) -> dict:
    """The route's own answer, without the CLI."""
    name, value = control.header.read_text().strip().split(": ", 1)
    response = control.client.get(path, headers={name: value})
    assert response.status_code == 200, response.text
    return response.json()


# --- one campaign -----------------------------------------------------------------------------


def test_a_submitted_campaign_names_its_approval(control):
    env, control = control
    campaign = env.submit()
    cid = campaign["id"]
    code, out, err = status(control, cid)
    assert code == 0
    # Two reads for the summary, then the one that is printed.
    assert [r.path for r in control.requests] == [
        f"/campaigns/{cid}",
        f"/campaigns/{cid}/stage-status",
        f"/campaigns/{cid}/stage-status",
    ]
    assert steady(out) == steady(direct(control, f"/campaigns/{cid}/stage-status"))
    assert err.startswith(f"Campaign {cid}  NEEDS_YOU  (revision {campaign['revision']}, ")
    assert "waiting for a person to approve" in err
    assert (
        f"tessera campaign approve --campaign-id {cid} "
        f"--expected-spec-digest {campaign['spec_digest']}"
    ) in flat(err)
    assert err.splitlines()[-1] == f"Full record: tessera campaign get --campaign-id {cid}"


def test_a_paused_campaign_names_resume(control):
    env, control = control
    cid = env.approved()[0]["id"]
    running = status(control, cid)
    assert running[0] == 0 and f"Campaign {cid}  RUNNING" in running[2]
    assert "campaign resume" not in running[2]
    control.ok("campaign", "pause", "--campaign-id", cid, "--reason", "private words")
    code, out, err = status(control, cid)
    assert (code, out["paused"], out["status"]) == (0, True, "running")
    assert f"Campaign {cid}  PAUSED" in err
    assert f'tessera campaign resume --campaign-id {cid} --reason "..."' in flat(err)
    assert "private words" not in err


def test_a_finished_campaign_names_its_results(finished):
    _, cid, control = finished
    code, out, err = status(control, cid)
    assert code == 0 and [s["status"] for s in out["stages"]] == ["succeeded", "succeeded"]
    assert f"Campaign {cid}  SUCCEEDED" in err and "Stages (2 of 2 finished):" in err
    assert f"tessera campaign results --campaign-id {cid}" in flat(err)
    assert "Needs you:" not in err


def test_the_summary_can_be_json_or_nothing(finished):
    _, cid, control = finished
    code, plain, err = status(control, cid, "--summary", "none")
    assert (code, err) == (0, "")
    assert [r.path for r in control.requests] == [f"/campaigns/{cid}/stage-status"]
    code, out, err = status(control, cid, "--summary", "json")
    assert code == 0 and steady(out) == steady(plain)
    assert err.count("\n") == 1
    summary = json.loads(err)
    assert set(summary) == SUMMARY_KEYS
    assert (summary["campaign_id"], summary["state"]) == (cid, "succeeded")
    assert [stage["stage_key"] for stage in summary["stages"]] == ["s1", "s2"]
    assert all(set(stage) == STAGE_KEYS for stage in summary["stages"])
    assert set(summary["budget"]) == {"cap_cents", "held_cents", "settled_cents"}


# --- refusals and faults ----------------------------------------------------------------------


def test_an_unknown_campaign_is_refused_as_for_other_reads(control):
    _, control = control
    code, out, err = status(control, "cmp_example")
    logs = control.run("campaign", "logs", "--campaign-id", "cmp_example")
    assert (code, out["status"]) == (1, 404)
    assert (code, out) == logs[:2]
    lines = err.splitlines()
    # The refusal itself, then the CLI's hint line for a missing item (short errors with hints).
    assert lines[0].startswith("No readable campaign has that id.")
    assert "tessera campaign list --project-id" in lines[0]
    assert len(lines) == 2 and lines[1].startswith("hint: ")
    # `--summary none` leaves out the summary; the refusal's one-line hint is still printed.
    none_code, none_out, none_err = status(control, "cmp_example", "--summary", "none")
    assert (none_code, none_out) == (code, out)
    assert none_err.splitlines() == [lines[1]]


def test_an_unreachable_service_fails_as_for_other_reads(control):
    _, control = control
    control.failure = TimeoutError()
    code, out, err = status(control, "cmp_example")
    # The summary's first read fails, then the printed one, which alone decides the outcome.
    assert [r.path for r in control.requests] == [
        "/campaigns/cmp_example",
        "/campaigns/cmp_example/stage-status",
    ]
    note, error = err.splitlines(keepends=True)
    assert note == "status summary unavailable (timeout)\n"
    assert (code, out, error) == control.run("campaign", "logs", "--campaign-id", "cmp_example")
    assert (code, out) == (1, None) and json.loads(error)["kind"] == "timeout"


@pytest.mark.parametrize("lost", ["", "/stage-status"])
def test_a_lost_summary_read_does_not_fail_the_printed_one(control, monkeypatch, lost):
    env, control = control
    cid = env.submit()["id"]
    _, plain, _ = status(control, cid, "--summary", "none")
    served, failed = control.open, []

    def once(request, timeout=None):
        if not failed and request.full_url.endswith(f"/campaigns/{cid}{lost}"):
            failed.append(request.full_url)
            raise TimeoutError
        return served(request, timeout)

    monkeypatch.setattr(control, "open", once)
    code, out, err = status(control, cid)
    assert len(failed) == 1 and (code, steady(out)) == (0, steady(plain))
    assert err == "status summary unavailable (timeout)\n"


def test_a_summary_fault_changes_neither_stdout_nor_the_exit_code(control, monkeypatch):
    env, control = control
    cid = env.submit()["id"]
    _, plain, _ = status(control, cid, "--summary", "none")

    def broken(*_):
        raise KeyError("private detail")

    monkeypatch.setattr(campaign_status_guide, "summarize_campaign", broken)
    code, out, err = status(control, cid)
    assert (code, steady(out)) == (0, steady(plain))
    assert err == "status summary unavailable (KeyError)\n"


@pytest.mark.parametrize("subject", [(), ("--campaign-id", "c", "--project-id", "p")])
def test_exactly_one_subject_is_required(control, subject):
    _, control = control
    with pytest.raises(SystemExit) as refused:
        control.run("campaign", "status", *subject)
    assert refused.value.code == 2 and control.requests == []


# --- a project --------------------------------------------------------------------------------


def test_a_project_is_one_line_per_campaign(control):
    env, control = control
    waiting, running = env.submit()["id"], env.approved()[0]["id"]
    project = ("--project-id", env.project["id"])
    code, out, err = control.run("campaign", "status", *project)
    assert code == 0 and out == control.ok("campaign", "list", *project)
    lines = {line.split()[0]: line for line in err.splitlines()}
    assert len(err.splitlines()) == 2 and set(lines) == {waiting, running}
    assert lines[waiting].startswith(f"{waiting}  NEEDS_YOU  Submitted")
    assert lines[running].startswith(f"{running}  RUNNING  ")
    page = (*project, "--offset", "1", "--limit", "1")
    control.requests.clear()
    code, out, err = control.run("campaign", "status", *page)
    assert code == 0 and out == control.ok("campaign", "list", *page)
    assert len(out["campaigns"]) == len(err.splitlines()) == 1
    assert err.startswith(out["campaigns"][0]["id"])
    # The summary's read, the printed one and the one of `list` ask for the same page.
    assert [(r.path, r.query) for r in control.requests] == [
        (f"/projects/{env.project['id']}/campaigns", {"offset": ["1"], "limit": ["1"]})
    ] * 3


# --- it only reads, and the other verbs stay as they were -------------------------------------


def test_status_only_reads_and_ignores_a_bad_label(control, monkeypatch):
    env, control = control
    cid = env.approved()[0]["id"]

    def stored():
        row = env.query("SELECT * FROM campaigns WHERE id=?", cid)[0]
        return dict(row), env.query("SELECT count(*) AS n FROM events")[0]["n"]

    before = stored()
    monkeypatch.setenv(LABEL_ENV, " padded")
    assert status(control, cid)[0] == 0
    assert control.run("campaign", "status", "--project-id", env.project["id"])[0] == 0
    assert len(control.requests) == 5
    for request in control.requests:
        assert request.method == "GET" and request.body is None
        assert not {"idempotency-key", "x-tessera-automation"} & set(request.headers)
    assert stored() == before


def test_the_other_reads_still_print_only_json(finished):
    world, cid, control = finished
    reads = (
        ("get", "--campaign-id", cid),
        ("logs", "--campaign-id", cid),
        ("list", "--project-id", world.env.project["id"]),
    )

    def answers():
        found = [control.run("campaign", *read) for read in reads]
        assert [(code, err) for code, _, err in found] == [(0, "")] * len(reads)
        return [steady(out) for _, out, _ in found]

    before = answers()
    assert before == [
        steady(direct(control, path))
        for path in (
            f"/campaigns/{cid}",
            f"/campaigns/{cid}/logs",
            f"/projects/{world.env.project['id']}/campaigns?offset=0&limit=50",
        )
    ]
    assert status(control, cid)[0] == 0
    assert answers() == before


# --- the guidance names real commands ---------------------------------------------------------


def test_every_command_in_the_guidance_parses():
    parser = cli.parser()
    values = {
        "campaign_id": "cmp_example",
        "rerun_id": "cmp_example_rerun",
        "project_id": "project_example",
        "spec_digest": "d" * 64,
        "stage_key": "train",
        "revision": 14,
        "attempt": 2,
    }
    hint = campaign_status_guide.explain_refusal(404, None)
    found = [*commands(), COMMAND.search(hint)[0]]
    verbs = set()
    for command in found:
        line = command.format_map(values).replace("<grant-revision>", "7")
        program, *argv = shlex.split(line)
        parsed = parser.parse_args([*argv, "--owner-header", "owner.header"])
        assert (program, parsed.command) == ("tessera", "campaign")
        verbs.add(parsed.campaign_action)
    assert {"approve", "cancel", "resume", "rerun", "results", "list"} <= verbs
