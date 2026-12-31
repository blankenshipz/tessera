"""What a caller may be told about a refused tool call: a stable code and fixed advice.

A refusal is answered as ``{code, status, retryable, next_step}``, plus ``escalate: true`` when a
person must decide. Every word of ``next_step`` is written here. Nothing a server sent is repeated
except a code, and only when it has the shape of one.

``retryable`` means that the same call, repeated unchanged after a wait, can succeed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from .mcp_idempotency import MCP_ESCALATION_CODES

SAFE_CODE = re.compile(r"[a-z0-9_]{1,64}")

# Refusals that hand the decision to a person instead of failing the call: the loop records them
# as escalations, not errors. ``self_approval``: a proposer (its principal or its agent-run tree)
# acting on its own campaign/version; ``self_approval_undeterminable``: the platform cannot tell;
# ``outside_delegation``: the owner's written delegation does not cover the call. The MCP connector
# contract names its own (``approval_required``, ``connector_quarantined``, ...).
OUTSIDE_DELEGATION = "outside_delegation"
ESCALATION_CODES = (
    frozenset({"self_approval", "self_approval_undeterminable", OUTSIDE_DELEGATION})
    | MCP_ESCALATION_CODES
)

# The code of a denial that carries no safe code of its own, by HTTP status.
STATUS_CODES: Mapping[int, str] = {
    400: "invalid",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "request_too_large",
    422: "invalid_request",
    429: "rate_limited",
}
UNAVAILABLE = "control_unavailable"


class Advice(NamedTuple):
    next_step: str
    retryable: bool = False


_STATUS_ADVICE: Mapping[int, Advice] = {
    400: Advice(
        "The request was refused as invalid: check the values against this tool's description. "
        "If they are right, ask the owner."
    ),
    401: Advice(
        "The credential is not accepted (expired, revoked or wrong): it must be renewed; "
        "retrying cannot help. Ask the owner to renew it."
    ),
    403: Advice(
        "This credential may not do this: tessera_status shows its scopes. Do not retry. Ask the "
        "owner if you need the access."
    ),
    404: Advice(
        "No such record is visible to this credential: check the id with the matching list tool, "
        "for example tessera_experiments_list or tessera_list_campaigns."
    ),
    409: Advice(
        "The record's current state does not allow this, or the idempotency key was used for "
        "another request: read the record again before retrying. If it still refuses, ask the "
        "owner."
    ),
    413: Advice("The request is larger than the control API accepts: send less, or ask the owner."),
    422: Advice(
        "The arguments failed validation: check them against this tool's input schema. If they "
        "are right, ask the owner."
    ),
    429: Advice(
        "The control API is limiting requests: wait before retrying. If it persists, ask the "
        "owner.",
        True,
    ),
}
_UNAVAILABLE_ADVICE = Advice(
    "The control API failed or is not ready: a read can be retried later. If it persists, ask "
    "the owner.",
    True,
)
_DEFAULT_ADVICE = Advice(
    "Do not repeat the call unchanged: read the current state first, or ask the owner."
)
_PERSON_DECIDES = Advice(
    "You may not decide on your own proposal. Do not retry: ask the owner to decide."
)
_WAIT = Advice("It is too soon for this: wait before retrying, or ask the owner.", True)
_PREVIEW_AGAIN = Advice(
    "The preview no longer applies: preview again and commit the new digest. If it still "
    "refuses, ask the owner."
)

_AGENT_CAP = Advice(
    "This agent's own cap does not allow this: read_agent_budget shows what is left. Ask for "
    "less, or ask the owner."
)
_NO_AGENT_RETRY = Advice(
    "An agent may not retry this stage: its failure or its used retries rule that out. Do not "
    "ask again: ask the owner."
)

_UNCERTAIN_CALL = Advice(
    "The external call may have taken effect and nobody knows yet: do not send it again, under any "
    "key. Tell the owner, or ask the owner to check the external service."
)

_CODE_ADVICE: Mapping[str, Advice] = {
    # Third-party tools (MCP connectors).
    "approval_required": Advice(
        "A person must approve this exact call. It was not sent. Do not change the arguments or "
        "repeat it in a loop: go on with other work, or ask the owner."
    ),
    "approval_denied": Advice(
        "A person denied this exact call. Do not send it again, reworded or not: ask the owner."
    ),
    "connector_quarantined": Advice(
        "The external server changed what it declares, so its tools wait for a person's review. "
        "Do not retry: use other tools, or ask the owner."
    ),
    "tainted_run": Advice(
        "This run read external content, so it may not do this itself. Do not retry: ask the owner."
    ),
    "delegator_mismatch": Advice(
        "That connection belongs to a person this run does not work for. Do not retry: ask the "
        "owner."
    ),
    "tool_call_uncertain": _UNCERTAIN_CALL,
    "outcome_unknown_needs_owner": _UNCERTAIN_CALL,
    OUTSIDE_DELEGATION: Advice(
        "The owner's delegation does not cover this. Do not retry: ask the owner to decide, or "
        "request authority with tessera_request_authority."
    ),
    "self_approval": _PERSON_DECIDES,
    "self_approval_undeterminable": _PERSON_DECIDES,
    "owner_only": Advice("Only the owner may do this. Do not retry: ask the owner."),
    "lock_escalated": Advice("Only the owner may lock this version. Do not retry: ask the owner."),
    "budget_exceeded": Advice(
        "The budget does not cover this. Do not retry: lower the cost, or ask the owner."
    ),
    "cursor_moved": Advice(
        "The state changed since that cursor: read again without as_of_cursor, for example with "
        "tessera_experiments_list, and use the new cursor."
    ),
    "preview_stale": _PREVIEW_AGAIN,
    "preview_expired": _PREVIEW_AGAIN,
    "preview_used": _PREVIEW_AGAIN,
    "cursor_unstable": Advice(
        "The state kept changing during the read: wait before retrying, or ask the owner.", True
    ),
    "agent_ops_rate": _WAIT,
    "agent_ops_too_soon": _WAIT,
    "hang_too_early": _WAIT,
    "store_busy": _UNAVAILABLE_ADVICE,
    # Failures this side of the control API, which have no HTTP status of a refusal.
    "tool_unknown": Advice("This server has no such tool: use a listed one, or ask the owner."),
    "not_sent": Advice(
        "Nothing was sent: repeat the identical call with the same idempotency key once control "
        "is reachable. If it persists, ask the owner.",
        True,
    ),
    "outcome_unknown": Advice(
        "The write may have been applied: repeat the identical request only with the idempotency "
        "key in the message, or ask the owner."
    ),
    "tool_transport_failed": Advice(
        "No readable answer came back, so a write may have been applied: read the current state "
        "before you send it again. If it persists, ask the owner."
    ),
    # Refusals a hosted agent's own host makes. The model is sent this advice, not their text.
    "agent_cap_model_day": _AGENT_CAP,
    "agent_cap_model_call": _AGENT_CAP,
    "agent_cap_campaign": _AGENT_CAP,
    "agent_cap_compute_day": _AGENT_CAP,
    "agent_cap_compute_week": _AGENT_CAP,
    "agent_cap_concurrency": _AGENT_CAP,
    "agent_policy_unavailable": Advice(
        "The agent's own limits or records could not be read: wait before retrying. If it "
        "persists, ask the owner.",
        True,
    ),
    "agent_proposal_submitted": Advice(
        "This was already submitted: read its status instead, for example with "
        "tessera_list_campaigns."
    ),
    "submission_outcome_unknown": Advice(
        "This exact specification was already sent and may have created the campaign: do not "
        "send it again. Look for it with tessera_list_campaigns."
    ),
    "infra_retry_in_place": Advice(
        "The platform is already retrying this work in place: wait for that campaign instead of "
        "running the work again. tessera_campaign_retries shows the retry."
    ),
    "sealed_partition": Advice(
        "Held-out data is off limits to agents: leave it out of the call, or ask the owner."
    ),
    "not_own_campaign": Advice(
        "An agent acts only on campaigns it submitted itself: ask the owner about any other."
    ),
    "agent_ops_reason": Advice(
        "The reason must be short plain words (letters, digits, spaces and ordinary "
        "punctuation): write it again, or ask the owner."
    ),
    "agent_retry_not_infra": _NO_AGENT_RETRY,
    "agent_retry_budget": _NO_AGENT_RETRY,
    "agent_retry_mode": Advice(
        "A retry re-runs only the failed stages and names its cap in budget_cap_cents: correct "
        "the call, or ask the owner."
    ),
    "memory_key_cap": Advice(
        "The program memory holds its limit of keys: update an existing key, or ask the owner."
    ),
    "memory_revision_conflict": Advice(
        "The record changed since you read it: read it again with memory_read, then send your "
        "change with the new revision. If it still refuses, ask the owner."
    ),
    "memory_deleted": Advice(
        "The owner deleted this record: do not restore its text. Write a new record with "
        "memory_write only if you have something new to say, or ask the owner."
    ),
    "memory_pinned": Advice(
        "The owner pinned this record, so an agent cannot change or archive it: write a new "
        "record with memory_write that names it in supersedes, or ask the owner."
    ),
    "memory_owner_archived": Advice(
        "The owner archived this record, so an agent cannot change or reactivate it: write a new "
        "record with memory_write only if you have something new to say, or ask the owner."
    ),
    "memory_quota_exceeded": Advice(
        "The project's memory is full: find records you no longer need with memory_search, "
        "archive them with memory_archive, then write again. If you need them all, ask the owner."
    ),
    "decision_request_quota_exceeded": Advice(
        "Too many of your questions already wait for the owner: go on with other work, and do not "
        "ask the owner more until some are decided."
    ),
    "run_output_not_found": Advice(
        "No logged output of this project has that id: use the output_id of a tool result, run "
        "the original read again, or ask the owner."
    ),
    "tool_not_allowed": Advice(
        "This run was not given that tool: describe_capabilities shows the ones you have. Ask "
        "the owner to add it to your profile if you need it."
    ),
    "tool_unavailable": Advice(
        "This control plane does not serve that tool: use another one shown by "
        "describe_capabilities, or ask the owner."
    ),
    "wait_unavailable": Advice(
        "This run has no time left to wait: end it. You are woken when the campaign is approved, "
        "blocked or ends. If that is not enough, ask the owner."
    ),
}


def safe_code(value: Any) -> str | None:
    """``value`` when it has the shape of a refusal code, else None (it is never repeated)."""
    return value if isinstance(value, str) and SAFE_CODE.fullmatch(value) else None


def refusal_code(body: Any) -> str | None:
    """The first safe code of a refusal body, or None. Prose is never returned.

    Control names it ``code`` or ``reason``; a few routes answer a bare code as ``detail``. There
    an underscore is required too, since one lower-case word may as well be prose."""
    if not isinstance(body, Mapping):
        return None
    if body.get("outside_delegation") is True:  # some routes send the flag and no code
        return OUTSIDE_DELEGATION
    detail = body.get("detail")
    nested = detail if isinstance(detail, Mapping) else {}
    for value in (
        body.get("code"),
        body.get("reason"),
        body.get("error"),
        nested.get("code"),
        nested.get("reason"),
    ):
        if (found := safe_code(value)) is not None:
            return found
    bare = safe_code(detail)
    return bare if bare is not None and "_" in bare else None


def status_code(status: int) -> str:
    """The fixed code of an HTTP denial."""
    return STATUS_CODES.get(status, UNAVAILABLE)


def advice(code: str, status: int | None = None) -> Advice:
    """The fixed advice for a code, else for its HTTP status."""
    if code in _CODE_ADVICE:
        return _CODE_ADVICE[code]
    if status is None:  # a generic code stands for its status
        status = next((s for s, generic in STATUS_CODES.items() if generic == code), None)
    if status is None:
        return _DEFAULT_ADVICE
    if status >= 500:
        return _UNAVAILABLE_ADVICE
    return _STATUS_ADVICE.get(status, _DEFAULT_ADVICE)


def refusal_payload(code: Any, status: int | None = None) -> dict[str, Any]:
    """``{code, status, retryable, next_step}``, plus ``escalate: true`` for an escalation.

    An unsafe ``code`` is dropped for the status's own. ``status`` is None when no HTTP answer
    was a refusal, or when it is not known."""
    found = safe_code(code)
    if found is None:
        found = "refused" if status is None else status_code(status)
    given = advice(found, status)
    payload: dict[str, Any] = {
        "code": found,
        "status": status,
        "retryable": given.retryable,
        "next_step": given.next_step,
    }
    if found in ESCALATION_CODES:
        payload["escalate"] = True
    return payload
