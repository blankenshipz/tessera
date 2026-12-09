"""Module tools on the registry-wrapped routes (ADR 0201): module reads without a cursor are
admitted with a ``cursor_unsupported`` warning, a cursor echoed only in ``X-Tessera-Cursor``
counts as a body echo, ``data_class_out`` is carried and echoed, ``preview_commit`` is honoured
per entry, ``self_approval`` passes through as an escalation, and only registry refusals gain a
``code`` field. Synthetic data only."""

from __future__ import annotations

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.agent_tool_preview import Evaluation
from tessera_control.api import create_app
from tessera_control.store import Conflict
from tessera_control.tool_registry import (
    ReadReply,
    Refusal,
    RunToolset,
    ToolRefused,
    platform_registry,
    refusal_kind,
)
from tessera_control.tool_registry_platform import PROGRAM_DOCUMENT_MANIFEST

MODULE = "example.research"


def _read_entry(name, **overrides):
    return {
        "name": name,
        "method": "GET",
        "path": f"/example-module/{name}",
        "permission": "read",
        "loop_callable": True,
        "input_schema": {"type": "object"},
        "mutates": False,
        "idempotent": True,
        "idempotency_key_required": False,
        "refusal_codes": ["not_found"],
        **overrides,
    }


def _write_entry(name, **overrides):
    return {
        "name": name,
        "method": "POST",
        "path": f"/example-module/{name}",
        "permission": "propose",
        "loop_callable": True,
        "input_schema": {"type": "object"},
        "mutates": True,
        "idempotent": True,
        "idempotency_key_required": True,
        "refusal_codes": ["self_approval"],
        **overrides,
    }


class LockAdapter:
    """A module's preview/commit adapter: commits are kept in memory, keyed by idempotency key."""

    name = "example_lock_commit"

    def __init__(self):
        self.done: dict[str, dict] = {}
        self.refuse_commit_with: str | None = None

    def evaluate(self, ctx, arguments):
        return Evaluation({"lock": arguments.get("lock")}, f"Locks {arguments.get('lock')}.")

    def already_committed(self, ctx, key):
        return key in self.done

    def commit(self, ctx, arguments, key):
        if key in self.done:
            return 200, self.done[key]
        if self.refuse_commit_with:
            raise ToolRefused(self.refuse_commit_with, "You proposed this version yourself.")
        self.done[key] = {"locked": arguments.get("lock"), "by": ctx.principal["id"]}
        return 201, self.done[key]


class World:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.app = create_app(self.env.state)
        self.client = TestClient(self.app)
        self.headers = {
            "Authorization": (self.env.state / "owner.header").read_text().strip().split(": ", 1)[1]
        }
        self.project = self.env.project["id"]
        self.seen: list = []
        self.replies: dict = {}
        self.adapter = LockAdapter()
        registry = platform_registry(self.app)
        registry.register_manifest(
            {
                "manifest_version": 2,
                "module": MODULE,
                "tools": [
                    _read_entry("example_judge", data_class_out="private"),
                    _read_entry("example_run_read", as_of_cursor="accepts_and_echoes"),
                    _write_entry("example_lock_commit", preview_commit=True),
                    _write_entry("example_score_propose"),
                ],
            },
            handlers={
                "example_judge": self._handle("example_judge"),
                "example_run_read": self._handle("example_run_read"),
                "example_lock_commit": self.adapter,
                "example_score_propose": lambda call: None,
            },
        )
        self.registry = registry
        self.app.state.tool_registry = registry

    def _handle(self, name):
        def handler(call):
            self.seen.append(call)
            return self.replies.get(name, {"verdict": "pass", "rows": [1, 2]})

        return handler

    def post(self, name, verb, body, key=None):
        headers = dict(self.headers)
        if key is not None:
            headers["Idempotency-Key"] = key
        return self.client.post(
            f"/projects/{self.project}/agent-tools/{name}/{verb}", json=body, headers=headers
        )


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# -- reads ------------------------------------------------------------------------------------


def test_a_module_read_without_cursor_support_is_admitted_with_a_warning(world):
    response = world.post("example_judge", "read", {"arguments": {"id": "x"}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["output"] == {"verdict": "pass", "rows": [1, 2]}  # the module body, unchanged
    assert body["as_of_cursor"] is None
    assert [w["code"] for w in body["warnings"]] == ["cursor_unsupported"]
    assert body["data_class_out"] == "private"  # carried from the entry, for the data rules
    call = world.seen[-1]
    assert call.principal["id"] == world.env.owner["id"]  # the authenticated principal
    assert call.project_id == world.project and call.as_of_cursor is None
    pinned = world.post("example_judge", "read", {"arguments": {}, "as_of_cursor": "rev_1"})
    assert pinned.status_code == 200
    assert "not applied" in pinned.json()["warnings"][0]["detail"]
    assert world.seen[-1].as_of_cursor is None  # never passed to a read that cannot honour it


def test_a_cursor_echoed_only_in_the_header_counts_as_a_body_echo(world):
    world.replies["example_run_read"] = ReadReply(
        {"runs": ["r1"]}, {"X-Tessera-Cursor": "rev_" + "a" * 32}
    )
    head = world.post("example_run_read", "read", {"arguments": {}})
    assert head.status_code == 200, head.text
    assert head.json()["as_of_cursor"] == "rev_" + "a" * 32
    assert head.json()["output"] == {"runs": ["r1"]}  # the body stays byte-compatible
    assert head.json()["warnings"] == []
    pinned = world.post(
        "example_run_read", "read", {"arguments": {}, "as_of_cursor": "rev_" + "a" * 32}
    )
    assert pinned.status_code == 200 and pinned.json()["as_of_cursor"] == "rev_" + "a" * 32
    assert world.seen[-1].as_of_cursor == "rev_" + "a" * 32
    world.replies["example_run_read"] = {"runs": ["r1"], "as_of_cursor": "rev_" + "a" * 32}
    body_echo = world.post(
        "example_run_read", "read", {"arguments": {}, "as_of_cursor": "rev_" + "a" * 32}
    )
    assert body_echo.json()["as_of_cursor"] == "rev_" + "a" * 32


@pytest.mark.parametrize(
    "reply",
    [
        ReadReply({"runs": []}, {"x-tessera-cursor": "rev_" + "b" * 32}),  # another cursor
        ReadReply({"runs": []}),  # echoes none although a cursor was asked for
        ReadReply({"as_of_cursor": "rev_" + "a" * 32}, {"X-Tessera-Cursor": "rev_" + "c" * 32}),
    ],
)
def test_a_read_not_served_at_the_asked_cursor_refuses(world, reply):
    world.replies["example_run_read"] = reply
    response = world.post(
        "example_run_read", "read", {"arguments": {}, "as_of_cursor": "rev_" + "a" * 32}
    )
    assert response.status_code == 409
    assert response.json()["code"] == "cursor_unavailable"


def test_a_mutating_tool_is_not_served_by_read(world):
    response = world.post("example_score_propose", "read", {"arguments": {}})
    assert response.status_code == 409 and response.json()["code"] == "invalid_request"


def test_the_toolset_lists_cursor_unsupported_warnings(world):
    built = RunToolset.build(
        world.registry, ["example_judge", "example_run_read", "tessera_get_campaign"]
    )
    assert set(built.warnings) == {"example_judge"}
    assert built.warnings["example_judge"][0].code == "cursor_unsupported"
    response = world.client.post(
        "/agent-tools/toolset",
        json={"names": ["example_judge", "example_run_read"]},
        headers=world.headers,
    )
    assert response.status_code == 200, response.text
    assert (
        response.json()["catalog_digest"]
        == RunToolset.build(world.registry, ["example_judge", "example_run_read"]).catalog_digest
    )
    assert response.json()["warnings"]["example_judge"][0]["code"] == "cursor_unsupported"
    tools = {tool["name"]: tool for tool in response.json()["tools"]}
    assert tools["example_judge"]["data_class_out"] == "private"


def test_the_program_document_reads_do_not_claim_cursor_support(world):
    for tool in PROGRAM_DOCUMENT_MANIFEST["tools"]:
        if tool["permission"] == "read":
            assert tool["as_of_cursor"] == "none"
            assert "cursor_unavailable" not in tool["refusal_codes"]
            assert world.registry.spec(tool["name"]).entry.as_of_cursor == "none"


# -- per-entry preview/commit and escalations ---------------------------------------------------


def test_preview_commit_is_honoured_per_module_entry(world):
    plain = world.post("example_score_propose", "preview", {"arguments": {}})
    assert plain.status_code == 409 and plain.json()["code"] == "invalid_request"
    preview = world.post("example_lock_commit", "preview", {"arguments": {"lock": "split-1"}})
    assert preview.status_code == 200, preview.text
    digest = preview.json()["preview_digest"]
    assert digest and preview.json()["data_class_out"] == "private_derived"
    done = world.post(
        "example_lock_commit",
        "commit",
        {"arguments": {"lock": "split-1"}, "preview_digest": digest},
        key="lock-1",
    )
    assert done.status_code == 201, done.text
    assert done.json()["result"]["locked"] == "split-1"
    assert done.json()["data_class_out"] == "private_derived"


def test_self_approval_passes_through_unchanged_as_an_escalation(world):
    world.adapter.refuse_commit_with = "self_approval"
    digest = world.post("example_lock_commit", "preview", {"arguments": {"lock": "own"}}).json()[
        "preview_digest"
    ]
    refused = world.post(
        "example_lock_commit",
        "commit",
        {"arguments": {"lock": "own"}, "preview_digest": digest},
        key="lock-own",
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "self_approval"
    assert refused.json()["escalation"] is True
    assert refusal_kind("self_approval") == "escalation"
    assert refusal_kind("budget_exceeded") == "refusal"
    assert Refusal("self_approval", "d").as_dict() == {
        "code": "self_approval",
        "detail": "d",
        "escalation": True,
    }
    assert Refusal("preview_stale", "d").as_dict() == {"code": "preview_stale", "detail": "d"}


# -- the error body's code field ----------------------------------------------------------------


class CodedConflict(Conflict):
    code = "comparison_refused"


def test_only_registry_refusals_gain_a_code_field(world):
    def ordinary():
        raise CodedConflict("An ordinary refusal.")

    def registry_refusal():
        raise ToolRefused("tool_not_allowed", "Not an agent tool.")

    world.app.add_api_route("/synthetic-ordinary", ordinary, methods=["GET"])
    world.app.add_api_route("/synthetic-registry", registry_refusal, methods=["GET"])
    plain = world.client.get("/synthetic-ordinary", headers=world.headers)
    assert plain.status_code == 409 and plain.json() == {"detail": "An ordinary refusal."}
    coded = world.client.get("/synthetic-registry", headers=world.headers)
    assert coded.status_code == 409
    assert coded.json() == {"detail": "Not an agent tool.", "code": "tool_not_allowed"}
    # A store refusal relayed by a registry route keeps its detail and gains a code.
    missing = world.post("tessera_get_campaign", "read", {"arguments": {"campaign_id": "nope"}})
    assert missing.status_code == 404 and missing.json()["code"] == "not_found"
