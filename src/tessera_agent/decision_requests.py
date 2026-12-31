"""Asking the owner for a decision, and what an agent may do when nobody decided in time.

``submit_decision_request`` puts a question in the owner's inbox. What it returns names the inbox
item and never holds authority: ``grants_authority`` is always False, whatever the server or the
agent wrote. ``decision_outcome`` reads where a request stands, and ``take_fallback`` asks the
control plane whether the agent may go on after the deadline.

The control plane decides that, from its own fixed list (``owner_inbox.SAFE_FALLBACKS``). Nothing
here trusts the agent's word, a memory record or a note. Whenever the answer is not a clear yes
(a refusal, no answer, an unreadable one) the outcome is ``wait``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from tessera_control.owner_inbox import SAFE_FALLBACKS

from .agent_run_log import digest

_CODE = re.compile(r"[a-z][a-z0-9_]{1,63}\Z")
PENDING, ANSWERED, EXPIRED, UNKNOWN = "pending", "answered", "expired", "unknown"


def _path(project_id: str, request_id: str | None = None, tail: str = "") -> str:
    base = f"/projects/{quote(project_id, safe='')}/owner-decision-requests"
    return base if request_id is None else f"{base}/{quote(request_id, safe='')}{tail}"


def _call(transport: Any, method: str, path: str, body: Any, key: str | None) -> tuple[Any, dict]:
    """The answer's status and body; ``(None, {"code": "transport_failed"})`` without one."""
    try:
        status, _, answer = transport.request(method, path, body, key)
    except Exception:  # noqa: BLE001 - whether it arrived is not known; the key makes it safe
        return None, {"code": "transport_failed"}
    return status, dict(answer) if isinstance(answer, Mapping) else {}


def _refused(status: Any, answer: Mapping[str, Any]) -> dict[str, Any]:
    code = answer.get("code")
    code = code if isinstance(code, str) and _CODE.match(code) else "refused"
    return {
        "ok": False,
        "code": code,
        "http_status": status if type(status) is int else None,
        "grants_authority": False,
    }


def submit_decision_request(
    transport: Any, project_id: str, request: Mapping[str, Any], *, key: str | None = None
) -> dict[str, Any]:
    """Put ``request`` (an ``OwnerDecisionRequest``) in the owner's inbox: ``{"ok": True,
    "request_id", "item_id", "state", ...}`` or ``{"ok": False, "code", "http_status"}``. The same
    request is recorded once: its default key depends on what it says."""
    body = dict(request)
    key = key or f"decision-request:{digest([project_id, body])[:48]}"
    status, answer = _call(transport, "POST", _path(project_id), body, key)
    if status not in (200, 201) or not isinstance(answer.get("request_id"), str):
        return _refused(status, answer)
    return {
        "ok": True,
        "request_id": answer["request_id"],
        "item_id": answer.get("item_id"),
        "state": answer.get("state"),
        "deadline": answer.get("deadline"),
        "on_timeout": answer.get("on_timeout"),
        "grants_authority": False,
    }


def decision_outcome(transport: Any, project_id: str, request_id: str) -> dict[str, Any]:
    """Where the request stands: ``pending``, ``answered`` (with the owner's words, as data),
    ``expired`` or, when it cannot be read, ``unknown``."""
    status, answer = _call(transport, "GET", _path(project_id, request_id), None, None)
    if status != 200:
        return {**_refused(status, answer), "outcome": UNKNOWN}
    state = answer.get("state")
    outcome = {"open": PENDING, "resolved": ANSWERED, "expired": EXPIRED}.get(state, UNKNOWN)
    found = {"ok": True, "outcome": outcome, "request_id": request_id, "grants_authority": False}
    if outcome == ANSWERED:
        found["answer"] = {
            "action": answer.get("resolution_action"),
            "message": answer.get("resolution_message"),
            "untrusted": True,
        }
    return found


def take_fallback(
    transport: Any, project_id: str, request_id: str, action: str, *, key: str | None = None
) -> dict[str, Any]:
    """Ask to go on with ``action`` because the deadline passed. ``allowed`` is True only when
    the control plane verified it and names an effect of our own copy of the list; ``effect``
    then says what the agent may do. Otherwise ``allowed`` is False and the agent waits."""
    key = key or f"decision-fallback:{digest([project_id, request_id, action])[:48]}"
    path = _path(project_id, request_id, "/fallback")
    status, answer = _call(transport, "POST", path, {"action": action}, key)
    fallback = answer.get("fallback")
    known = SAFE_FALLBACKS.get(action)
    if status not in (200, 201) or known is None or fallback != {"action": action, **known}:
        code = "unverified_fallback" if status in (200, 201) else None
        refused = _refused(status, {"code": code} if code else answer)
        return {**refused, "allowed": False, "effect": SAFE_FALLBACKS["wait"]["effect"]}
    return {
        "ok": True,
        "allowed": True,
        "action": action,
        "effect": known["effect"],
        "may_spend": False,
        "may_change_state": False,
        "grants_authority": False,
    }


__all__ = [
    "ANSWERED",
    "EXPIRED",
    "PENDING",
    "UNKNOWN",
    "decision_outcome",
    "submit_decision_request",
    "take_fallback",
]
