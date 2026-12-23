"""`tessera campaign` verbs over routes that had no command, run against the real control API.

``ControlCli`` runs ``cli.main`` itself: only the socket is replaced, by a ``TestClient`` of the
real app. So the paths, headers, bodies, refusals and exit codes are those of a real call."""

from __future__ import annotations

import functools
import io
import json
import urllib.error
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from campaign_fixture import Env
from campaign_runner_harness import World, dump
from fastapi.testclient import TestClient
from test_campaign_wave import ARMS, configure, template

from tessera_control import agent_research_review, cli
from tessera_control.api import create_app
from tessera_control.campaign_ops_cli import CAMPAIGN_OPS, READ_ONLY_CAMPAIGN_OPS
from tessera_control.owner_identity import DELEGATION_ENV, LABEL_ENV

# One parser for every run: building it is most of the time a command takes.
_parser = functools.lru_cache(maxsize=1)(cli.parser)


class _Reply(io.BytesIO):
    status: int  # as ``http.client.HTTPResponse`` has it


class ControlCli:
    """Runs ``tessera ...`` with the owner header of ``state`` against its real control app."""

    def __init__(self, state, monkeypatch, capsys) -> None:
        self.client = TestClient(create_app(state), raise_server_exceptions=False)
        self.header = state / "owner.header"
        self.capsys = capsys
        self.requests: list[SimpleNamespace] = []
        self.failure: Exception | None = None
        monkeypatch.setattr(cli, "parser", _parser)
        monkeypatch.delenv(LABEL_ENV, raising=False)
        monkeypatch.delenv(DELEGATION_ENV, raising=False)
        monkeypatch.setattr(
            agent_research_review.urllib.request, "build_opener", lambda *a, **k: self
        )

    def open(self, request, timeout=None):
        """What ``LocalTransport`` calls on its opener."""
        url = urlsplit(request.full_url)
        self.requests.append(
            SimpleNamespace(
                method=request.method,
                path=url.path,
                query=parse_qs(url.query),
                body=None if request.data is None else json.loads(request.data),
                headers={name.lower(): value for name, value in request.header_items()},
            )
        )
        if self.failure is not None:
            raise self.failure
        response = self.client.request(
            request.method,
            url.path + (f"?{url.query}" if url.query else ""),
            content=request.data,
            headers=dict(request.header_items()),
        )
        content = _Reply(response.content)
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url, response.status_code, "refused", None, content
            )
        content.status = response.status_code
        return content

    def as_person(self, env: Env) -> None:
        """Use a person's session instead of the root owner credential."""
        env.human()
        self.header = env.state / "person.header"
        self.header.write_text("Authorization: Bearer synthetic-human-token-" + "x" * 30 + "\n")
        self.header.chmod(0o600)

    def run(self, *argv: str) -> tuple[int, dict | None, str]:
        """(exit code, the JSON document on stdout, stderr)."""
        code = cli.main([*argv, "--owner-header", str(self.header)])
        captured = self.capsys.readouterr()
        token = self.header.read_text().split()[-1]
        assert token not in captured.out + captured.err
        return code, json.loads(captured.out) if captured.out else None, captured.err

    def ok(self, *argv: str) -> dict:
        code, out, err = self.run(*argv)
        assert code == 0, (out, err)
        return out

    def refused(self, status: int, *argv: str) -> dict:
        """The refusal is on stdout as status and body, and the exit code is 1."""
        code, out, _ = self.run(*argv)
        assert (code, out["status"]) == (1, status), out
        return out["body"]

    @property
    def sent(self) -> SimpleNamespace:
        return self.requests[-1]


@pytest.fixture
def finished(tmp_path, monkeypatch, capsys):
    """A campaign that ran to success, with a receipt."""
    world = World(tmp_path)
    campaign = world.campaign(world.env.spec())
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    return world, campaign["id"], ControlCli(world.env.state, monkeypatch, capsys)


@pytest.fixture
def control(tmp_path, monkeypatch, capsys):
    env = Env(tmp_path)
    configure(env)
    return env, ControlCli(env.state, monkeypatch, capsys)


def _write(path, value) -> str:
    path.write_text(json.dumps(value))
    return str(path)


def test_a_finished_campaign_is_read_compared_and_decided(finished):
    world, campaign, control = finished
    results = control.ok("campaign", "results", "--campaign-id", campaign)
    assert (control.sent.method, control.sent.path) == (
        "GET",
        f"/campaigns/{campaign}/results-digest",
    )
    assert results["source"] == "receipt" and len(results["stages"]) == 2
    logs = control.ok("campaign", "logs", "--campaign-id", campaign)
    assert control.sent.path == f"/campaigns/{campaign}/logs"
    assert [row["stage_key"] for row in logs["attempts"]] == ["s1", "s2"]
    compared = control.ok(
        "campaign", "compare", "--campaign-id", campaign, "--baseline", "s1",
        "--intervention", "s2", "--metric", "score", "--evaluation-input", "code",
    )  # fmt: skip
    assert compared["campaign_id"] == campaign
    assert control.sent.path == f"/campaigns/{campaign}/comparison"
    assert control.sent.query == {
        "baseline": ["s1"],
        "intervention": ["s2"],
        "metric": ["score"],
        "evaluation_input": ["code"],
    }
    # A read carries neither a key nor the automation identity.
    for request in control.requests:
        assert request.method == "GET" and request.body is None
        assert not {"idempotency-key", "x-tessera-automation"} & set(request.headers)

    _decide_gate(world, campaign, control)


def _decide_gate(world, campaign, control):
    """A decision on the finished campaign, recorded as labelled automation."""
    revision = world.row("SELECT revision FROM campaigns WHERE id=?", campaign)["revision"]
    argv = (
        "campaign", "gate-decision", "--campaign-id", campaign, "--decision", "no_go",
        "--note", "too noisy",
    )  # fmt: skip
    with pytest.raises(SystemExit) as missing:  # the revision decided on is never guessed
        control.run(*argv)
    assert missing.value.code == 2
    control.ok(*argv, "--expected-revision", str(revision), "--automation-label", "ops")
    assert control.sent.path == f"/campaigns/{campaign}/gate-decision"
    assert control.sent.body == {
        "expected_revision": revision,
        "decision": "no_go",
        "note": "too noisy",
    }
    assert control.sent.headers["x-tessera-automation"] == "ops"
    control.refused(409, *argv, "--expected-revision", str(revision + 7))


def test_compare_sends_every_option_of_the_route(control):
    _, control = control
    control.refused(
        404, "campaign", "compare", "--campaign-id", "c/1", "--baseline", "a",
        "--intervention", "b", "--intervention", "c", "--metric", "m",
        "--evaluation-input", "e", "--validation-metric", "v1", "--validation-metric", "v2",
        "--test-metric", "t", "--validation-input", "vi", "--test-input", "ti",
        "--select-by", "v1", "--select-direction", "max",
    )  # fmt: skip
    assert control.sent.query == {
        "baseline": ["a"],
        "intervention": ["b", "c"],
        "metric": ["m"],
        "evaluation_input": ["e"],
        "validation_metric": ["v1", "v2"],
        "test_metric": ["t"],
        "validation_input": ["vi"],
        "test_input": ["ti"],
        "select_by": ["v1"],
        "select_direction": ["max"],
    }


def test_wave_expand_takes_options_or_a_request_file_and_stores_nothing(control, tmp_path):
    env, control = control
    project = env.project["id"]
    spec = _write(tmp_path / "template.json", template(env))
    arms = _write(tmp_path / "arms.json", ARMS)
    base = ("campaign", "wave-expand", "--project-id", project)
    found = control.ok(
        *base, "--template", spec, "--arms", arms, "--wave-label", "wave-1",
        "--seed", "0", "--seed", "1", "--mode", "campaigns",
        "--wave-budget-ceiling", "60", "--include-specs",
    )  # fmt: skip
    assert found["valid"] is True and found["campaign_count"] == 4
    assert found["wave_budget_ceiling"] == 60 and "spec" in found["campaigns"][0]
    sent = control.sent
    assert (sent.method, sent.path) == ("POST", f"/projects/{project}/campaign-waves/expand")
    assert sent.body["seeds"] == [0, 1] and sent.body["include_specs"] is True
    assert "idempotency-key" not in sent.headers
    # The whole request from one file; an option replaces the same field.
    request = _write(
        tmp_path / "request.json",
        {"template": template(env), "arms": ARMS, "wave_label": "filed", "seeds": [0]},
    )
    found = control.ok(*base, "--request", request, "--wave-label", "wave-2")
    assert (found["wave_label"], found["campaign_count"]) == ("wave-2", 2)
    assert set(control.sent.body) == {"template", "arms", "wave_label", "seeds"}
    # A wave with problems is an answer, not a failure of the dry run.
    problems = control.ok(*base, "--request", request, "--seed", "1", "--seed", "1")
    assert problems["valid"] is False and problems["errors"][0]["code"] == "seed_duplicate"
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 0


def test_wave_expand_refuses_an_unusable_file_without_a_call(control, tmp_path):
    _, control = control
    path = tmp_path / "request.json"
    for content in (None, "[1]", "not json"):
        if content is not None:
            path.write_text(content)
        code, out, err = control.run(
            "campaign", "wave-expand", "--project-id", "p", "--request", str(path)
        )
        assert (code, out, control.requests) == (1, None, []), content
        assert json.loads(err)["error"].startswith("Invalid wave request: ")


def test_wave_results_pages_the_wave(control):
    env, control = control
    project = env.project["id"]
    body = {"template": template(env), "arms": ARMS, "wave_label": "wave-1", "seeds": [0]}
    name, value = control.header.read_text().strip().split(": ", 1)
    submitted = control.client.post(
        f"/projects/{project}/campaign-waves",
        json=body,
        headers={name: value, "Idempotency-Key": "w"},
    )
    assert submitted.status_code == 201, submitted.text
    base = ("campaign", "wave-results", "--project-id", project)
    page = control.ok(*base, "--wave-label", "wave-1", "--offset", "1", "--limit", "1")
    assert (page["campaign_count"], len(page["campaigns"])) == (2, 1)
    assert control.sent.path == f"/projects/{project}/campaign-waves/wave-1/results-digest"
    assert control.sent.query == {"offset": ["1"], "limit": ["1"]}
    control.refused(404, *base, "--wave-label", "no-such-wave")
    control.refused(422, *base, "--wave-label", "wave-1", "--limit", "65")


def test_pause_and_resume_read_the_revision_unless_it_is_given(control):
    env, control = control
    campaign, _ = env.approved()
    base = ("--campaign-id", campaign["id"], "--reason", "look first")
    code, paused, err = control.run("campaign", "pause", *base)
    assert code == 0 and [r.method for r in control.requests] == ["GET", "POST"]
    sent = control.sent
    assert sent.path == f"/campaigns/{campaign['id']}/pause"
    assert sent.body == {"expected_revision": campaign["revision"], "reason": "look first"}
    assert sent.headers["x-tessera-automation"] == "tessera-cli:campaign-pause"
    # The generated key is printed, so a lost answer can be retried with it.
    assert f"idempotency-key: {sent.headers['idempotency-key']}" in err
    stale = control.refused(
        409, "campaign", "resume", *base, "--expected-revision", str(campaign["revision"])
    )
    assert "detail" in stale
    control.requests.clear()
    resumed = control.ok(
        "campaign", "resume", *base, "--expected-revision", str(paused["revision"]),
        "--idempotency-key", "resume-1",
    )  # fmt: skip
    assert [r.path for r in control.requests] == [f"/campaigns/{campaign['id']}/resume"]
    assert control.sent.headers["idempotency-key"] == "resume-1"
    assert resumed["revision"] > paused["revision"]


def test_pause_stops_when_the_revision_cannot_be_read(control):
    _, control = control
    code, out, err = control.run("campaign", "pause", "--campaign-id", "none", "--reason", "r")
    assert (code, out) == (1, None) and "current revision" in err
    assert [r.method for r in control.requests] == ["GET"]


def test_rerun_submits_a_linked_campaign(control):
    env, control = control
    campaign = env.submit()
    base = ("campaign", "rerun", "--campaign-id", campaign["id"])
    control.refused(409, *base, "--mode", "identical")  # not finished yet
    control.ok(
        "campaign", "cancel", "--campaign-id", campaign["id"], "--reason", "stop",
        "--expected-revision", str(campaign["revision"]), "--idempotency-key", "c",
    )  # fmt: skip
    made = control.ok(*base, "--mode", "identical", "--reason", "again")
    assert control.sent.path == f"/campaigns/{campaign['id']}/rerun"
    assert control.sent.body == {"mode": "identical", "reason": "again"}
    assert made["status"] == "submitted" and made["rerun"]["rerun_of"] == campaign["id"]
    # Every other option reaches the route by its own field name.
    control.run(*base, "--stage-key", "s1", "--stage-key", "s2", "--budget-cap-cents", "3")
    assert control.sent.body == {"stage_keys": ["s1", "s2"], "budget_cap_cents": 3}


def test_a_transport_failure_names_the_key_to_retry_with(control):
    _, control = control
    control.failure = TimeoutError()
    code, out, err = control.run(
        "campaign", "pause", "--campaign-id", "c", "--expected-revision", "1", "--reason", "r",
        "--idempotency-key", "k-1",
    )  # fmt: skip
    error = json.loads(err)
    assert (code, out, error["kind"], error["retryable"]) == (1, None, "timeout", True)
    assert error["error"].endswith("k-1")


def test_a_bad_label_stops_a_write_and_never_a_read(control, monkeypatch):
    env, control = control
    campaign = env.submit()["id"]
    monkeypatch.setenv(LABEL_ENV, " padded")
    control.ok("campaign", "logs", "--campaign-id", campaign)
    control.requests.clear()
    code, _, err = control.run("campaign", "pause", "--campaign-id", campaign, "--reason", "r")
    assert (code, control.requests) == (2, []) and "padded" not in err


def test_the_verb_sets_match_the_parser():
    assert READ_ONLY_CAMPAIGN_OPS < CAMPAIGN_OPS
    for action in CAMPAIGN_OPS:
        with pytest.raises(SystemExit) as shown:
            cli.parser().parse_args(["campaign", action, "--help"])
        assert shown.value.code == 0
