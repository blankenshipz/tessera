"""The standard hosted-agent enrollment: what ``--hosted-agent`` grants, and that it works.

The scope half uses the fake HTTP of the enrollment tests. The calls half runs the real helper
against the real control app on loopback and calls the tools with the token it wrote.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp_required import require_mcp

require_mcp()

from test_agent_authority import prepared  # noqa: E402, F401
from test_enroll_local_mcp import FakeHTTP, args, helper  # noqa: E402, F401
from test_hosted_agent_tool_access import (  # noqa: E402
    EXPOSED,
    FOLD_TOOLS,
    LICENCE_POLICY,
    Agent,
    private,
)
from test_platform_agent_mcp_e2e import guard, world  # noqa: E402, F401

from tessera_agent.agent_supervisor import (  # noqa: E402
    HttpControlTransport,
    registry_from_manifest,
    warn_missing_scopes,
)
from tessera_control.hosted_agent_scopes import (  # noqa: E402
    HOST_SCOPES,
    READ_SCOPES,
    STANDARD_SCOPES,
    missing_scopes,
)

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / "docs/agent-tools/platform-agent-manifest.json").read_text())
TEMPLATE = ROOT / "deploy/remote-agent-platform/agents/chem-researcher.json"
DESTINATION = "agents.local"
# What the credential held before the research tools were added.
EARLIER = frozenset(
    """artifact:read budget:read campaign:cancel campaign:logs campaign:read campaign:submit
    context:read loop:pause model_spend:read model_spend:record notebook:read proposal:create
    proposal:read results:read snapshot:read""".split()
)
ADDED = {"data:read", "experiments:read", "review:read"}
OPT_IN = {
    "allow_experiment_proposals": {"experiments:propose"},
    "allow_observations": {"observation:create"},
    "allow_review_requests": {"review:request"},
    "allow_review_jobs": {"review:submit"},
    "allow_authority": {"authority:request", "authority:consume"},
}


def granted(args):
    fake = FakeHTTP()
    helper.enroll(args, fake.factory)
    return json.loads(fake.calls[-1][2])["external_agent"]["actions"]


@pytest.fixture
def hosted(args):
    args.hosted_agent, args.destination = True, DESTINATION
    return args


@pytest.fixture(scope="module")
def registry():
    return registry_from_manifest(MANIFEST)


# -- the scopes --------------------------------------------------------------------------------


def test_the_standard_enrollment_adds_only_read_scopes(hosted):
    actions = granted(hosted)
    assert len(actions) == len(set(actions))
    assert set(actions) == set(STANDARD_SCOPES) == EARLIER | ADDED


def test_the_read_scopes_are_exactly_those_of_the_manifests_read_tools():
    needed = {
        tool["mcp_scope"]
        for tool in MANIFEST["tools"]
        if tool["loop_callable"] and tool["available"] and tool["permission"] == "read"
    }
    in_host_scopes = {"campaign:submit", "loop:pause"}
    assert in_host_scopes <= set(HOST_SCOPES)
    assert needed - {None, *in_host_scopes} == set(READ_SCOPES)


@pytest.mark.parametrize("option", OPT_IN)
def test_each_other_write_scope_needs_its_own_option(hosted, option):
    setattr(hosted, option, True)
    assert set(granted(hosted)) == set(STANDARD_SCOPES) | OPT_IN[option]


def test_options_that_overlap_the_preset_grant_nothing_twice(hosted):
    hosted.allow_proposals = hosted.allow_campaigns = hosted.allow_loop_pause = True
    actions = granted(hosted)
    assert len(actions) == len(set(actions)) and set(actions) == set(STANDARD_SCOPES)


def test_without_the_preset_an_enrollment_is_as_narrow_as_before(args):
    args.destination = DESTINATION  # the destination alone grants nothing
    assert granted(args) == ["context:read", "proposal:read", "notebook:read"]


def test_a_peer_seat_or_an_approver_cannot_take_the_preset(hosted):
    fake = FakeHTTP()
    hosted.destination = "A2A:peer"
    with pytest.raises(helper.EnrollmentError, match="peer seat"):
        helper.enroll(hosted, fake.factory)
    hosted.destination, hosted.allow_delegated_decisions = DESTINATION, True
    with pytest.raises(helper.EnrollmentError, match="separately"):
        helper.enroll(hosted, fake.factory)
    assert fake.calls == [] and not hosted.private_dir.exists()


# -- the credential, against the real control plane ----------------------------------------------


@pytest.fixture
def enrolled(world, capsys):
    """Records to read, made by another agent; then the transport of the enrolled host."""
    agent = Agent(world)
    owner = private(world.tmp / "owner.header", "Authorization: " + world.owner["Authorization"])
    directory = world.tmp.resolve() / "host-enrollment"
    options = ["--control-url", world.served.origin, "--owner-header", str(owner.resolve())]
    options += ["--private-dir", str(directory), "--project-id", world.project]
    options += ["--destination", DESTINATION, "--hosted-agent", "--duration-minutes", "1440"]
    assert helper.main(options) == 0, capsys.readouterr().err
    token = (directory / "agent-token").read_text()
    before = agent.get("/external-agent/status")
    agent.transport = HttpControlTransport(world.served.origin, token, DESTINATION)
    agent.other = before
    return agent


def test_the_enrolled_host_calls_every_new_read_tool(enrolled):
    status = enrolled.get("/external-agent/status")
    assert set(status["actions"]) == set(STANDARD_SCOPES)
    assert status["destination"] == DESTINATION
    names = sorted(
        tool["name"]
        for tool in MANIFEST["tools"]
        if tool["loop_callable"] and tool["available"] and tool["mcp_scope"] in ADDED
        if tool["permission"] == "read"
    )
    assert len(names) == 28 and "tessera_attempt_program_status" in names
    # A review job or finding to read by id does not exist here: 404, never 403.
    absent = {
        "tessera_read_review_job": {"job_id": "missing"},
        "tessera_read_review_finding": {"finding_id": "missing"},
    }
    refused = {}
    for name in names:
        arguments = enrolled.arguments.get(name, absent.get(name, {}))
        if name == "tessera_experiments_list":
            arguments = {"type": "plan"}
        outcome = enrolled.call(name, arguments)
        if outcome.refusal is not None:
            refused[name] = outcome.http_status
    assert refused.keys() == FOLD_TOOLS | absent.keys(), refused
    assert set(refused.values()) <= {404, 409}, refused


def test_the_enrolled_host_cannot_write_beyond_its_scopes(enrolled):
    for name in (
        "tessera_experiment_propose",
        "tessera_experiment_propose_version",
        "tessera_record_observation",
        "tessera_request_authority",
        "tessera_request_review",
    ):
        assert name in EXPOSED
        assert enrolled.call(name, enrolled.arguments[name]).http_status == 403, name
    cut = {"connector_id": "local.files", "kind": "log_export"}
    for path, body in (("/data/cuts", cut), ("/data/licence-policies", LICENCE_POLICY)):
        status, _, _ = enrolled.transport.request("POST", path, body, "k" * 16)
        assert status == 403, path
    assert enrolled.transport.request("GET", "/credentials", None, None)[0] == 403
    cuts = enrolled.world.rows("SELECT count(*) AS n FROM research_data_requests")[0]["n"]
    assert cuts == 2  # the fixture's own ingest and cut


def test_enrolling_a_host_leaves_other_credentials_alone(enrolled):
    world, other = enrolled.world, enrolled.other
    row = world.rows(
        "SELECT actions_json FROM external_agent_scopes WHERE credential_id=?",
        other["credential_id"],
    )[0]
    assert json.loads(row["actions_json"]) == other["actions"]


# -- the host's warning --------------------------------------------------------------------------


class Status:
    def __init__(self, actions, status=200):
        self.answer = (status, {}, {"actions": actions})

    def request(self, method, path, body, key, headers=None):
        assert (method, path) == ("GET", "/external-agent/status")
        return self.answer


def test_the_host_names_the_scopes_its_profile_lacks(registry, capsys):
    tools = ["tessera_data_storage", "tessera_data_fold_cuts", "tessera_status", "ask_owner"]
    warn_missing_scopes(Status(sorted(EARLIER)), registry, "one", tools)
    printed = capsys.readouterr().err
    assert "one: warning: credential_scopes_missing" in printed
    assert "data:read (2 tools), experiments:read (1 tool)." in printed
    warn_missing_scopes(Status(list(STANDARD_SCOPES)), registry, "one", tools)
    warn_missing_scopes(Status([], status=503), registry, "one", tools)
    warn_missing_scopes(None, registry, "one", tools)
    assert capsys.readouterr().err == ""


def test_the_shipped_template_needs_one_opt_in_scope(registry):
    tools = json.loads(TEMPLATE.read_text())["tools"]
    assert missing_scopes(registry, tools, STANDARD_SCOPES) == {"review:submit": 1}
