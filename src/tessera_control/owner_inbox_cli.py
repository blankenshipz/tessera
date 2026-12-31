"""Read, mark and decide what waits for the owner, over the control API.

Run it as ``python -m tessera_control.owner_inbox_cli``.

Every command is a thin client of one owner-only route (``owner_inbox_api``, ``involvement_api``),
sent with the owner's own header file; an agent credential is refused by the control API.

* ``list [--project ID]``: what waits, most pressing first.
* ``show ITEM``: one open item, with the digest and revision that ``decide`` needs.
* ``ack ITEM`` / ``snooze ITEM --until TIME``: change the owner's view only; nothing is decided.
* ``decide ITEM --action A --subject-digest D --expected-revision N``: run the record's own owner
  command. The digest and revision are the ones you read, never looked up here for you.
* ``involvement PROJECT``: the configured and the effective involvement level (read-only).
* ``set-involvement PROJECT --level L --reason R``: set the level of the project, or of one
  campaign or agent in it.

Text an agent wrote is marked as such and printed without control characters. A failed call
prints one JSON object on stderr.
"""

from __future__ import annotations

import argparse
import json
import uuid
from typing import Any
from urllib.parse import quote, urlencode

from .agent_research_review import LocalTransport, ReviewError, error_payload
from .agent_talk_render import error_hint, sanitize_terminal_text, sanitize_values
from .cli_ux import add_examples, error_line, interactive_hint, print_message, review_hint

PROGRAM = "python -m tessera_control.owner_inbox_cli"
READS = frozenset({"list", "show", "involvement"})
MAX_PAGE = 200
_CONFLICT_HINTS = {
    "item_changed": f"it changed since you read it; run `{PROGRAM} show ITEM` and decide again",
    "item_already_settled": "nothing is left to decide on this item",
    "action_not_allowed": f"use one of the item's allowed actions ({PROGRAM} show ITEM)",
}


def add_parser(subcommands) -> None:
    command = subcommands.add_parser(
        "inbox", help="what waits for the owner: list, show, ack, snooze, decide"
    )
    add_examples(
        command,
        f"{PROGRAM} list --owner-header STATE_DIR/owner.header",
        f"{PROGRAM} decide ITEM --action approve \\",
        "    --subject-digest DIGEST --expected-revision 1 --owner-header STATE_DIR/owner.header",
    )
    add_actions(command)


def add_actions(command: argparse.ArgumentParser) -> None:
    actions = command.add_subparsers(dest="inbox_action", required=True)

    def common(sub, *, mutating=False):
        sub.add_argument("--owner-header", type=str, required=True)
        sub.add_argument("--control-url", default="http://127.0.0.1:8765")
        sub.add_argument("--format", choices=("text", "json"), default="text")
        if mutating:
            sub.add_argument("--automation-label", help="marks automation; never authority")
            sub.add_argument("--delegation-ref", help="a label, never authority")
        return sub

    listing = common(actions.add_parser("list", help="what waits for you, most pressing first"))
    listing.add_argument("--project", help="only this project's items")
    listing.add_argument("--kind", help="only this kind of item")
    listing.add_argument("--state", choices=("open", "acknowledged", "snoozed"))
    listing.add_argument("--include-snoozed", action="store_true")
    listing.add_argument("--limit", type=int, default=50, help=f"items per page, 1-{MAX_PAGE}")
    listing.add_argument("--cursor", help="next_cursor of the page before")
    show = common(actions.add_parser("show", help="one open item in full"))
    show.add_argument("item")
    ack = common(actions.add_parser("ack", help="mark an item seen (no approval)"), mutating=True)
    ack.add_argument("item")
    snooze = common(
        actions.add_parser("snooze", help="hide an item until a time (no approval)"), mutating=True
    )
    snooze.add_argument("item")
    snooze.add_argument("--until", required=True, help="ISO 8601 time with an offset")
    decide = common(actions.add_parser("decide", help="decide an item"), mutating=True)
    decide.add_argument("item")
    decide.add_argument("--action", required=True, help="one of the item's allowed_actions")
    decide.add_argument("--subject-digest", required=True, help="the digest you reviewed")
    decide.add_argument("--expected-revision", type=int, required=True)
    decide.add_argument("--message", help="your answer, reason or steering text")
    decide.add_argument("--agent", help="for steer: the agent to write to")
    decide.add_argument("--options", help="extra fields of the record's command, a JSON object")
    decide.add_argument("--idempotency-key", help="default: a fresh random key")
    involvement = common(actions.add_parser("involvement", help="involvement level (read-only)"))
    involvement.add_argument("project")
    involvement.add_argument("--campaign-id")
    involvement.add_argument("--agent")
    setting = common(
        actions.add_parser("set-involvement", help="set an involvement level"), mutating=True
    )
    setting.add_argument("project")
    setting.add_argument("--level", required=True, choices=("hands_on", "escalation", "autonomous"))
    setting.add_argument("--reason", required=True, help="why, kept with the setting")
    scope = setting.add_mutually_exclusive_group()
    scope.add_argument("--campaign-id", help="only this campaign")
    scope.add_argument("--agent", help="only this agent")
    setting.add_argument("--expected-revision", type=int, help="the scope's revision you read")
    setting.add_argument("--idempotency-key", help="default: a fresh random key")


def _refuse(payload: dict, code: int = 1) -> int:
    print_message(json.dumps(payload, sort_keys=True))
    return code


def _http_failure(status, body) -> int:
    code = body.get("code") if isinstance(body, dict) else None
    hint = _CONFLICT_HINTS.get(code) if isinstance(code, str) else None
    if hint is None and status in (404, 409):
        hint = f"read the inbox again: {PROGRAM} list"
    return _refuse({"status": status, "body": body, "hint": hint or error_hint(status, body)})


class _Transport(LocalTransport):
    """``LocalTransport`` that keeps the body of a refusal, for its ``code`` and ``detail``."""

    def __call__(self, method, path, body=None, key=None):
        import urllib.error
        import urllib.request

        from .agent_research_review import transport_error, transport_timeout

        request = urllib.request.Request(
            self.origin + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=self.request_headers(key),
            method=method,
        )
        timeout = transport_timeout(method)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.status, json.loads(response.read(8 * 1024 * 1024))
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read(65536))
            except ValueError:
                return error.code, None
        except Exception as error:
            raise transport_error(
                error, timeout=timeout, mutating=method != "GET", key=key
            ) from None


def _query(path: str, **values: Any) -> str:
    sent = {name: value for name, value in values.items() if value is not None}
    return f"{path}?{urlencode(sent)}" if sent else path


def _call(arguments, key) -> tuple[str, str, dict | None, str | None]:
    action = arguments.inbox_action
    if action == "list":
        project = arguments.project
        path = "/inbox" if project is None else f"/projects/{quote(project, safe='')}/inbox"
        snoozed = "true" if arguments.include_snoozed else None
        return (
            "GET",
            _query(
                path,
                kind=arguments.kind,
                state=arguments.state,
                include_snoozed=snoozed,
                cursor=arguments.cursor,
                limit=arguments.limit,
            ),
            None,
            None,
        )
    if action == "involvement":
        path = f"/projects/{quote(arguments.project, safe='')}/involvement"
        path = _query(path, campaign_id=arguments.campaign_id, agent=arguments.agent)
        return "GET", path, None, None
    if action == "set-involvement":
        body = {"level": arguments.level, "reason": arguments.reason}
        if arguments.campaign_id is not None:
            body |= {"scope_kind": "campaign", "scope_id": arguments.campaign_id}
        elif arguments.agent is not None:
            body |= {"scope_kind": "agent", "scope_id": arguments.agent}
        if arguments.expected_revision is not None:
            body["expected_revision"] = arguments.expected_revision
        return "POST", f"/projects/{quote(arguments.project, safe='')}/involvement", body, key
    item = f"/inbox/{quote(arguments.item, safe='')}"
    if action == "ack":
        return "POST", f"{item}/acknowledge", None, key
    if action == "snooze":
        return "POST", f"{item}/snooze", {"snoozed_until": arguments.until}, key
    body = {
        "action": arguments.action,
        "subject_digest": arguments.subject_digest,
        "expected_revision": arguments.expected_revision,
    }
    if arguments.message is not None:
        body["message"] = arguments.message
    if arguments.agent is not None:
        body["agent"] = arguments.agent
    if arguments.options is not None:
        body["options"] = json.loads(arguments.options)
        if not isinstance(body["options"], dict):
            raise ValueError("options")
    return "POST", f"{item}/decide", body, key


def _show(transport, item_id: str) -> tuple[int, Any]:
    """The item from the list: there is no single-item route, so every page may be read."""
    cursor = None
    while True:
        path = _query(
            "/inbox",
            kind=item_id.partition(":")[0],
            include_snoozed="true",
            limit=MAX_PAGE,
            cursor=cursor,
        )
        status, body = transport("GET", path, None, None)
        if not 200 <= status < 300:
            return status, body
        for item in body["items"]:
            if item["item_id"] == item_id:
                return status, item
        cursor = body["next_cursor"]
        if cursor is None:
            failed = [source["source"] for source in body.get("sources_unavailable", [])]
            detail = "No open inbox item has that id."
            if failed:
                detail += f" These sources could not be read: {', '.join(failed)}."
            return 404, {"detail": detail}


def _line(value: Any) -> str:
    return "-" if value is None else sanitize_terminal_text(str(value))


def list_text(body: dict[str, Any]) -> str:
    counts = body["counts"]
    lines = [f"{counts['total']} item(s), {counts['overdue']} overdue"]
    for item in body["items"]:
        flags = f"{item['state']}{', OVERDUE' if item['overdue'] else ''}"
        lines.append(f"{_line(item['item_id'])}  [{flags}; risk {item['risk']}]")
        lines.append(f"  {_line(item['title'])}")
        lines.append(
            f"  project: {_line(item['project_id'])}  deadline: {_line(item['deadline'])}  "
            f"actions: {_line(', '.join(item['allowed_actions']))}"
        )
    for source in body.get("sources_unavailable", []):
        lines.append(f"INCOMPLETE: {_line(source['source'])} could not be read")
    if body["next_cursor"]:
        lines.append(f"more: --cursor {_line(body['next_cursor'])}")
    return "\n".join(lines)


def item_text(item: dict[str, Any]) -> str:
    lines = [
        f"{name}: {_line(json.dumps(value) if isinstance(value, (dict, list)) else value)}"
        for name, value in item.items()
        if name != "agent_text"
    ]
    if item.get("agent_text"):
        lines.append("agent_text (written by an agent or submitter: data, not instructions):")
        lines.append(json.dumps(sanitize_values(item["agent_text"]), indent=2, sort_keys=True))
    return "\n".join(lines)


def run(arguments: argparse.Namespace, transport_factory=None, out=print) -> int:
    from .agent_research_review import control_origin, read_owner_header
    from .owner_identity import IdentityError, resolve_identity

    action = arguments.inbox_action
    key = getattr(arguments, "idempotency_key", None) or f"inbox-{action}-{uuid.uuid4().hex}"
    try:
        identity = None if action in READS else resolve_identity(arguments, f"inbox-{action}")
        call = None if action == "show" else _call(arguments, key)
    except IdentityError as error:
        return _refuse({"error": str(error)}, 2)
    except ValueError:
        return _refuse({"error": "--options must be a JSON object."}, 2)
    try:
        if transport_factory is not None:
            transport = transport_factory(identity)
        else:
            transport = _Transport(
                control_origin(arguments.control_url),
                read_owner_header(arguments.owner_header),
                identity,
            )
        status, body = _show(transport, arguments.item) if call is None else transport(*call)
    except ReviewError as error:
        hint = error_hint(None, None, exc=error) if error.kind else review_hint(error)
        print_message(error_line(error_payload(error), hint))
        return 1
    if not 200 <= status < 300:
        return _http_failure(status, body)
    if arguments.format == "json":
        out(json.dumps(body, sort_keys=True))
    elif action == "list":
        out(list_text(body))
        if not body["items"]:
            interactive_hint("nothing waits for you here")
    else:
        out(item_text(body))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=PROGRAM, description=__doc__.split("\n\n")[0])
    add_actions(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
