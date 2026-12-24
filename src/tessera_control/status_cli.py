"""``tessera status``: one plain-words, read-only view of a project (ADR 0295).

It reads only existing control routes with the caller's credential: the campaign list, each
active campaign's report and concurrency limits, the Salad slot ledger, the open stuck-campaign
findings and (owner only) ``/operator/health``. It writes nothing and calls no provider. Every
route is optional: a refused or missing read becomes a ``notices`` line, never a failure of the
whole view. ``--watch`` re-reads on an interval and prints only when the view changed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .cli_ux import (
    add_examples,
    error_line,
    print_hint,
    print_message,
    review_hint,
    status_hint,
    transport_hint,
)

TERMINAL = frozenset({"succeeded", "stopped", "failed", "cancelled"})
LIST_LIMIT = 200  # the campaigns list route's largest page
# Paging bound: 50 pages of 200 = 10,000 campaigns. Past it the view says the list was cut short.
LIST_MAX_PAGES = 50

_HOLDER_WORDS = {
    "live_route": "running",
    "unknown_unreconciled": "its outcome was never confirmed",
    "open_frame_no_live_attempt": "the safety service still has its billing window open, with no "
    "live run",
}

_DEFER_WORDS = {
    "executor_capacity_stale": "the cloud executor stopped reporting its capacity",
    "executor_capacity_unreadable": "the cloud executor's capacity could not be read",
    "guardian_open_frames_unreadable": "the cloud safety service's load could not be read",
    "guardian_capacity_stale": "the cloud safety service's last reading is old",
}

_BINDING_WORDS = {
    "control_width": "the platform's cloud width",
    "executor_route_limit": "the cloud executor's limit",
    "guardian_frame_limit": "the cloud safety service's limit",
}

_STUCK_WORDS = {
    "campaign_blocked": ("is blocked", "read why it stopped, then resume or cancel it"),
    "blocked_past_bound": (
        "has been blocked on an unconfirmed run past its time bound",
        "reconcile the named run, or cancel the campaign",
    ),
    "salad_slot_mismatch": (
        "the cloud slot count disagrees with the executor or safety service",
        "compare the slot holders with the executor and safety service",
    ),
    "delegation_lapsed": ("is paused: its delegated approval lapsed", "re-approve the delegation"),
    "attempt_outcome_unknown": (
        "has a run whose outcome is unknown",
        "reconcile that run",
    ),
    "stale_execution_lease": (
        "has a run whose lease expired",
        "reconcile or cancel that run's grant",
    ),
    "runner_lease_stale": (
        "has no live campaign runner",
        "check the campaign runner service",
    ),
    "no_progress": ("has not changed for a long time", "check cloud capacity, or cancel it"),
    "heavy_stage_on_local": (
        "is running a heavy stage on the local machine",
        "check the cloud credential or profile",
    ),
    "heavy_stage_refused_local": (
        "has a heavy stage waiting because local runs are refused",
        "restore cloud capacity or allow a local run",
    ),
}

_RECONCILE_COMMAND = (
    "tessera campaign reconcile-unclaimed-attempts --campaign-id {c} --dry-run (then without "
    "--dry-run); if it refuses, tessera campaign reconcile-retryable --grant-id <the run's "
    "grant> --expected-revision <its revision>"
)
# The operator command for a finding the automatic step leaves to a person (ADR 0295 addendum).
_STUCK_COMMANDS = {
    "attempt_outcome_unknown": _RECONCILE_COMMAND,
    "blocked_past_bound": _RECONCILE_COMMAND,
    "stale_execution_lease": _RECONCILE_COMMAND,
    "campaign_blocked": "tessera campaign get --campaign-id {c}, then resume it or "
    "tessera campaign cancel --campaign-id {c} --expected-revision <its revision> --reason ...",
}

_ACTION_WORDS = {
    "acted": "the automatic step ran {command}",
    "would_act": "the automatic step (dry run) would run {command}",
    "refused": "the automatic step did not act ({reason})",
    "record_only": "left for a person ({reason})",
}

# ADR 0304 addendum: a stage held for its operator config or credential version (read from the
# stage-status route), and a stuck finding raised for such a hold past 30 minutes.
_HOLD_WORDS = {
    "operator_config_stale": (
        "waiting on operator config",
        "a person restores the file or restarts control (tessera serve) to apply it",
    ),
    "credential_version_mismatch": (
        "waiting on credential version",
        "a person updates the profile's credential_version and restarts control",
    ),
}
_HOLD_STUCK_WORDS = {
    "operator_config_stale": (
        "has a stage held on a changed operator config",
        "restart control to apply the changed file, or undo the change",
    ),
    "credential_version_mismatch": (
        "has a stage held on a credential version mismatch",
        "update the profile's credential_version to the enrolled version, then restart control",
    ),
}

_WAIT_WORDS = {
    "submitted": ("waiting for approval", "a person approves its plan"),
    "blocked": ("blocked", "reconcile the run it is waiting on, or cancel it"),
    "paused_delegation_lapsed": (
        "paused: its delegated approval lapsed",
        "re-approve the delegation",
    ),
    "stopping": ("stopping", "nothing; it finishes on its own"),
    "cancel_requested": ("being cancelled", "nothing; it finishes on its own"),
}


def human_duration(seconds: float | int | None) -> str | None:
    """45 s, 12 min, 3 h 5 min, 2 days 4 h."""
    if seconds is None:
        return None
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        hours, minutes = divmod(s // 60, 60)
        return f"{hours} h" + (f" {minutes} min" if minutes else "")
    days, rest = divmod(s, 86400)
    hours = rest // 3600
    return f"{days} day{'s' if days != 1 else ''}" + (f" {hours} h" if hours else "")


def _dollars(cents: Any) -> str | None:
    return None if not isinstance(cents, int) else f"${cents / 100:.2f}"


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _age(now: datetime, value: Any) -> int | None:
    parsed = _parse(value)
    return None if parsed is None else int((now - parsed).total_seconds())


# --- reading ---------------------------------------------------------------------------------


def gather(transport: Callable[..., tuple[int, Any]], project_id: str) -> dict[str, Any]:
    """Every read the view needs; a failed read is recorded in ``errors`` and left ``None``."""
    data: dict[str, Any] = {
        "project_id": project_id,
        "campaigns": None,
        "campaign_list": {"complete": False, "pages": 0, "reason": None},
        "reports": {},
        "limits": {},
        "pending": {},
        "holds": {},
        "slots": None,
        "stuck": None,
        "health": None,
        "errors": [],
    }
    project = quote(project_id, safe="")

    def read(what: str, path: str) -> Any:
        try:
            status, body = transport("GET", path, None, None)
        except Exception as error:  # noqa: BLE001 - one unreachable read must not hide the rest
            entry = {"read": what, "error": type(error).__name__}
            if getattr(error, "kind", None):  # timeout / refused / unreachable / bad_body
                entry["kind"] = error.kind
            data["errors"].append(entry)
            return None
        if not 200 <= status < 300 or not isinstance(body, dict):
            data["errors"].append({"read": what, "status": status})
            return None
        return body

    data["campaigns"], data["campaign_list"] = _read_all_campaigns(read, project)
    data["slots"] = read("cloud slots", f"/projects/{project}/salad-slots")
    known = {c.get("id"): c for c in data["campaigns"] or [] if isinstance(c, dict)}
    # A slot holder's campaign may be terminal and older than the listing window: read it.
    for holder in _holders(data["slots"]):
        cid = holder.get("campaign_id")
        if isinstance(cid, str) and cid not in known:
            body = read("campaign", f"/campaigns/{quote(cid, safe='')}")
            if body is not None:
                known[cid] = body
                if data["campaigns"] is not None:
                    data["campaigns"].append(body)
    for cid, campaign in known.items():
        if not isinstance(cid, str) or campaign.get("status") in TERMINAL:
            continue
        path = f"/campaigns/{quote(cid, safe='')}"
        data["reports"][cid] = read("campaign report", path + "/report?detail=false")
        data["limits"][cid] = read("campaign limits", path + "/concurrency-limits")
        # ADR 0302: a running campaign with no stage in progress may be waiting for a person
        # (a source assessment before any attempt exists); only the campaign view lists that.
        if campaign.get("status") == "running" and not (
            _stage_counts(data["reports"][cid]) or {}
        ).get("in_progress"):
            pending = campaign.get("pending_human_approval")
            if pending is None:
                pending = (read("campaign", path) or {}).get("pending_human_approval")
            data["pending"][cid] = pending if isinstance(pending, list) else None
            # ADR 0304 addendum: a stage held for its operator config or credential version.
            stages = (read("campaign stages", path + "/stage-status") or {}).get("stages")
            data["holds"][cid] = _open_holds(stages)
    data["stuck"] = read("stuck findings", f"/projects/{project}/campaign-stuck?status=open")
    # Only a report that carries a settlement mode (the Salad settlement policy is not off)
    # leads to the true-up status read; with the policy off nothing extra is requested.
    if any(
        isinstance(r, dict) and "settlement_mode" in ((r.get("campaign") or {}).get("cost") or {})
        for r in data["reports"].values()
    ):
        data["settlement"] = read("settlement true-up status", "/salad/settlement/status")
    data["health"] = read("platform health", "/operator/health")
    return data


def _read_all_campaigns(
    read: Callable[[str, str], Any], project: str
) -> tuple[list[Any] | None, dict[str, Any]]:
    """Page through the whole campaigns list (``offset``/``limit``, newest first).

    A short page ends the list. A failed or malformed page, or reaching ``LIST_MAX_PAGES``,
    leaves the list incomplete: the campaigns read so far are kept and ``reason`` says why
    (``read_failed``, ``malformed`` or ``page_limit``), so the view never claims "no active
    campaigns" from a partial list.

    A project with exactly ``LIST_MAX_PAGES`` x ``LIST_LIMIT`` campaigns (50 x 200) ends on
    a full last page, so it is reported as ``page_limit`` (incomplete) although nothing was
    missed; the cap cannot tell, and reporting incomplete is the safe direction.

    Paging by offset can return a campaign twice when rows shift between pages; a campaign id
    seen on an earlier page is not added again (the first copy is kept). Entries without a
    string id are kept as they are.
    """
    campaigns: list[Any] = []
    seen: set[str] = set()
    pages = 0
    reason: str | None = "page_limit"
    while pages < LIST_MAX_PAGES:
        path = f"/projects/{project}/campaigns?offset={pages * LIST_LIMIT}&limit={LIST_LIMIT}"
        listing = read("campaigns", path)
        if listing is None:
            reason = "read_failed"  # read() already recorded the status or error
            break
        page = listing.get("campaigns")
        if not isinstance(page, list):
            reason = "malformed"
            break
        pages += 1
        for campaign in page:
            key = campaign.get("id") if isinstance(campaign, dict) else None
            if isinstance(key, str):
                if key in seen:
                    continue
                seen.add(key)
            campaigns.append(campaign)
        if len(page) < LIST_LIMIT:
            reason = None
            break
    listed = {"complete": reason is None, "pages": pages, "reason": reason}
    return (campaigns if pages else None), listed


def _open_holds(stages: Any) -> list[dict[str, Any]] | None:
    """Each stage's open operator holds from the stage-status view, oldest first."""
    if not isinstance(stages, list):
        return None
    out = []
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        for hold in stage.get("operator_holds") or []:
            if isinstance(hold, dict) and hold.get("kind") in _HOLD_WORDS:
                out.append({**hold, "stage_key": stage.get("stage_key")})
    return sorted(out, key=lambda h: str(h.get("since") or ""))


def _hold_detail(hold: dict[str, Any]) -> str:
    """The parenthesis after a hold's state: the changed file(s), or the version labels."""
    if hold.get("kind") == "operator_config_stale":
        files = [str(f) for f in hold.get("files") or []]
        if not files:
            return "restart control to apply the changed operator config"
        noun = "file" if len(files) == 1 else "files"
        return f"restart control to apply the changed {noun}: {', '.join(files)}"
    return (
        f"the profile pins version {hold.get('pinned_version')}, the enrolled version is "
        f"{hold.get('version')}"
    )


def _holders(slots: Any) -> list[dict[str, Any]]:
    if not isinstance(slots, dict):
        return []
    out: list[dict[str, Any]] = []
    for provider in slots.get("providers") or []:
        if isinstance(provider, dict):
            out.extend(h for h in provider.get("held") or [] if isinstance(h, dict))
    return out


# --- building the view -----------------------------------------------------------------------


def _campaign_name(campaign: dict[str, Any], report: dict[str, Any] | None) -> str:
    name = ((report or {}).get("campaign") or {}).get("name")
    return str(name or campaign.get("name") or campaign.get("id") or "a campaign")


def _stage_counts(report: dict[str, Any] | None) -> dict[str, int] | None:
    stages = (report or {}).get("stages")
    if not isinstance(stages, list):
        return None
    counts: dict[str, int] = {}
    for stage in stages:
        if isinstance(stage, dict):
            state = str(stage.get("state") or "unknown")
            counts[state] = counts.get(state, 0) + 1
    return counts


def _losses(report: dict[str, Any] | None) -> dict[str, int] | None:
    """Failed stages, and earlier attempts that failed and were retried at no stage loss."""
    stages = (report or {}).get("stages")
    if not isinstance(stages, list):
        return None
    failed = sum(1 for s in stages if isinstance(s, dict) and s.get("state") == "failed")
    retried = sum(
        max(0, int(s.get("attempts") or 0) - 1)
        for s in stages
        if isinstance(s, dict) and s.get("retried_because")
    )
    losses = {"failed_stages": failed, "retried_attempts": retried}
    requeued = sum(int(s.get("first_step_requeues") or 0) for s in stages if isinstance(s, dict))
    if requeued:
        # ADR 0308: present only when the opt-in first-step requeue acted.
        losses["first_step_requeues"] = requeued
    return losses


def _salad_in_flight(limits: dict[str, Any] | None) -> dict[str, Any] | None:
    salad = ((limits or {}).get("in_flight") or {}).get("salad")
    return salad if isinstance(salad, dict) else None


def _campaign_entry(
    campaign: dict[str, Any],
    report: dict[str, Any] | None,
    limits: dict[str, Any] | None,
    now: datetime,
    pending: list[Any] | None = None,
    holds: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    status = str(campaign.get("status") or "unknown")
    hold = (holds or [None])[0]
    held_for = None
    sources = [
        item
        for item in pending or []
        if isinstance(item, dict) and item.get("kind") == "source_assessment"
    ]
    counts = _stage_counts(report)
    running = (counts or {}).get("in_progress", 0)
    state, why, unblock = "waiting", None, None
    waiting = campaign.get("waiting") or ((report or {}).get("campaign") or {}).get("waiting")
    if status in _WAIT_WORDS:
        state, unblock = _WAIT_WORDS[status]
        why = ((report or {}).get("campaign") or {}).get("why")
    elif waiting:
        state, why = "waiting", "its start time has not come yet"
        unblock = "nothing; it starts on its own"
    elif status == "running" and running:
        state = "running"
    elif status == "running" and sources:
        state = "waiting for source review"
        stages = ", ".join(sorted({str(item.get("stage_key")) for item in sources}))
        why = f"stage {stages} needs a person to assess its study source"
        unblock = "a person assesses the source (supported lets the stage start)"
    elif status == "running" and hold is not None:
        state, unblock = _HOLD_WORDS[hold["kind"]]
        state = f"{state} ({_hold_detail(hold)})"
        held_for = hold.get("age_seconds")
        why = f"stage {hold.get('stage_key')} has waited {human_duration(held_for) or 'a while'}"
        if len(holds or []) > 1:
            why += f" (and {len(holds or []) - 1} more held)"
    elif status == "running":
        salad = _salad_in_flight(limits)
        if salad and salad.get("defer_reason"):
            why = _DEFER_WORDS.get(salad["defer_reason"], "cloud capacity cannot be read")
            unblock = "the executor or safety service reports again"
        elif salad and salad.get("free_slots") == 0:
            held = salad.get("held_slots")
            binding = _BINDING_WORDS.get(str(salad.get("binding_limit")), "a limit")
            why = "no free cloud slot" + (f" ({held} held, at {binding})" if held else "")
            unblock = "a held cloud slot is freed (see the slots below)"
        elif limits and limits.get("binding_layer") and _at_limit(limits):
            why = f"its {limits['binding_layer']} concurrency limit is reached"
            unblock = "a running stage finishes, or a person raises the limit"
        else:
            why = "nothing is running right now; the next pass decides"
            unblock = "the campaign runner's next pass"
    else:
        state = status
    cost = ((report or {}).get("campaign") or {}).get("cost") or {}
    line = f"{_campaign_name(campaign, report)}: {state}"
    if state == "running":
        line += f" ({running} stage{'s' if running != 1 else ''})"
    if why:
        line += f", because {why}"
    if unblock:
        line += f". Unblocks when: {unblock}"
    age = _age(now, campaign.get("updated_at"))
    return {
        "campaign_id": campaign.get("id"),
        "name": _campaign_name(campaign, report),
        "status": status,
        "state": state,
        "why": why,
        "unblocks": unblock,
        "stages": counts,
        "losses": _losses(report),
        "spend": {
            "spent_cents": cost.get("spent_cents"),
            "held_cents": cost.get("held_cents"),
            "cap_cents": cost.get("cap_cents"),
            **(
                {"estimated_spent_cents": cost["estimated_spent_cents"]}
                if "estimated_spent_cents" in cost
                else {}
            ),
        },
        "last_change_seconds": age,
        "hold": None
        if hold is None
        else {
            "kind": hold.get("kind"),
            "stage_key": hold.get("stage_key"),
            "waited_seconds": held_for,
            "since": hold.get("since"),
        },
        "line": line,
    }


def _at_limit(limits: dict[str, Any]) -> bool:
    layer = limits.get("binding_layer")
    for entry in limits.get("layers") or []:
        if isinstance(entry, dict) and entry.get("layer") == layer:
            value, used = entry.get("value"), entry.get("in_use")
            return isinstance(value, int) and isinstance(used, int) and used >= value
    return False


def _holder_entry(
    holder: dict[str, Any],
    campaigns: dict[str, dict[str, Any]],
    names: dict[str, str],
    now: datetime,
    width: Any,
) -> dict[str, Any]:
    reason = str(holder.get("reason") or "unknown")
    cid = holder.get("campaign_id")
    campaign = campaigns.get(cid) or {}
    name = names.get(cid) or str(cid or "an unknown campaign")
    stage = holder.get("stage_key") or "an unknown stage"
    age = holder.get("age_seconds")
    if not isinstance(age, int):
        age = _age(now, holder.get("held_since") or holder.get("since"))
    age_basis = "held for"
    if age is None and campaign:
        age, age_basis = _age(now, campaign.get("updated_at")), "campaign last changed"
    age_text = human_duration(age)
    status = campaign.get("status")
    words = _HOLDER_WORDS.get(reason, reason.replace("_", " "))
    line = f"{name}, stage {stage}: {words}"
    next_step = holder.get("next_step")
    if reason == "unknown_unreconciled" and status in TERMINAL:
        of = f" of {width}" if isinstance(width, int) else ""
        line = (
            f"A cloud slot is held by an unconfirmed run of campaign {name} ({status}), "
            f"stage {stage}"
            + (f", {age_basis} {age_text}" if age_text else "")
            + f". It takes 1{of} slots though nothing runs."
        )
        next_step = next_step or (
            "a person reconciles that run (tessera campaign reconcile-retryable on its grant, or "
            "tessera campaign reconcile-unclaimed-attempts); if both refuse, it needs a platform "
            "fix"
        )
    elif reason == "unknown_unreconciled":
        next_step = next_step or "reconcile that run (it may still be settling)"
        if age_text:
            line += f" ({age_basis} {age_text})"
    elif reason == "open_frame_no_live_attempt":
        next_step = next_step or "it frees when the safety service settles the stop"
        if age_text:
            line += f" ({age_basis} {age_text})"
    elif age_text and age_basis == "held for":
        line += f" ({age_text})"
    if next_step:
        line += f" Next step: {next_step}"
    return {
        "campaign_id": cid,
        "campaign": name,
        "campaign_status": status,
        "stage": holder.get("stage_key"),
        "reason": reason,
        "age_seconds": age,
        "next_step": next_step,
        "line": line,
    }


def _slots_entry(
    slots: Any, campaigns: dict[str, dict[str, Any]], names: dict[str, str], now: datetime
) -> dict[str, Any] | None:
    if not isinstance(slots, dict):
        return None
    providers = [p for p in slots.get("providers") or [] if isinstance(p, dict)]
    if not providers:
        return {"line": "No cloud provider is registered.", "holders": []}
    entry = providers[0]
    limits = entry.get("limits") or {}
    width = limits.get("control_width")
    widths = _width_entry(limits)
    held = entry.get("held") or []
    elsewhere = entry.get("held_elsewhere") or {}
    total = len(held) + sum(v for v in elsewhere.values() if isinstance(v, int))
    free = entry.get("free_slots")
    line = f"Cloud slots: {total} held"
    if isinstance(width, int):
        line += f" of {width}"
    if isinstance(free, int):
        line += f", {free} free"
    if entry.get("binding_limit"):
        line += f" (bound by {_BINDING_WORDS.get(entry['binding_limit'], entry['binding_limit'])})"
    if entry.get("defer_reason"):
        line += "; new starts wait: " + _DEFER_WORDS.get(entry["defer_reason"], "unreadable")
    holders = [_holder_entry(h, campaigns, names, now, width) for h in held if isinstance(h, dict)]
    other = [
        f"{count} held by other projects ({_HOLDER_WORDS.get(reason, reason)})"
        for reason, count in sorted(elsewhere.items())
    ]
    return {
        "held": total,
        "width": width,
        "free": free,
        "binding": entry.get("binding_limit"),
        "holders": holders,
        "elsewhere": other,
        "line": line,
        "widths": widths,
    }


def _width_entry(limits: dict[str, Any]) -> dict[str, Any] | None:
    """The three width caps and the routes that can really run at once (ADR 0349), from the
    slot read above; None when none of them is known."""
    from .route_width import effective_width

    def cap(name: str, key: str) -> Any:
        block = limits.get(name)
        return block.get(key) if isinstance(block, dict) else None

    report = effective_width(
        limits.get("control_width"), cap("executor", "max"), cap("guardian", "max_open_frames")
    )
    if report["effective"] is None:
        return None
    unknown = {"control": "no limit set", "executor": "not reported", "guardian": "not reported"}
    words = {"control": "platform", "executor": "cloud executor", "guardian": "safety service"}
    parts = [
        f"{words[name]} {unknown[name] if report[name] is None else report[name]}" for name in words
    ]
    # A cap nobody reported may be lower: the minimum of the others is then only an upper bound.
    amount = f"{report['effective']}" if report["complete"] else f"at most {report['effective']}"
    line = f"Cloud width: {amount} at once ({', '.join(parts)})"
    if len(report["bound_by"]) < 3:
        line += "; set by the " + " and the ".join(words[name] for name in report["bound_by"])
    return {**report, "line": line}


def _stuck_entries(stuck: Any, names: dict[str, str], now: datetime) -> list[dict[str, Any]]:
    findings = (stuck or {}).get("findings") if isinstance(stuck, dict) else None
    out = []
    for f in findings or []:
        if not isinstance(f, dict):
            continue
        code = str(f.get("code") or "")
        what, step = _STUCK_WORDS.get(code, (code.replace("_", " "), "inspect it"))
        evidence = f.get("evidence") if isinstance(f.get("evidence"), dict) else {}
        if code == "no_progress" and evidence.get("operator_hold") in _HOLD_STUCK_WORDS:
            what, step = _HOLD_STUCK_WORDS[evidence["operator_hold"]]
        name = names.get(f.get("campaign_id")) or f.get("campaign_id") or "the platform"
        since = human_duration(_age(now, f.get("first_seen_at")))
        line = f"{name}" + (f", stage {f['stage_key']}" if f.get("stage_key") else "")
        line += f" {what}" + (f" (seen for {since})" if since else "")
        line += f". Next step: {step}"
        command = _STUCK_COMMANDS.get(code)
        if command and f.get("campaign_id"):
            command = command.format(c=f["campaign_id"])
            line += f". Command: {command}"
        action = f.get("last_action") if isinstance(f.get("last_action"), dict) else None
        if action and action.get("outcome") in _ACTION_WORDS:
            words = _ACTION_WORDS[action["outcome"]].format(
                command=action.get("command") or "a reconcile",
                reason=str(action.get("reason") or "no reason recorded").replace("_", " "),
            )
            line += f". Automatic: {words}"
        out.append(
            {
                "finding_id": f.get("id"),
                "campaign_id": f.get("campaign_id"),
                "code": code,
                "state": f.get("state"),
                "first_seen_seconds": _age(now, f.get("first_seen_at")),
                "command": command,
                "last_action": action,
                "line": line,
            }
        )
    return out


def _health_entry(health: Any) -> dict[str, Any] | None:
    if not isinstance(health, dict):
        return None
    alerts = [a for a in health.get("alerts") or [] if isinstance(a, dict)]
    words = [
        str(a.get("code", "")).replace("_", " ")
        + (f" for {a['subject']}" if isinstance(a.get("subject"), str) and a["subject"] else "")
        + f" ({a.get('severity', 'warning')})"
        for a in alerts
    ]
    status = health.get("status")
    line = "Platform health: " + (", ".join(words) if words else str(status or "no alerts"))
    config = health.get("operator_config")
    if isinstance(config, dict) and config.get("status") == "stale":
        names = [str(n) for n in config.get("stale_files") or [] if isinstance(n, str)]
        broken = [str(n) for n in config.get("fix_first_files") or [] if isinstance(n, str)]
        launch = [str(n) for n in config.get("launch_only_files") or [] if isinstance(n, str)]
        restart = [n for n in broken if n not in launch]
        line += f"; launches held on changed operator config ({', '.join(names) or 'unnamed'}):"
        if broken:
            # serve exits 2 on a removed, unreadable or invalid file it loads at start; the
            # executor config is not loaded then, so only launches cannot proceed on it.
            reasons = []
            if restart:
                reasons.append(f"a restart now would fail ({', '.join(restart)})")
            if launch:
                reasons.append(f"launches cannot proceed on it ({', '.join(launch)})")
            line += (
                f" fix or restore the named file(s) first; {'; '.join(reasons)}."
                " Then restart control (tessera serve) or undo the change"
            )
        else:
            line += " restart control (tessera serve) to apply it, or undo the change"
    entry = {"status": status, "alerts": alerts, "line": line}
    services = _services_entry(health.get("service_liveness"))
    return entry if services is None else {**entry, "services": services}


def _services_entry(liveness: Any) -> dict[str, Any] | None:
    """Each agent service's liveness status, or ``None`` when control reports none. No ages, so
    ``--watch`` prints on a change only."""
    services = liveness.get("services") if isinstance(liveness, dict) else None
    if not isinstance(services, dict):
        return None
    statuses = {
        str(name): str(report.get("status", "unknown"))
        for name, report in services.items()
        if isinstance(report, dict)
    }
    if not statuses:
        return None
    words = ", ".join(f"{n} {s.replace('_', ' ')}" for n, s in statuses.items())
    return {"statuses": statuses, "line": "Agent services: " + words}


_LIST_GAP_WORDS = {
    "read_failed": "a page could not be read",
    "malformed": "a page had no campaign list",
    "page_limit": "stopped after {pages} pages of {limit}",
}


def _campaign_list_entry(data: dict[str, Any]) -> dict[str, Any]:
    """Whether every campaign was read; an incomplete list carries a plain-words line."""
    listed = data.get("campaign_list")
    if not isinstance(listed, dict):  # a caller that built ``data`` itself, without paging
        listed = {"complete": data.get("campaigns") is not None, "pages": None, "reason": None}
    entry = {
        "complete": bool(listed.get("complete")),
        "pages": listed.get("pages"),
        "reason": listed.get("reason"),
    }
    if not entry["complete"]:
        why = _LIST_GAP_WORDS.get(entry["reason"] or "", "it could not be read").format(
            pages=entry["pages"], limit=LIST_LIMIT
        )
        entry["line"] = (
            f"Campaign list incomplete ({why}): active campaigns may be missing from this view."
        )
    return entry


def build_view(data: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    listed = [c for c in data.get("campaigns") or [] if isinstance(c, dict)]
    campaigns = {c.get("id"): c for c in listed}
    reports = data.get("reports") or {}
    limits = data.get("limits") or {}
    names = {cid: _campaign_name(c, reports.get(cid)) for cid, c in campaigns.items()}
    active = [
        _campaign_entry(
            c,
            reports.get(c.get("id")),
            limits.get(c.get("id")),
            now,
            (data.get("pending") or {}).get(c.get("id")),
            (data.get("holds") or {}).get(c.get("id")),
        )
        for c in listed
        if c.get("status") not in TERMINAL
    ]
    spent = [a["spend"]["spent_cents"] for a in active]
    held = [a["spend"]["held_cents"] for a in active]
    caps = [a["spend"]["cap_cents"] for a in active]
    campaign_list = _campaign_list_entry(data)
    notices = []
    for error in data.get("errors") or []:
        if error.get("read") == "platform health" and error.get("status") == 403:
            notices.append("platform health needs the owner credential; skipped")
        else:
            detail = error.get("status") or error.get("error")
            notices.append(f"could not read {error.get('read')} ({detail})")
    return {
        "schema": "tessera.status.v1",
        "project_id": data.get("project_id"),
        "as_of": now.isoformat(timespec="seconds"),
        "campaigns": active,
        "campaign_list": campaign_list,
        "spend": {
            "spent_cents": sum(v for v in spent if isinstance(v, int)),
            "held_cents": sum(v for v in held if isinstance(v, int)),
            "cap_cents": sum(v for v in caps if isinstance(v, int)),
            "complete": all(isinstance(v, int) for v in spent + caps),
        },
        "slots": _slots_entry(data.get("slots"), campaigns, names, now),
        "stuck": _stuck_entries(data.get("stuck"), names, now),
        "health": _health_entry(data.get("health")),
        "notices": notices,
        **({"settlement": _settlement_entry(data["settlement"])} if "settlement" in data else {}),
    }


def _settlement_entry(status: Any) -> dict[str, Any] | None:
    """The true-up latch and the oldest estimate not yet covered by a true-up, if read."""
    if not isinstance(status, dict):
        return None
    latched = status.get("latched") is True
    oldest = status.get("oldest_untrued_stop_at")
    line = f"Salad settlement: mode {status.get('mode')}"
    line += (
        ", true-up mismatch LATCHED"
        + (f" ({status['latched_reason']})" if status.get("latched_reason") else "")
        + "; no release until a person acknowledges it"
        if latched
        else ", no mismatch latch"
    )
    line += (
        f"; oldest estimate without a true-up: stop observed {oldest}"
        if isinstance(oldest, str)
        else "; every estimate is covered by a true-up"
    )
    return {
        "mode": status.get("mode"),
        "latched": latched,
        "latched_reason": status.get("latched_reason"),
        "oldest_untrued_stop_at": oldest if isinstance(oldest, str) else None,
        "line": line,
    }


def render_text(view: dict[str, Any]) -> str:
    lines = [f"Status of project {view.get('project_id')} as of {view.get('as_of')}"]
    campaigns = view.get("campaigns") or []
    campaign_list = view.get("campaign_list") or {"complete": True}
    if not campaign_list.get("complete"):
        lines.append(campaign_list.get("line") or "Campaign list incomplete.")
    elif not campaigns:
        lines.append("No active campaigns.")
        lines.append(
            "    next: submit one with `tessera campaign submit`, or see finished ones with "
            "`tessera campaign list`"
        )
    for c in campaigns:
        lines.append("- " + c["line"])
        counts = c.get("stages")
        if counts:
            order = ("succeeded", "in_progress", "not_started", "failed", "blocked", "stopped")
            parts = [
                f"{counts[k]} {k.replace('in_progress', 'running').replace('_', ' ')}"
                for k in order
                if counts.get(k)
            ]
            lines.append("    stages: " + (", ".join(parts) or "none"))
        spend = c.get("spend") or {}
        if spend.get("cap_cents") is not None:
            lines.append(
                f"    spent {_dollars(spend.get('spent_cents')) or 'unknown'}"
                f" of {_dollars(spend['cap_cents'])}"
                + (f", {_dollars(spend['held_cents'])} held" if spend.get("held_cents") else "")
                + (
                    f" (estimated spend {_dollars(spend['estimated_spent_cents'])})"
                    if isinstance(spend.get("estimated_spent_cents"), int)
                    else ""
                )
            )
        losses = c.get("losses")
        if losses and (losses["failed_stages"] or losses["retried_attempts"]):
            lines.append(
                f"    losses: {losses['failed_stages']} stage(s) failed;"
                f" {losses['retried_attempts']} earlier attempt(s) failed and were retried"
            )
        if losses and losses.get("first_step_requeues"):
            lines.append(
                f"    requeued first steps: {losses['first_step_requeues']} time(s) after an"
                " infrastructure loss"
            )
    spend = view.get("spend") or {}
    if campaigns:
        total = (
            f"Spend across active campaigns: {_dollars(spend.get('spent_cents'))} spent, "
            f"{_dollars(spend.get('held_cents'))} held, caps {_dollars(spend.get('cap_cents'))}"
        )
        lines.append(total + ("" if spend.get("complete") else " (some figures unknown)"))
    slots = view.get("slots")
    if slots:
        lines.append(slots["line"])
        if slots.get("widths"):
            lines.append(slots["widths"]["line"])
        lines.extend("- " + h["line"] for h in slots.get("holders") or [])
        lines.extend("- " + other for other in slots.get("elsewhere") or [])
    stuck = view.get("stuck") or []
    unread = any(
        str(notice).startswith("could not read stuck findings")
        for notice in view.get("notices") or []
    )
    if stuck:
        lines.append(f"Stuck ({len(stuck)}):")
    else:
        lines.append("Stuck: unknown (not read)" if unread else "Stuck: none found")
    lines.extend("- " + s["line"] for s in stuck)
    if view.get("health"):
        lines.append(view["health"]["line"])
        if view["health"].get("services"):
            lines.append(view["health"]["services"]["line"])
    if view.get("settlement"):
        lines.append(view["settlement"]["line"])
    for notice in view.get("notices") or []:
        lines.append("Note: " + notice)
    return "\n".join(lines)


# --- command ---------------------------------------------------------------------------------


def add_status_command(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "status",
        help="read-only, plain words: campaigns, cloud slots, spend and stuck items (ADR 0295)",
    )
    add_examples(
        command,
        "tessera status --project-id PROJECT --owner-header STATE_DIR/owner.header",
        "tessera status --project-id PROJECT --owner-header STATE_DIR/owner.header --watch 60",
    )
    command.add_argument("--project-id", required=True)
    command.add_argument("--owner-header", type=Path, required=True)
    command.add_argument("--control-url", default="http://127.0.0.1:8765")
    command.add_argument("--json", action="store_true", help="the structured view as JSON")
    command.add_argument(
        "--watch",
        type=int,
        metavar="SECONDS",
        help="re-read every SECONDS (at least 30) and print only when the view changed",
    )


def _render(view: dict[str, Any], as_json: bool) -> str:
    return json.dumps(view, sort_keys=True) if as_json else render_text(view)


def _change_key(view: dict[str, Any]) -> str:
    """The view without its clock or ages, so a watcher prints on a real change only."""
    stable = json.loads(json.dumps(view))
    stable.pop("as_of", None)
    for c in stable.get("campaigns") or []:
        c.pop("last_change_seconds", None)
    for h in (stable.get("slots") or {}).get("holders") or []:
        h.pop("age_seconds", None)
        h.pop("line", None)
    for s in stable.get("stuck") or []:
        s.pop("first_seen_seconds", None)
        s.pop("line", None)
    return json.dumps(stable, sort_keys=True)


def watch(
    read_view: Callable[[], dict[str, Any]],
    emit: Callable[[str], None],
    *,
    interval: int,
    as_json: bool,
    sleep: Callable[[float], None] = time.sleep,
    iterations: int | None = None,
) -> int:
    last = None
    count = 0
    while iterations is None or count < iterations:
        if count:
            sleep(interval)
        count += 1
        view = read_view()
        key = _change_key(view)
        if key != last:
            emit(_render(view, as_json))
            last = key
    return 0


def run_status(arguments: argparse.Namespace, transport_factory=None) -> int:
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        read_owner_header,
        transport_error,
        transport_timeout,
    )

    class StatusTransport(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            import urllib.error
            import urllib.request

            if method != "GET":  # this command only reads
                raise ReviewError("status is read-only")
            request = urllib.request.Request(
                self.origin + path, headers=self.request_headers(None), method="GET"
            )
            timeout = transport_timeout(method)
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    return response.status, json.loads(response.read(8 * 1024 * 1024))
            except urllib.error.HTTPError as error:
                return error.code, None
            except Exception as error:
                raise transport_error(
                    error, timeout=timeout, mutating=method != "GET", key=key
                ) from None

    try:
        origin = control_origin(arguments.control_url)
        transport = (transport_factory or StatusTransport)(
            origin, read_owner_header(arguments.owner_header)
        )
    except (ReviewError, ValueError, OSError) as error:
        reason = str(error) if isinstance(error, ReviewError) else type(error).__name__
        print_message(error_line({"error": f"status: {reason}"}, review_hint(error)))
        return 2

    hint: str | None = None

    def read_view() -> dict[str, Any]:
        nonlocal hint
        data = gather(transport, arguments.project_id)
        # Without the campaign list the view is nearly empty: say how to get a full one.
        failed = next((e for e in data["errors"] if e.get("read") == "campaigns"), {})
        hint = status_hint(failed.get("status")) or transport_hint(failed.get("kind"))
        return build_view(data)

    def emit(text: str) -> None:
        print(text, flush=True)
        print_hint(hint)

    if arguments.watch is not None:
        if arguments.watch < 30:
            print(json.dumps({"error": "--watch needs at least 30 seconds"}), file=sys.stderr)
            return 2
        try:
            return watch(
                read_view,
                emit,
                interval=arguments.watch,
                as_json=arguments.json,
            )
        except KeyboardInterrupt:
            return 0
    emit(_render(read_view(), arguments.json))
    return 0
