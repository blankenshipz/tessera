"""``tessera salad-trueup``: the Salad settlement true-up over the control API.

A thin client of the four human routes. It decides nothing: the control service checks the
principal, the policy mode, the owner enablement, the latch and the period, and answers
``settlement_policy_off`` while the policy is off. Amounts are whole cents (integers).
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

TRUEUPS_PATH = "/salad/settlement/trueups"
ENABLEMENT_PATH = "/salad/settlement/release-enablement"
LATCH_ACK_PATH = "/salad/settlement/latch/ack"
STATUS_PATH = "/salad/settlement/status"


def add_commands(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "salad-trueup",
        help="record a Salad billed total, enable release, acknowledge the latch or read "
        "status (refused while the Salad settlement policy is off)",
    )
    actions = command.add_subparsers(dest="trueup_action", required=True)

    def common(sub: argparse.ArgumentParser, *, mutating: bool) -> None:
        sub.add_argument("--owner-header", type=Path, required=True)
        sub.add_argument("--control-url", default="http://127.0.0.1:8765")
        if mutating:
            sub.add_argument(
                "--idempotency-key",
                help="reuse only to retry the identical request (default: a fresh random key)",
            )

    record = actions.add_parser("record", help="record the billed total of one closed period")
    record.add_argument("--billing-scope", required=True, help="the Salad organization billed")
    record.add_argument("--period-start", required=True, help="ISO-8601 time with an offset")
    record.add_argument("--period-end", required=True, help="ISO-8601 time with an offset")
    record.add_argument(
        "--gross-usage-cents",
        required=True,
        type=int,
        help="usage for the period before credits or discounts, in whole cents",
    )
    record.add_argument("--source-reference", required=True, help="where the total was read")
    record.add_argument(
        "--evidence-digest", required=True, help="sha256 (hex) of the saved bill or export"
    )
    common(record, mutating=True)
    for name, text in (
        ("enable", "record the owner enablement of true-up release"),
        ("ack", "acknowledge the mismatch latch after reviewing the bill"),
    ):
        sub = actions.add_parser(name, help=text)
        sub.add_argument("--project-id", required=True, help="project whose log records it")
        sub.add_argument("--reason", required=True, help="recorded on the audit event")
        common(sub, mutating=True)
    common(
        actions.add_parser("status", help="mode, enablement, latch and accepted periods"),
        mutating=False,
    )


def build_request(arguments: argparse.Namespace) -> tuple[str, str, dict[str, Any] | None]:
    """The (method, path, body) of one action; no I/O."""
    action = arguments.trueup_action
    if action == "record":
        return (
            "POST",
            TRUEUPS_PATH,
            {
                "billing_scope": arguments.billing_scope,
                "period_start": arguments.period_start,
                "period_end": arguments.period_end,
                "gross_usage_cents": arguments.gross_usage_cents,
                "source_reference": arguments.source_reference,
                "evidence_digest": arguments.evidence_digest,
            },
        )
    if action in ("enable", "ack"):
        path = ENABLEMENT_PATH if action == "enable" else LATCH_ACK_PATH
        return "POST", path, {"project_id": arguments.project_id, "reason": arguments.reason}
    return "GET", STATUS_PATH, None


def run(arguments: argparse.Namespace, transport: Any = None) -> int:
    """Send one request and print the control service's JSON answer. 0 only on success."""
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        read_owner_header,
    )

    class Transport(LocalTransport):
        """Relays the control service's refusal body so the closed code is visible."""

        def __call__(self, method, path, body=None, key=None):
            import urllib.error
            import urllib.request

            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(
                self.origin + path, data=data, headers=self.request_headers(key), method=method
            )
            try:
                with self.opener.open(request, timeout=30) as response:
                    return response.status, json.loads(response.read(1048577))
            except urllib.error.HTTPError as error:
                try:
                    return error.code, json.loads(error.read(65536))
                except ValueError:
                    return error.code, None
            except Exception:
                raise ReviewError("Control service unreachable or refused") from None

    method, path, body = build_request(arguments)
    key = None
    if method == "POST":
        key = arguments.idempotency_key or "salad-trueup-" + uuid.uuid4().hex
    try:
        if transport is None:
            transport = Transport(
                control_origin(arguments.control_url), read_owner_header(arguments.owner_header)
            )
        status, answer = transport(method, path, body, key)
    except ReviewError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps({"status": status, "response": answer}, indent=2, sort_keys=True))
    return 0 if 200 <= status < 300 else 1
