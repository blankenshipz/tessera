"""A read-only failure table over campaign attempts, built from the control API's reads.

The table answers "how often do attempts fail, why, and what did it cost": rows grouped by
failure class and stage key, a per-class summary, and totals with a failure rate. It only reads
`GET /campaigns/{id}` (every attempt row) and `GET /projects/{id}/campaigns` (to find campaigns);
it never opens a database and never writes.

Definitions:

* A failed attempt has status `failed_transient`, `failed_permanent`, `unknown` or
  `refused_budget`. `succeeded` is a success. Cancelled attempts and attempts still in flight
  count in the attempt total but are neither failures nor successes.
* Minutes lost is the wall-clock from the attempt's `created_at` (its first recorded time) to its
  `updated_at` (its last recorded change, which for a finished attempt is when it ended or
  settled). The read exposes no separate started/ended times. An attempt whose times are missing,
  unparseable or run backwards counts as unknown minutes, shown apart from the sum.
* Cents spent is the sum of `settled_cents` on failed attempts. A failed attempt with no settled
  amount yet is counted as unsettled, not as zero.
* Charged attempts are those with a settled amount above 0 cents, whatever their status; a
  charged failure is a charged attempt whose status is not `succeeded` (a charged cancelled
  attempt counts). These are the reliability go rule's own numbers; 0-cent attempts are in
  neither. They sit beside the failure rate above and change none of its fields.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

FAILED_STATUSES = frozenset({"failed_transient", "failed_permanent", "unknown", "refused_budget"})
NO_CLASS = "(none recorded)"
MAX_PAGES = 50


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def attempt_minutes(attempt: dict) -> float | None:
    """Minutes from first recorded time to last recorded change; None when not computable."""
    start, end = _parse_time(attempt.get("created_at")), _parse_time(attempt.get("updated_at"))
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds() / 60.0


def _new_bucket() -> dict[str, Any]:
    return {
        "attempts": 0,
        "minutes_lost": 0.0,
        "unknown_minutes_attempts": 0,
        "cents_spent": 0,
        "unsettled_attempts": 0,
    }


def _add(bucket: dict[str, Any], attempt: dict) -> None:
    bucket["attempts"] += 1
    minutes = attempt_minutes(attempt)
    if minutes is None:
        bucket["unknown_minutes_attempts"] += 1
    else:
        bucket["minutes_lost"] += minutes
    cents = attempt.get("settled_cents")
    if isinstance(cents, int) and not isinstance(cents, bool):
        bucket["cents_spent"] += cents
    else:
        bucket["unsettled_attempts"] += 1


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    bucket["minutes_lost"] = round(bucket["minutes_lost"], 2)
    return bucket


def _charged(attempt: dict) -> bool:
    cents = attempt.get("settled_cents")
    return isinstance(cents, int) and not isinstance(cents, bool) and cents > 0


def build_failure_table(campaign_payloads: list[dict]) -> dict:
    """Aggregate the `attempts` of campaign reads (the `GET /campaigns/{id}` shape)."""
    total = succeeded = cancelled = charged = charged_failed = 0
    failed_total = _new_bucket()
    by_row: dict[tuple[str, str], dict[str, Any]] = {}
    by_class: dict[str, dict[str, Any]] = {}
    campaigns = 0
    for payload in campaign_payloads:
        if not isinstance(payload, dict):
            continue
        campaigns += 1
        for attempt in payload.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            total += 1
            status = attempt.get("status")
            if _charged(attempt):
                charged += 1
                charged_failed += status != "succeeded"
            if status == "succeeded":
                succeeded += 1
            elif status == "cancelled":
                cancelled += 1
            if status not in FAILED_STATUSES:
                continue
            failure_class = attempt.get("failure_class") or NO_CLASS
            stage = str(attempt.get("stage_key") or "")
            _add(failed_total, attempt)
            _add(by_row.setdefault((failure_class, stage), _new_bucket()), attempt)
            _add(by_class.setdefault(failure_class, _new_bucket()), attempt)
    failed = failed_total["attempts"]
    rows = [
        {"failure_class": cls, "stage_key": stage, **_finish(bucket)}
        for (cls, stage), bucket in by_row.items()
    ]
    rows.sort(key=lambda r: (-r["attempts"], r["failure_class"], r["stage_key"]))
    classes = [{"failure_class": cls, **_finish(bucket)} for cls, bucket in by_class.items()]
    classes.sort(key=lambda r: (-r["attempts"], r["failure_class"]))
    return {
        "totals": {
            "campaigns": campaigns,
            "attempts": total,
            "succeeded_attempts": succeeded,
            "cancelled_attempts": cancelled,
            "failed_attempts": failed,
            "failure_rate": round(failed / total, 4) if total else None,
            "charged_attempts": charged,
            "charged_failed": charged_failed,
            "charged_failure_rate": round(charged_failed / charged, 4) if charged else None,
            **{k: v for k, v in _finish(failed_total).items() if k != "attempts"},
        },
        "classes": classes,
        "rows": rows,
        "definitions": {
            "failed_statuses": sorted(FAILED_STATUSES),
            "minutes_lost": "created_at to updated_at of each failed attempt",
            "charged": "settled_cents > 0; a charged failure is charged and not succeeded",
        },
    }


def _table(headers: list[str], body: list[list[str]]) -> list[str]:
    widths = [
        max(len(h), *(len(r[i]) for r in body)) if body else len(h) for i, h in enumerate(headers)
    ]
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    for row in body:
        lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip())
    return lines


def _cells(bucket: dict) -> list[str]:
    return [
        str(bucket["attempts"]),
        f"{bucket['minutes_lost']:.2f}",
        str(bucket["unknown_minutes_attempts"]),
        str(bucket["cents_spent"]),
        str(bucket["unsettled_attempts"]),
    ]


_BUCKET_HEADERS = ["failed", "minutes_lost", "unknown_minutes", "cents", "unsettled"]


def render_text(table: dict) -> str:
    """The table as plain text: totals, then the per-class summary, then class and stage rows."""
    totals = table["totals"]
    rate = "n/a" if totals["failure_rate"] is None else f"{totals['failure_rate'] * 100:.1f}%"
    charged_rate = (
        "n/a"
        if totals["charged_failure_rate"] is None
        else f"{totals['charged_failure_rate'] * 100:.1f}%"
    )
    lines = [
        f"campaigns: {totals['campaigns']}  attempts: {totals['attempts']}  "
        f"succeeded: {totals['succeeded_attempts']}  cancelled: {totals['cancelled_attempts']}",
        f"failed attempts: {totals['failed_attempts']}  failure rate: {rate}",
        f"charged attempts: {totals['charged_attempts']}  "
        f"charged failed: {totals['charged_failed']}  charged failure rate: {charged_rate}",
        f"minutes lost: {totals['minutes_lost']:.2f} "
        f"(plus {totals['unknown_minutes_attempts']} attempt(s) with unknown time)  "
        f"cents spent on failed attempts: {totals['cents_spent']} "
        f"({totals['unsettled_attempts']} unsettled)",
        "minutes lost = created_at to updated_at of each failed attempt",
        "",
        "by failure class",
    ]
    lines += _table(
        ["failure_class", *_BUCKET_HEADERS],
        [[r["failure_class"], *_cells(r)] for r in table["classes"]],
    )
    lines += ["", "by failure class and stage"]
    lines += _table(
        ["failure_class", "stage_key", *_BUCKET_HEADERS],
        [[r["failure_class"], r["stage_key"], *_cells(r)] for r in table["rows"]],
    )
    return "\n".join(lines)


def add_failure_table_parser(actions: Any, common: Callable[..., None]) -> None:
    """Register `campaign failure-table` on the campaign subparsers."""
    sub = actions.add_parser(
        "failure-table",
        help="read-only table of failed attempts by failure class and stage, with minutes lost",
    )
    sub.add_argument(
        "--campaign-id", action="append", default=[], help="a campaign to read (repeatable)"
    )
    sub.add_argument("--project-id", help="read this project's campaigns (newest first)")
    sub.add_argument("--limit", type=int, default=50, help="most campaigns to read (default 50)")
    sub.add_argument("--since", help="with --project-id: keep campaigns created at or after this")
    sub.add_argument("--until", help="with --project-id: keep campaigns created before this")
    sub.add_argument("--format", choices=("text", "json"), default="text")
    common(sub, mutating=False)


def _error(message: str) -> int:
    print(json.dumps({"error": message}, sort_keys=True), file=sys.stderr)
    return 2


def _list_campaign_ids(arguments, transport) -> list[str] | int:
    """Page the project's campaigns, keeping those created in [since, until), up to the limit."""
    bounds = []
    for name in ("since", "until"):
        raw = getattr(arguments, name, None)
        parsed = _parse_time(raw) if raw else None
        if raw and parsed is None:
            return _error(f"--{name} must be an ISO-8601 timestamp")
        bounds.append(parsed)
    since, until = bounds
    project = quote(arguments.project_id, safe="")
    page = max(1, min(arguments.limit, 200))
    found: list[str] = []
    offset = 0
    for _ in range(MAX_PAGES):
        status, body = transport(
            "GET", f"/projects/{project}/campaigns?offset={offset}&limit={page}", None, None
        )
        if not (200 <= status < 300 and isinstance(body, dict)):
            print(json.dumps({"status": status, "body": body}, sort_keys=True))
            return 1
        rows = [r for r in body.get("campaigns") or [] if isinstance(r, dict)]
        for row in rows:
            created = _parse_time(row.get("created_at"))
            if (since or until) and created is None:
                continue
            if (since and created < since) or (until and created >= until):
                continue
            # The list is newest first: a campaign submitted between two pages shifts the rows, so
            # one can appear again on the next page.
            if isinstance(row.get("id"), str) and row["id"] not in found:
                found.append(row["id"])
                if len(found) >= arguments.limit:
                    return found
        if len(rows) < page:
            break
        offset += page
    return found


def run_failure_table(arguments: argparse.Namespace, transport: Callable) -> int:
    """Read each campaign over the control API and print the failure table."""
    if arguments.limit < 1:
        return _error("--limit must be at least 1")
    ids = list(arguments.campaign_id or [])
    if arguments.project_id:
        listed = _list_campaign_ids(arguments, transport)
        if isinstance(listed, int):
            return listed
        ids += [i for i in listed if i not in ids]
    if not ids:
        return _error("give --campaign-id or --project-id")
    payloads = []
    for campaign_id in ids:
        status, body = transport("GET", f"/campaigns/{quote(campaign_id, safe='')}", None, None)
        if not (200 <= status < 300 and isinstance(body, dict)):
            print(
                json.dumps(
                    {"status": status, "body": body, "campaign_id": campaign_id}, sort_keys=True
                )
            )
            return 1
        payloads.append(body)
    table = build_failure_table(payloads)
    table["campaign_ids"] = ids
    if arguments.format == "json":
        print(json.dumps(table, indent=2, sort_keys=True))
    else:
        print(render_text(table))
    return 0
