"""The owner inbox commands: paging, hints, safe text and options.

A scripted transport stands in for the control API: no network, no store.
"""

from __future__ import annotations

import argparse
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from tessera_control import owner_inbox_cli as cli

RUN = "python -m tessera_control.owner_inbox_cli"
DECIDE = ("decide", "campaign_approval:c1", "--action", "approve", "--subject-digest", "d1",
          "--expected-revision", "3")  # fmt: skip


def _item(name, **over):
    return {
        "item_id": f"campaign_approval:{name}",
        "title": "Approve campaign",
        "state": "open",
        "overdue": False,
        "risk": "low",
        "project_id": "p1",
        "deadline": None,
        "allowed_actions": ["approve", "cancel"],
        "agent_text": None,
        **over,
    }


def _page(*items, cursor=None, failed=()):
    return 200, {
        "items": list(items),
        "next_cursor": cursor,
        "counts": {"total": len(items), "overdue": 0, "by_kind": {}},
        "sources_unavailable": [{"source": name} for name in failed],
    }


class Script:
    """Answers each call with the next step and keeps what was sent."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def __call__(self, method, path, body=None, key=None):
        self.calls.append((method, path, body, key))
        return self.steps.pop(0)

    def queries(self):
        return [parse_qs(urlsplit(path).query) for _, path, _, _ in self.calls]


def _run(transport, *args):
    parser = argparse.ArgumentParser()
    cli.add_actions(parser)
    printed = []
    arguments = parser.parse_args([*args, "--owner-header", "/unused"])
    code = cli.run(arguments, transport_factory=lambda identity: transport, out=printed.append)
    return code, "\n".join(printed)


# -- show --------------------------------------------------------------------------------------


def test_show_reads_pages_until_it_finds_the_item():
    script = Script(
        _page(_item("a"), cursor="after-a"),
        _page(_item("b"), cursor="after-b"),
        _page(_item("c"), cursor="never-read"),
    )
    code, printed = _run(script, "show", "campaign_approval:c", "--format", "json")
    assert code == 0 and json.loads(printed)["item_id"] == "campaign_approval:c"
    queries = script.queries()
    assert [query.get("cursor") for query in queries] == [None, ["after-a"], ["after-b"]]
    for query in queries:
        assert query["kind"] == ["campaign_approval"] and query["include_snoozed"] == ["true"]


def test_show_names_the_unread_sources_when_no_page_has_the_item(capsys):
    script = Script(_page(_item("a"), cursor="more"), _page(_item("b"), failed=["campaigns"]))
    code, printed = _run(script, "show", "campaign_approval:missing")
    assert (code, printed, len(script.calls)) == (1, "", 2)
    refused = json.loads(capsys.readouterr().err)
    assert refused["status"] == 404 and "campaigns" in refused["body"]["detail"]
    assert refused["hint"] == f"read the inbox again: {RUN} list"


# -- hints -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "hint"),
    [
        (404, None, f"{RUN} list"),
        (409, None, f"{RUN} list"),
        (409, "item_changed", f"{RUN} show ITEM"),
        (409, "action_not_allowed", f"{RUN} show ITEM"),
        (409, "item_already_settled", "nothing is left to decide"),
    ],
)
def test_a_refusal_keeps_its_body_and_says_what_to_do(capsys, status, code, hint):
    body = {"detail": "refused", **({"code": code} if code else {})}
    exit_code, printed = _run(Script((status, body)), *DECIDE)
    assert (exit_code, printed) == (1, "")
    refused = json.loads(capsys.readouterr().err)
    assert (refused["status"], refused["body"]) == (status, body)
    assert hint in refused["hint"]


def test_help_names_only_the_runnable_command(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    shown = " ".join(capsys.readouterr().out.split())
    assert f"usage: {RUN}" in shown and "tessera inbox" not in shown
    parser = argparse.ArgumentParser()
    cli.add_parser(parser.add_subparsers())
    with pytest.raises(SystemExit):
        parser.parse_args(["inbox", "--help"])
    shown = capsys.readouterr().out
    assert f"{RUN} list" in shown and f"{RUN} decide" in shown and "tessera inbox" not in shown


# -- text an agent wrote -----------------------------------------------------------------------


def test_control_characters_are_never_printed():
    hostile = "\x1b[31mred\x1b[0m\x07\x00\rnext\nline"
    item = _item("a", title=hostile, agent_text={"question": hostile, "options": [hostile]})
    for script, args in (
        (Script(_page(item)), ("list",)),
        (Script(_page(item)), ("show", "campaign_approval:a")),
    ):
        code, printed = _run(script, *args)
        assert code == 0 and "red" in printed
        assert not any(ord(char) < 32 and char != "\n" for char in printed), args
        assert not any(line.startswith(("next", "line")) for line in printed.splitlines()), args


# -- options -----------------------------------------------------------------------------------


def test_options_are_sent_as_an_object():
    script = Script((200, {"settled": True}))
    options = '{"grant_id": "g1", "accept_impact": true}'
    code, _ = _run(script, *DECIDE, "--options", options, "--idempotency-key", "k1")
    assert code == 0
    ((method, path, body, key),) = script.calls
    assert (method, path, key) == ("POST", "/inbox/campaign_approval%3Ac1/decide", "k1")
    assert body == {
        "action": "approve",
        "subject_digest": "d1",
        "expected_revision": 3,
        "options": {"grant_id": "g1", "accept_impact": True},
    }


def test_options_are_left_out_when_not_given():
    script = Script((200, {"settled": True}))
    assert _run(script, *DECIDE)[0] == 0
    assert "options" not in script.calls[0][2]


@pytest.mark.parametrize("options", ["{not json", "[1, 2]", "3", "null"])
def test_options_that_are_no_object_are_refused_before_any_call(capsys, options):
    script = Script()
    assert _run(script, *DECIDE, "--options", options) == (2, "")
    assert script.calls == []
    assert json.loads(capsys.readouterr().err) == {"error": "--options must be a JSON object."}
