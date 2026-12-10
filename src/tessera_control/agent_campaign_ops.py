"""Server-side guardrails for an on-platform agent's operations on its own campaigns (ADR 0281).

The agent host checks the same rules first (``tessera_agent.agent_ops``); the control plane
does not trust it and checks them again here, inside the command's own transaction, before the
existing store command writes anything. They only narrow what a principal may already do; the
existing checks (submitter-only for an external agent, revision, steerable status, held
exposure, guardian termination) all still run unchanged.

Who is guarded. A *loop agent* is a non-human principal that holds, or has held, a live
agent's name in the project (an ``agent.reported`` event it wrote, or an owner's
``agent.host_bound`` naming it, ADR 0256): the supervisor reads its inbox only after holding
the name, so every hosted run's credential is one. For such a principal:

Refusals carry a stable ``code`` in the body: 403 for ``not_own_campaign`` and
``agent_cap_concurrency``, 409 for the others.

* ``not_own_campaign``: the campaign was not submitted by this principal. Never another
  agent's, never a person's (a round-2 campaign is a person's), whatever its scopes.
* ``agent_ops_reason``: a ``reason`` of 1-300 plain-words characters is required. It is
  stored on the existing event and never executed.
* ``agent_ops_rate``: at most ``OPS_PER_HOUR`` operations on one campaign per rolling hour
  by this principal (counted from the events the commands already write).
* ``agent_ops_too_soon``: a resume less than ``RESUME_AFTER_PAUSE_SECONDS`` after this
  principal's own pause of the campaign.
* ``agent_retry_not_infra`` / ``agent_retry_budget`` / ``agent_retry_mode``: a stage
  retry (``POST /campaigns/{id}/rerun``) only re-runs failed stages whose latest attempt ended
  in an infrastructure class, only ``failed_stages`` mode with an explicit cap, and never more
  agent re-runs in the re-run tree than the retried stages' own ``retry.infra_retries``.

For every non-human principal (``agent_cap_concurrency``): a concurrency limit is only
lowered (or set at or below the binding layer when none is set); a person raises limits.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .tool_registry import ToolForbidden, ToolRefused

NOT_OWN_CAMPAIGN = "not_own_campaign"
AGENT_CAP_CONCURRENCY = "agent_cap_concurrency"
AGENT_OPS_RATE = "agent_ops_rate"
AGENT_OPS_TOO_SOON = "agent_ops_too_soon"
AGENT_OPS_REASON = "agent_ops_reason"
AGENT_RETRY_NOT_INFRA = "agent_retry_not_infra"
AGENT_RETRY_BUDGET = "agent_retry_budget"
AGENT_RETRY_MODE = "agent_retry_mode"
CODES = (
    NOT_OWN_CAMPAIGN,
    AGENT_CAP_CONCURRENCY,
    AGENT_OPS_RATE,
    AGENT_OPS_TOO_SOON,
    AGENT_OPS_REASON,
    AGENT_RETRY_NOT_INFRA,
    AGENT_RETRY_BUDGET,
    AGENT_RETRY_MODE,
)

OPS_PER_HOUR = 6
RESUME_AFTER_PAUSE_SECONDS = 300
REASON_MAX = 300
# Plain words: letters, digits, spaces and ordinary punctuation. No newlines, no control
# characters, no shell or markup metacharacters (`$ < > { } [ ] \ | ; backtick`).
PLAIN_REASON = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ,.:'\"()/%+=&?!#@-]{0,299}\Z")

# The events the existing commands write for each operation (one per allowed operation).
HUNG_END_EVENT = "campaign.hung_live_check_end_requested"
OP_EVENTS = {
    "pause": "campaign.paused",
    "resume": "campaign.resumed",
    "cancel": "campaign.cancel_requested",
    "cancel_stage": "campaign.stage_cancel_requested",
    "limit": "campaign.concurrency_limited",
    "end_hung": HUNG_END_EVENT,
}
RERUN_EVENT = "campaign.rerun_submitted"
HOST_EVENTS = ("agent.reported", "agent.host_bound")
# The owner's standing rule (ADR 0264): a crash counts as infrastructure, not as a result. A
# container that exited non-zero with no verdict is a crash; a scientific verdict never is.
CRASH_CLASSES = frozenset({"salad_container_exited_nonzero"})
RETRY_EXIT1_IDENTICAL = "retry_exit1_identical"
EXIT1_RULE = "exit1_identical"


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    """The store's own timestamp shape (``store.utc_now``), always with microseconds so that
    string comparison with stored ``created_at`` values orders correctly."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def loop_agent(connection: sqlite3.Connection, live: Mapping[str, Any], project_id: str) -> bool:
    """True for a non-human principal that holds or held a live agent's name in the project."""
    if live.get("role") == "human":
        return False
    found = connection.execute(
        """SELECT 1 FROM events WHERE org_id=? AND project_id=? AND (
            (event_type=? AND actor_principal_id=?)
            OR (event_type=? AND json_extract(payload_json,'$.host_principal_id')=?)) LIMIT 1""",
        (live["org_id"], project_id, HOST_EVENTS[0], live["id"], HOST_EVENTS[1], live["id"]),
    ).fetchone()
    return found is not None


def check_reason(reason: Any) -> str:
    if not isinstance(reason, str) or not PLAIN_REASON.fullmatch(reason):
        raise ToolRefused(
            AGENT_OPS_REASON,
            f"An agent's reason is 1-{REASON_MAX} plain-words characters (letters, digits, "
            "spaces and ordinary punctuation).",
        )
    return reason


def _own(campaign: Mapping[str, Any], live: Mapping[str, Any]) -> None:
    if campaign["submitted_by_principal_id"] != live["id"]:
        raise ToolForbidden(
            NOT_OWN_CAMPAIGN, "An agent operates only on campaigns it submitted itself."
        )


def recent_ops(
    connection: sqlite3.Connection,
    live: Mapping[str, Any],
    campaign_id: str,
    now: datetime,
    seconds: int = 3600,
) -> list[sqlite3.Row]:
    """This principal's operations on the campaign in the window, newest first."""
    since = _stamp(now - timedelta(seconds=seconds))
    types = (*OP_EVENTS.values(), RERUN_EVENT)
    marks = ",".join("?" for _ in types)
    return connection.execute(
        f"""SELECT event_type, created_at FROM events WHERE org_id=? AND actor_principal_id=?
        AND event_type IN ({marks}) AND created_at>=? AND (
            json_extract(payload_json,'$.campaign_id')=?
            OR json_extract(payload_json,'$.rerun_of')=?)
        ORDER BY cursor DESC""",
        (live["org_id"], live["id"], *types, since, campaign_id, campaign_id),
    ).fetchall()


def guard(
    connection: sqlite3.Connection,
    live: Mapping[str, Any],
    campaign: Mapping[str, Any],
    action: str,
    reason: Any,
    *,
    now: datetime | None = None,
) -> bool:
    """Check a loop agent's operation; True when the caller is a loop agent (guarded)."""
    if not loop_agent(connection, live, campaign["project_id"]):
        return False
    _own(campaign, live)
    check_reason(reason)
    moment = now or _now()
    done = recent_ops(connection, live, campaign["id"], moment)
    if len(done) >= OPS_PER_HOUR:
        raise ToolRefused(
            AGENT_OPS_RATE,
            f"An agent makes at most {OPS_PER_HOUR} operations on one campaign per hour.",
        )
    if action == "resume":
        pause = next((row for row in done if row["event_type"] == OP_EVENTS["pause"]), None)
        if pause is not None:
            try:
                paused_at = datetime.fromisoformat(pause["created_at"].replace("Z", "+00:00"))
            except (TypeError, ValueError):
                paused_at = moment  # unreadable: fail closed (too soon)
            if (moment - paused_at).total_seconds() < RESUME_AFTER_PAUSE_SECONDS:
                raise ToolRefused(
                    AGENT_OPS_TOO_SOON,
                    "An agent resumes its own pause only after "
                    f"{RESUME_AFTER_PAUSE_SECONDS // 60} calm minutes.",
                )
    return True


def refuse_raise(live: Mapping[str, Any], direction: str) -> None:
    """A person raises limits: any non-human raise of a campaign limit is refused."""
    if live.get("role") != "human" and direction == "raise":
        raise ToolForbidden(
            AGENT_CAP_CONCURRENCY,
            "An agent only lowers a campaign's concurrency limit; a person raises limits.",
        )


def infra_failure(failure_class: Any) -> bool:
    """A class the platform itself classifies as infrastructure (ADR 0058 family, pre-custody
    reallocation). A container crash is NOT one by itself: see :func:`retry_exit1_identical`."""
    from .campaign_infra_retry import REALLOCATED_PRECUSTODY, is_infra_class

    return bool(is_infra_class(failure_class) or failure_class == REALLOCATED_PRECUSTODY)


def retryable_failure(failure_class: Any, exit_code: Any = None) -> bool:
    """Host-side pre-check: an infrastructure class, or a container crash with exit code exactly
    1 (the server then requires identical output, a confirmed stop and the rerun limit)."""
    return infra_failure(failure_class) or (
        failure_class in CRASH_CLASSES and type(exit_code) is int and exit_code == 1
    )


def exit1_facts(
    connection: sqlite3.Connection, attempt: Mapping[str, Any], org_id: str
) -> dict[str, Any]:
    """The recorded facts :func:`retry_exit1_identical` needs, read from the attempt's stored
    live receipt (guardian stop confirmation, the closed container-log digest) and the
    settlement phase. Only digests are read, never output text; unreadable means unknown."""
    from .salad_container_log import closed_container_log

    facts: dict[str, Any] = {
        "stop_confirmed": None,
        "exposure_open": None,
        "output_sha256": None,
        "earlier_exit1_sha256": None,
    }
    row = connection.execute(
        "SELECT phase, live_receipt_json FROM campaign_salad_attempts WHERE attempt_id=?",
        (attempt["id"],),
    ).fetchone()
    if row is None:
        return facts
    facts["exposure_open"] = row["phase"] != "settled"
    receipt = _receipt(row["live_receipt_json"])
    if receipt is None:
        return facts
    facts["stop_confirmed"] = (
        receipt.get("stop_confirmed") is True or receipt.get("provider_stop_confirmed") is True
    )
    log = closed_container_log(receipt.get("container_log"))
    if log is not None and log.get("outcome") in {"read", "empty"}:
        facts["output_sha256"] = log["sha256"]
    earlier: set[str] = set()
    # "Already seen" means seen before this attempt began: only a crash whose row was last
    # written before this attempt was created counts (its last write is at or after its end,
    # so it surely ended earlier), and never one of this campaign's other stages. Crashes that
    # run at the same time, in sibling stages, arms or campaigns, never vouch for each other,
    # so the same new output in all of them stays new. Unreadable times count as not earlier.
    this = connection.execute(
        "SELECT campaign_id, stage_key, created_at FROM campaign_stage_attempts WHERE id=?",
        (attempt["id"],),
    ).fetchone()
    started = None if this is None else _instant(this["created_at"])
    crash = ",".join("?" * len(CRASH_CLASSES))
    rows = (
        []
        if started is None
        else connection.execute(
            f"""SELECT sa.live_receipt_json, a.campaign_id, a.stage_key, a.updated_at
            FROM campaign_salad_attempts sa
            JOIN campaign_stage_attempts a ON a.id=sa.attempt_id
            JOIN campaigns c ON c.id=a.campaign_id
            WHERE c.org_id=? AND a.id<>? AND a.failure_class IN ({crash}) AND a.exit_code=1""",
            (org_id, attempt["id"], *sorted(CRASH_CLASSES)),
        )
    )
    for other in rows:
        if other["campaign_id"] == this["campaign_id"] and other["stage_key"] != this["stage_key"]:
            continue
        ended = _instant(other["updated_at"])
        if ended is None or not ended < started:
            continue
        other_receipt = _receipt(other["live_receipt_json"]) or {}
        seen = closed_container_log(other_receipt.get("container_log"))
        if seen is not None and seen.get("outcome") in {"read", "empty"}:
            earlier.add(seen["sha256"])
    facts["earlier_exit1_sha256"] = frozenset(earlier)
    return facts


def _instant(stamp: Any) -> datetime | None:
    """A stored ISO time with its zone, else None (unreadable)."""
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _receipt(text: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def check_retry(
    connection: sqlite3.Connection,
    live: Mapping[str, Any],
    campaign: Mapping[str, Any],
    request: Any,
    *,
    now: datetime | None = None,
) -> bool:
    """A loop agent's stage retry (``rerun``); True when the caller is a loop agent."""
    if not guard(connection, live, campaign, "retry", getattr(request, "reason", None), now=now):
        return False
    if request.mode != "failed_stages" or request.budget_cap_cents is None:
        raise ToolRefused(
            AGENT_RETRY_MODE,
            "An agent retries only failed stages, with an explicit cap no higher than the first "
            "campaign's.",
        )
    try:
        spec = json.loads(campaign["spec_json"])
        stages = {s["key"]: s for s in spec["stages"]}
    except (TypeError, ValueError, KeyError):
        raise ToolRefused(AGENT_RETRY_NOT_INFRA, "The campaign's stages did not read.") from None
    statuses = {
        row["stage_key"]: row["status"]
        for row in connection.execute(
            "SELECT stage_key, status FROM campaign_stages WHERE campaign_id=?", (campaign["id"],)
        )
    }
    wanted = list(request.stage_keys or [k for k, s in statuses.items() if s != "succeeded"])
    from .campaign_rerun import rerun_tree

    tree = rerun_tree(connection, campaign)  # type: ignore[arg-type]
    infra = 0
    exit1 = False
    facts: dict[str, Mapping[str, Any]] | None = None
    for key in wanted:
        latest = connection.execute(
            """SELECT id, status, failure_class, exit_code FROM campaign_stage_attempts
            WHERE campaign_id=? AND stage_key=? ORDER BY attempt DESC LIMIT 1""",
            (campaign["id"], key),
        ).fetchone()
        if latest is None and statuses.get(key) in {"skipped", "cancelled"}:
            continue  # never ran: it was skipped behind the failed stage
        if latest is not None and infra_failure(latest["failure_class"]):
            infra += 1
            continue
        if latest is not None and latest["failure_class"] in CRASH_CLASSES:
            # The exit-1 identical-output rule: the only crash an agent may rerun.
            # The same recorded facts the watch-facts read returns (one source for both).
            if facts is None:
                facts = {
                    a["attempt_id"]: a
                    for a in attempt_facts(connection, campaign, org_id=live["org_id"])["attempts"]
                }
            seen = facts.get(latest["id"]) or {}
            why = retry_exit1_identical(
                dict(latest),
                stop_confirmed=seen.get("stop_confirmed"),
                exposure_open=seen.get("exposure_open"),
                output_sha256=seen.get("output_sha256"),
                earlier_exit1_sha256=exit1_facts(connection, latest, live["org_id"])[
                    "earlier_exit1_sha256"
                ],
                exit1_reruns_done=exit1_reruns(connection, live, tree),
            )
            if why is not None:
                raise ToolRefused(
                    RETRY_EXIT1_IDENTICAL,
                    f"Stage {key} crashed but is not rerun by an agent ({why}); only an exit-1 "
                    "crash with empty or already-seen output, a confirmed stop and nothing "
                    f"exposed is rerun, at most {EXIT1_MAX_RERUNS} times per campaign.",
                )
            exit1 = True
            infra += 1
            continue
        raise ToolRefused(
            AGENT_RETRY_NOT_INFRA,
            f"Stage {key} did not end in an infrastructure failure; an agent never retries "
            "a scientific or verdict failure.",
        )
    if infra == 0:
        raise ToolRefused(
            AGENT_RETRY_NOT_INFRA, "No retried stage ended in an infrastructure failure."
        )
    budget = min(
        int(((stages.get(key) or {}).get("retry") or {}).get("infra_retries") or 0)
        for key in wanted
    )
    agent_reruns = 0
    for member in tree["members"]:
        row = connection.execute(
            """SELECT 1 FROM events WHERE event_type=? AND actor_principal_id=?
            AND json_extract(payload_json,'$.campaign_id')=? LIMIT 1""",
            (RERUN_EVENT, live["id"], member["campaign_id"]),
        ).fetchone()
        agent_reruns += row is not None
    if agent_reruns >= budget:
        raise ToolRefused(
            AGENT_RETRY_BUDGET,
            f"The retried stages allow {budget} infrastructure retr(ies); this re-run tree "
            f"already has {agent_reruns} agent re-run(s).",
        )
    return EXIT1_RULE if exit1 else True


def exit1_reruns(
    connection: sqlite3.Connection, live: Mapping[str, Any], tree: Mapping[str, Any]
) -> int:
    """Exit-1 reruns this agent already made in the re-run tree (from the recorded lineage
    events, so the count survives a restart)."""
    done = 0
    for member in tree["members"]:
        done += connection.execute(
            """SELECT COUNT(*) FROM events WHERE event_type=? AND actor_principal_id=?
            AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.agent_rule')=?""",
            (RERUN_EVENT, live["id"], member["campaign_id"], EXIT1_RULE),
        ).fetchone()[0]
    return done


# -- the hung live check (ADR 0269) ----------------------------------------------------------

ROUTE_WINDOW_SECONDS = 7200  # salad_campaign_profiles: route_max_seconds <= 7200
END_GRACE_SECONDS = 1800
HANG_NOT_RUNNING = "hang_not_running"
HANG_NOT_FENCED = "hang_not_fenced"
HANG_FENCE_UNKNOWN = "hang_fence_unknown"
HANG_TIMESTAMP_UNKNOWN = "hang_timestamp_unknown"
HANG_TOO_EARLY = "hang_too_early"
HANG_IN_FLIGHT = "hang_action_in_flight"
HANG_CODES = (
    HANG_NOT_RUNNING,
    HANG_NOT_FENCED,
    HANG_FENCE_UNKNOWN,
    HANG_TIMESTAMP_UNKNOWN,
    HANG_TOO_EARLY,
    HANG_IN_FLIGHT,
)
# Phases where the live check is still the attempt's only way to an outcome.
LIVE_CHECK_PHASES = frozenset({"route_started", "executing"})


def fence_state(connection: sqlite3.Connection, grant_id: str | None) -> dict[str, Any]:
    """The grant's fence as recorded: ``fenced`` is True when the grant left ``active`` with its
    epoch moved past every lease's (the route's own stop, ADR 0075/0257), False when the latest
    lease is current, and None when it cannot be told. Also the first lease's issue time."""
    if not grant_id:
        return {"fenced": None, "first_issued_at": None}
    grant = connection.execute(
        "SELECT status, epoch FROM execution_grants WHERE id=?", (grant_id,)
    ).fetchone()
    lease = connection.execute(
        "SELECT max(epoch) AS epoch, min(issued_at) AS first FROM execution_leases "
        "WHERE grant_id=?",
        (grant_id,),
    ).fetchone()
    first = lease["first"] if lease is not None else None
    if grant is None or lease is None or lease["epoch"] is None:
        return {"fenced": None, "first_issued_at": first, "grant_status": None}
    fenced: bool | None
    if grant["status"] == "cancel_requested" and grant["epoch"] > lease["epoch"]:
        fenced = True
    elif grant["status"] == "active" and grant["epoch"] == lease["epoch"]:
        fenced = False
    else:
        fenced = None  # reconciled, or an epoch pattern the gate does not reason about
    return {"fenced": fenced, "first_issued_at": first, "grant_status": grant["status"]}


def predicted_clear(first_issued_at: str | None) -> datetime | None:
    if not first_issued_at:
        return None
    try:
        first = datetime.fromisoformat(str(first_issued_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if first.tzinfo is None:
        return None
    return first + timedelta(seconds=ROUTE_WINDOW_SECONDS)


def hang_gate(
    connection: sqlite3.Connection,
    campaign: Mapping[str, Any],
    stage_key: str,
    attempt_number: int,
    now: datetime,
) -> dict[str, Any]:
    """Every gate term, or a ``ToolRefused`` naming the first that does not hold. Pure read."""
    attempt = connection.execute(
        """SELECT a.*, sa.phase AS salad_phase, sa.live_receipt_json AS receipt
        FROM campaign_stage_attempts a
        LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id = a.id
        WHERE a.campaign_id=? AND a.stage_key=? ORDER BY a.attempt DESC LIMIT 1""",
        (campaign["id"], stage_key),
    ).fetchone()
    if (
        attempt is None
        or attempt["attempt"] != attempt_number
        or attempt["status"] != "running"
        or attempt["settled_cents"] is not None
        or attempt["salad_phase"] not in LIVE_CHECK_PHASES
        or attempt["receipt"] is not None
    ):
        raise ToolRefused(
            HANG_NOT_RUNNING,
            "That attempt is not the stage's running live check with no recorded outcome.",
        )
    from .campaign_salad_commands import ROUTE_LOST_EVENT

    for event_type in (ROUTE_LOST_EVENT,):
        if connection.execute(
            "SELECT 1 FROM events WHERE event_type=? "
            "AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1",
            (event_type, attempt["id"]),
        ).fetchone():
            raise ToolRefused(HANG_IN_FLIGHT, "Another resolution of this attempt is in flight.")
    fence = fence_state(connection, attempt["grant_id"])
    if fence["fenced"] is None:
        raise ToolRefused(HANG_FENCE_UNKNOWN, "The attempt's lease fence could not be read.")
    if fence["fenced"] is False:
        raise ToolRefused(
            HANG_NOT_FENCED, "The attempt's lease is still current; the live check is not hung."
        )
    clear = predicted_clear(fence["first_issued_at"])
    if clear is None:
        raise ToolRefused(HANG_TIMESTAMP_UNKNOWN, "The first lease's issue time did not read.")
    opens = clear + timedelta(seconds=END_GRACE_SECONDS)
    if now < opens:
        raise ToolRefused(
            HANG_TOO_EARLY,
            f"Predicted to clear by {_stamp(clear)}; ending it is allowed from {_stamp(opens)}.",
        )
    return {
        "attempt_id": attempt["id"],
        "grant_id": attempt["grant_id"],
        "first_lease_issued_at": fence["first_issued_at"],
        "predicted_clear_at": _stamp(clear),
        "end_allowed_from": _stamp(opens),
    }


def hung_end_next_step(grant_id: str | None) -> str:
    """Plain words for the sanctioned step after an end-hung request (ADR 0281, run 10)."""
    return (
        "Attempt will be marked unknown on the runner's next pass; its hold stays held and no "
        "stop is confirmed. Next: once the executor records that the live check exited with "
        "termination confirmed, a person runs the ordinary reconcile for grant "
        f"{grant_id or 'unknown'} (POST /execution-grants/{grant_id or 'unknown'}/reconcile). "
        "That settles the hold; the stage then fails as observed_unknown and the campaign "
        "stops. No new attempt is reserved automatically."
    )


def end_requested(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row | None:
    return connection.execute(
        """SELECT created_at, payload_json FROM events WHERE event_type=?
        AND json_extract(payload_json,'$.attempt_id')=? ORDER BY cursor LIMIT 1""",
        (HUNG_END_EVENT, attempt_id),
    ).fetchone()


__all__ = [
    "AGENT_CAP_CONCURRENCY",
    "AGENT_OPS_RATE",
    "AGENT_OPS_REASON",
    "AGENT_OPS_TOO_SOON",
    "AGENT_RETRY_BUDGET",
    "AGENT_RETRY_MODE",
    "AGENT_RETRY_NOT_INFRA",
    "CODES",
    "END_GRACE_SECONDS",
    "HANG_CODES",
    "HUNG_END_EVENT",
    "NOT_OWN_CAMPAIGN",
    "OPS_PER_HOUR",
    "RESUME_AFTER_PAUSE_SECONDS",
    "ROUTE_WINDOW_SECONDS",
    "attempt_facts",
    "check_reason",
    "check_retry",
    "end_requested",
    "fence_state",
    "hung_end_next_step",
    "guard",
    "hang_gate",
    "loop_agent",
    "predicted_clear",
    "recent_ops",
    "refuse_raise",
    "retryable_failure",
]


# -- exit-1 identical-output rerun (ADR 0281) ----------------------------------------------------

EXIT1_MAX_RERUNS = 2
_EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def retry_exit1_identical(
    attempt: Mapping[str, Any],
    *,
    stop_confirmed: Any,
    exposure_open: Any,
    output_sha256: Any,
    earlier_exit1_sha256: Any,
    exit1_reruns_done: Any,
) -> str | None:
    """None when the recorded facts make this crash an infrastructure failure under the exit-1
    rule, else the refusal reason. Evaluated from recorded facts only (the attempt row, the
    guardian's stop confirmation, the redacted diagnostic digest), never the host's claim; any
    missing or unreadable fact refuses. It changes no failure class and no accounting: the
    retry still passes the campaign cap, the stage's retry budget, the agent caps and sealing."""
    if attempt.get("status") != "failed_permanent":
        return "not_failed_permanent"
    if attempt.get("failure_class") not in CRASH_CLASSES:
        return "not_container_exit"
    if type(attempt.get("exit_code")) is not int or attempt.get("exit_code") != 1:
        return "exit_code_not_1"
    if stop_confirmed is not True or exposure_open is not False:
        return "stop_unconfirmed"
    if not isinstance(output_sha256, str) or len(output_sha256) != 64:
        return "output_unknown"
    earlier = earlier_exit1_sha256 if isinstance(earlier_exit1_sha256, (set, frozenset)) else None
    if earlier is None:
        return "history_unknown"
    if output_sha256 != _EMPTY_SHA256 and output_sha256 not in earlier:
        return "output_new"
    if type(exit1_reruns_done) is not int or exit1_reruns_done < 0:
        return "history_unknown"
    if exit1_reruns_done >= EXIT1_MAX_RERUNS:
        return "rerun_limit"
    return None


# -- one read of per-attempt facts (ADR 0281) -----------------------------------------------------

FACTS_UNKNOWN = "unknown"
CAUSE_OWNER_PLATFORM = "platform"
CAUSE_OWNER_STAGE = "stage"


def cause_owner(status: Any, failure_class: Any) -> str | None:
    """Who owns a permanent loss, from the stored class only (ADR 0284): ``platform`` when the
    platform itself classified the class as infrastructure (:func:`infra_failure`), ``stage``
    for any other ``failed_permanent`` attempt (a missing class included, so a gate never
    misses a loss), None otherwise. A resubmission gate should exclude platform-owned losses
    from the count of failed stage attempts."""
    if failure_class is not None and infra_failure(failure_class):
        return CAUSE_OWNER_PLATFORM
    return CAUSE_OWNER_STAGE if status == "failed_permanent" else None


_FACT_KEYS = (
    "attempt_id",
    "stage_key",
    "attempt",
    "state",
    "failure_class",
    "cause_owner",
    "exit_code",
    "outcome_recorded",
    "live_check_running",
    "lease_fenced",
    "first_lease_issued_at",
    "predicted_clear_at",
    "hung",
    "stop_confirmed",
    "exposure_open",
    "output_sha256",
)


def attempt_facts(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], *, org_id: str
) -> dict[str, Any]:
    """Every per-attempt fact the watchdog and the hung-check gate need, read only from recorded
    sources (attempt rows, the grant's leases and epochs, the stored live receipt and its closed
    container-log digest, recorded lost-route events). Ids, codes, timestamps, digests and
    booleans only: no output text, no host, no credential. A fact the code cannot honestly read
    is None; event kinds with no control-side record are the string ``"unknown"``."""
    attempts: list[dict[str, Any]] = []
    rows = connection.execute(
        """SELECT a.id, a.stage_key, a.attempt, a.status, a.failure_class, a.exit_code,
        a.settled_cents, a.grant_id, sa.phase AS salad_phase,
        sa.live_receipt_json IS NOT NULL AS has_receipt
        FROM campaign_stage_attempts a
        LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id = a.id
        WHERE a.campaign_id=? AND a.attempt = (
            SELECT max(b.attempt) FROM campaign_stage_attempts b
            WHERE b.campaign_id=a.campaign_id AND b.stage_key=a.stage_key)
        ORDER BY a.stage_key""",
        (campaign["id"],),
    ).fetchall()
    for row in rows:
        fence = fence_state(connection, row["grant_id"])
        exit_facts = exit1_facts(connection, {"id": row["id"]}, org_id)
        outcome = bool(row["has_receipt"]) or row["settled_cents"] is not None
        live_check = row["salad_phase"] in LIVE_CHECK_PHASES and not row["has_receipt"]
        clear = predicted_clear(fence["first_issued_at"])
        hung: bool | None
        if row["status"] != "running" or outcome:
            hung = False
        elif fence["fenced"] is None:
            hung = None
        else:
            hung = bool(fence["fenced"]) and live_check
        attempts.append(
            {
                "attempt_id": row["id"],
                "stage_key": row["stage_key"],
                "attempt": row["attempt"],
                "state": row["status"],
                "failure_class": row["failure_class"],
                "cause_owner": cause_owner(row["status"], row["failure_class"]),
                "exit_code": row["exit_code"] if type(row["exit_code"]) is int else None,
                "outcome_recorded": outcome,
                "live_check_running": live_check,
                "lease_fenced": fence["fenced"],
                "first_lease_issued_at": fence["first_issued_at"],
                "predicted_clear_at": None if clear is None else _stamp(clear),
                "hung": hung,
                "stop_confirmed": exit_facts["stop_confirmed"],
                "exposure_open": exit_facts["exposure_open"],
                "output_sha256": exit_facts["output_sha256"],
            }
        )
    from .campaign_salad_commands import ROUTE_LOST_EVENT

    lost_rows = [
        (str(event["cursor"]), event["created_at"])
        for event in connection.execute(
            """SELECT e.cursor, e.created_at FROM events e WHERE e.org_id=? AND e.event_type=?
            AND json_extract(e.payload_json,'$.attempt_id') IN (
                SELECT id FROM campaign_stage_attempts WHERE campaign_id=?)
            ORDER BY e.cursor""",
            (org_id, ROUTE_LOST_EVENT, campaign["id"]),
        )
    ]
    lost = [cursor for cursor, _at in lost_rows]
    return {
        "campaign_id": campaign["id"],
        "attempts": attempts,
        "lost_lease_event_ids": lost,
        "lost_lease_event_at": [at for _cursor, at in lost_rows],
        "lost_lease_events": len(lost),
        # No control-side record of these exists (the guardian keeps its own); never guessed.
        "lease_expired_events": FACTS_UNKNOWN,
        "give_up_events": FACTS_UNKNOWN,
    }
