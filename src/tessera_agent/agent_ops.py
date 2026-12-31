"""An agent's operations on its own campaigns: the host-side guard, the audit and the digest.

ADR 0281. The agent loop (through ``PolicyToolExecutor``) and the supervisor's watchdog (no
model) both reach the platform's pause, resume, cancel, cancel-stage, stage-retry and
concurrency-limit routes only through ``AgentOps``. The host checks first, in this order, and
the control plane checks the same rules again (``tessera_control.agent_campaign_ops``):

* the campaign is one this agent submitted (its proposal log): ``not_own_campaign``;
* a ``reason`` of 1-300 plain-words characters: ``agent_ops_reason``;
* an idempotency key: ``agent_ops_key`` (the loop always derives one);
* at most ``OPS_PER_HOUR`` operations per campaign per rolling hour (``agent_ops_rate``), and a
  resume no sooner than five minutes after this agent's own pause (``agent_ops_too_soon``).

Audit. Every attempt on one of the agent's campaigns (done, no-op, refused or failed) is
appended to that campaign's proposal as an ``op`` record (agent, run, campaign, stage/attempt,
action, reason, outcome, code, time): append-only like every proposal row, reported to the
owner with the proposal. A call naming a campaign that is not the agent's has no proposal: it
is refused before the control plane and recorded by the loop's own run log (the refusal row and
the model step that carried the arguments). ``render_actions`` turns the records into the
plain-words "Actions I took" lines of the agent's report.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from tessera_control.agent_campaign_ops import (
    AGENT_CAP_CONCURRENCY,
    AGENT_OPS_RATE,
    AGENT_OPS_REASON,
    AGENT_OPS_TOO_SOON,
    AGENT_RETRY_BUDGET,
    AGENT_RETRY_MODE,
    AGENT_RETRY_NOT_INFRA,
    NOT_OWN_CAMPAIGN,
    OPS_PER_HOUR,
    PLAIN_REASON,
    REASON_MAX,
    RESUME_AFTER_PAUSE_SECONDS,
)
from tessera_control.tool_registry import Refusal

AGENT_OPS_KEY = "agent_ops_key"
# Tool -> the operation's name in the audit and the digest.
OPS_TOOLS: dict[str, str] = {
    "tessera_pause_campaign": "pause",
    "tessera_resume_campaign": "resume",
    "tessera_cancel_campaign": "cancel",
    "tessera_cancel_campaign_stage": "cancel_stage",
    "tessera_rerun_campaign": "retry",
    "tessera_limit_campaign_concurrency": "limit",
    "tessera_end_hung_live_check": "end_hung",
}
TOOL_FOR = {action: tool for tool, action in OPS_TOOLS.items()}
DONE, NOOP, REFUSED, FAILED, REPORTED = "done", "noop", "refused", "failed", "reported"
# Answers the platform gives for an operation that changed nothing (already requested).
_NOOP_KEYS = ("already_requested", "already_finished", "already_ended")
_FAILED_CODES = frozenset(
    {
        "tool_transport_failed",
        "invalid",
        "control_unavailable",
        "rate_limited",
        "agent_policy_unavailable",
    }
)


def plain_reason(reason: Any) -> bool:
    return isinstance(reason, str) and bool(PLAIN_REASON.fullmatch(reason))


def op_records(proposal: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ``op`` records of one proposal, oldest first, each with the campaign's name."""
    found = []
    for row in proposal.get("history") or ():
        op = row.get("op")
        if isinstance(op, Mapping):
            found.append(
                {
                    **op,
                    "seq": row.get("seq"),
                    "campaign_name": proposal.get("hypothesis") or None,
                    "proposal_id": proposal.get("proposal_id"),
                }
            )
    return found


class AgentOps:
    """The host-side guard and audit of one agent's campaign operations (see the module)."""

    def __init__(self, policy: Any, proposals: Any, clock: Any):
        self.policy, self.proposals, self.clock = policy, proposals, clock

    # -- reads ------------------------------------------------------------------------------
    def owned(self, campaign_id: Any) -> dict | None:
        """The agent's proposal for this campaign (in its project), or None."""
        if not isinstance(campaign_id, str) or not campaign_id:
            return None
        for proposal in self.proposals.list(agent=self.policy.agent):
            if (
                proposal.get("campaign_id") == campaign_id
                and proposal["project_id"] == self.policy.project_id
            ):
                return proposal
        return None

    def records(self, campaign_id: str | None = None) -> list[dict[str, Any]]:
        found = []
        for proposal in self.proposals.list(agent=self.policy.agent):
            if campaign_id is None or proposal.get("campaign_id") == campaign_id:
                found.extend(op_records(proposal))
        found.sort(key=lambda r: (r.get("at") or 0, r.get("seq") or 0))
        return found

    # -- the guard --------------------------------------------------------------------------
    def check(
        self, action: str, arguments: Any, *, idempotency_key: Any, now: float
    ) -> tuple[dict | None, Refusal | None]:
        """``(proposal, refusal)``: the agent's proposal for the campaign (None when it is not
        the agent's) and the first rule the call breaks, or None."""
        args = arguments if isinstance(arguments, Mapping) else {}
        proposal = self.owned(args.get("campaign_id"))
        if proposal is None:
            return None, Refusal(
                NOT_OWN_CAMPAIGN, "An agent operates only on campaigns it submitted itself."
            )
        if not plain_reason(args.get("reason")):
            return proposal, Refusal(
                AGENT_OPS_REASON,
                f"Give a reason of 1-{REASON_MAX} plain-words characters (letters, digits, "
                "spaces and ordinary punctuation).",
            )
        if not isinstance(idempotency_key, str) or not idempotency_key:
            return proposal, Refusal(AGENT_OPS_KEY, "An operation needs an idempotency key.")
        done = [
            r
            for r in op_records(proposal)
            if r.get("outcome") == DONE and now - float(r.get("at") or 0) < 3600
        ]
        if len(done) >= OPS_PER_HOUR:
            return proposal, Refusal(
                AGENT_OPS_RATE,
                f"At most {OPS_PER_HOUR} operations on one campaign per hour; wait, or ask the "
                "owner.",
            )
        if action == "resume":
            pauses = [r for r in done if r.get("action") == "pause"]
            if pauses and now - float(pauses[-1].get("at") or 0) < RESUME_AFTER_PAUSE_SECONDS:
                return proposal, Refusal(
                    AGENT_OPS_TOO_SOON,
                    f"Resume only after {RESUME_AFTER_PAUSE_SECONDS // 60} calm minutes since "
                    "your own pause.",
                )
        return proposal, None

    # -- the audit --------------------------------------------------------------------------
    def record(
        self,
        proposal: Mapping[str, Any],
        action: str,
        arguments: Any,
        *,
        outcome: str,
        code: str | None,
        run_id: str | None,
        by: str,
        now: float,
        **extra: Any,
    ) -> dict:
        args = arguments if isinstance(arguments, Mapping) else {}
        reason = args.get("reason")
        record = {
            "action": action,
            "agent": self.policy.agent,
            "by": by,
            "run_id": run_id,
            "campaign_id": proposal.get("campaign_id"),
            "stage_key": args.get("stage_key"),
            "attempt": args.get("attempt"),
            "reason": reason[:REASON_MAX] if isinstance(reason, str) else None,
            "outcome": outcome,
            "code": code,
            "at": now,
            **{k: v for k, v in extra.items() if v is not None},
        }
        return self.proposals.annotate(proposal["proposal_id"], now=now, op=record)


def outcome_of(outcome: Any) -> tuple[str, str | None]:
    """``(outcome, code)`` of a tool outcome: done, no-op, refused or failed."""
    refusal = getattr(outcome, "refusal", None)
    if refusal is not None:
        return (FAILED if refusal.code in _FAILED_CODES else REFUSED), refusal.code
    output = getattr(outcome, "output", None)
    if isinstance(output, Mapping) and any(output.get(k) for k in _NOOP_KEYS):
        return NOOP, None
    return DONE, None


# -- the digest ---------------------------------------------------------------------------------

_WHY = {
    NOT_OWN_CAMPAIGN: "it is not one of my campaigns",
    AGENT_OPS_REASON: "my reason was not written in plain words",
    AGENT_OPS_KEY: "the call carried no idempotency key",
    AGENT_OPS_RATE: f"I had already made {OPS_PER_HOUR} changes to it in the last hour",
    AGENT_OPS_TOO_SOON: "it was less than five minutes after I paused it",
    AGENT_CAP_CONCURRENCY: "only a person raises limits",
    AGENT_RETRY_NOT_INFRA: "the stage did not fail for an infrastructure reason",
    AGENT_RETRY_BUDGET: "the stage's own retries were already used",
    AGENT_RETRY_MODE: "a retry must name a cap and re-run only the failed stages",
    "retry_exit1_identical": "the crash did not meet the identical exit-1 rerun rule",
    "sealed_partition": "it would touch held-out data",
    "agent_policy_unavailable": "my limits could not be read",
    "hang_not_running": "that check was no longer running",
    "hang_not_fenced": "the check still held a current lease, so it was not stuck",
    "hang_fence_unknown": "the lease state could not be read",
    "hang_timestamp_unknown": "the start time could not be read",
    "hang_too_early": "it had not yet run 30 minutes past its expected clear time",
    "hang_action_in_flight": "another fix for it was already under way",
    "tool_transport_failed": "the platform did not answer",
    "control_unavailable": "the platform was not available",
    "rate_limited": "the platform was limiting requests",
}
_VERB = {
    "pause": ("Paused", "pause"),
    "resume": ("Resumed", "resume"),
    "cancel": ("Cancelled", "cancel"),
    "cancel_stage": ("Cancelled", "cancel"),
    "retry": ("Asked for a retry of", "retry"),
    "limit": ("Lowered", "lower the limit of"),
    "end_hung": ("Ended the stuck live check of", "end the stuck live check of"),
}


def _clock(at: Any, tz: Any) -> str:
    try:
        moment = datetime.fromtimestamp(float(at), UTC).astimezone(tz)
    except (TypeError, ValueError, OverflowError, OSError):
        return "an unknown time"
    text = moment.strftime("%I:%M %p").lstrip("0")
    label = moment.tzname() or ""
    return f"{text} {label}".strip()


def _what(record: Mapping[str, Any]) -> str:
    name = record.get("campaign_name")
    campaign = f'campaign "{name}"' if name else "one of my campaigns"
    if record.get("code") == NOT_OWN_CAMPAIGN:
        campaign = "a campaign that is not mine"
    stage = record.get("stage_key")
    if record.get("action") in {"cancel_stage", "end_hung", "retry"} and stage:
        return f"stage {stage} of {campaign}"
    if record.get("action") == "retry":
        stages = record.get("stages")
        if isinstance(stages, list) and stages:
            return f"stage(s) {', '.join(str(s) for s in stages)} of {campaign}"
    return campaign


def _because(record: Mapping[str, Any]) -> str:
    reason = record.get("reason")
    return f" because {reason.rstrip('.')}" if isinstance(reason, str) and reason else ""


def _line(record: Mapping[str, Any], tz: Any) -> str:
    action, outcome = record.get("action"), record.get("outcome")
    when = _clock(record.get("at"), tz)
    what = _what(record)
    if action == "report_hang":
        clear = record.get("predicted_clear_at")
        expect = f"; I expect it to clear by {_clock(clear, tz)}" if clear else ""
        return f"Saw a stuck check on {what} at {when}{expect}. It blocks only that campaign."
    if action == "recommend_end_hung":
        return (
            f"The stuck check on {what} ran 30 minutes past its expected clear time and its "
            f"lease is ended; at {when} I recommend ending that live check."
        )
    if action == "report":
        stage = record.get("stage_key")
        if stage:
            return (
                f"Stage {stage} of {_what({**record, 'stage_key': None})} crashed at {when}; I "
                "did not rerun it because it does not meet the identical exit-1 crash rule or "
                "its two reruns are used. Please take a look."
            )
        return f"Noted at {when}: the platform was briefly busy; nothing was changed."
    if action == "retry" and record.get("rule") == "exit1_identical" and outcome == DONE:
        number = record.get("rerun_number")
        of = f", rerun {number} of 2" if isinstance(number, int) else ""
        stage = record.get("stage_key") or "?"
        return (
            f"Reran stage {stage} of {_what({**record, 'stage_key': None})} at {when} after "
            f"an exit-1 crash with identical output{of}."
        )
    done_verb, try_verb = _VERB.get(str(action), ("Changed", "change"))
    if outcome == REFUSED:
        why = _WHY.get(str(record.get("code")), "the platform refused it")
        return f"I tried to {try_verb} {what} at {when} and was refused because {why}."
    if outcome == FAILED:
        why = _WHY.get(str(record.get("code")), "it did not go through")
        return f"I tried to {try_verb} {what} at {when}; nothing changed because {why}."
    if outcome == NOOP:
        return f"Asked again to {try_verb} {what} at {when}; it was already done, nothing changed."
    if action == "limit":
        width = record.get("max_concurrent_stages")
        to = f" to {width} stage(s) at once" if width else ""
        return f"Lowered {what}{to} at {when}{_because(record)}."
    tail = "; a person approves the new campaign" if action == "retry" else ""
    return f"{done_verb} {what} at {when}{_because(record)}{tail}."


def render_actions(records: Iterable[Mapping[str, Any]], tz: Any = UTC) -> list[str]:
    """Plain-words lines, oldest first, for the owner: no code names, ids or hashes. A resume
    that follows a pause of the same campaign is folded into the pause's line."""
    items = sorted(records, key=lambda r: (float(r.get("at") or 0), r.get("seq") or 0))
    lines: list[str] = []
    folded: set[int] = set()
    for index, record in enumerate(items):
        if index in folded:
            continue
        line = _line(record, tz)
        if record.get("action") == "pause" and record.get("outcome") == DONE:
            for later in range(index + 1, len(items)):
                other = items[later]
                if other.get("campaign_id") != record.get("campaign_id"):
                    continue
                if other.get("action") == "resume" and other.get("outcome") == DONE:
                    line = f"{line[:-1]}; resumed {_clock(other.get('at'), tz)}."
                    folded.add(later)
                if other.get("action") in {"pause", "resume"} and other.get("outcome") == DONE:
                    break
        lines.append(line)
    return lines


__all__ = [
    "AGENT_OPS_KEY",
    "DONE",
    "FAILED",
    "NOOP",
    "OPS_TOOLS",
    "REFUSED",
    "REPORTED",
    "TOOL_FOR",
    "AgentOps",
    "op_records",
    "outcome_of",
    "plain_reason",
    "render_actions",
]
