"""The guardian's read-only answer to "what does the provider show for this frame's group?".

An operator asks control (``tessera campaign salad-group-state``); control asks the one guardian
that holds the attempt's reservation with the read-only admin action ``group_state``; the
guardian, which alone holds the provider credential, makes a small bounded number of provider
GETs and answers in a closed shape. Nothing here writes the guardian database, fences a frame,
stops, releases or binds anything: it is a diagnostic read, never a verdict.

Identity used:

* ``provider_id``: the frame was bound, so the exact recorded group is read (one GET of the
  group, identity checked). A definite "group gone" 404 there is not taken as absence by
  itself: the exact-name read and a complete project list must prove it, exactly as for a lost
  create (at most three GETs in all).
* ``group_name``: the frame was never bound (``group_identity_unrecorded``), so the reservation's
  deterministic group name is looked up the way the guardian looks up a lost create
  (``_absence_observation``: an exact-name read, then the project list read); a name that is
  present is then read once for its state (at most two GETs; one ``read_absence`` request pair
  on a transport without the split reads).

Outcomes: ``exists`` (the provider shows the group, not stopped), ``stopped``, ``absent`` (only
an exact-name 404 AND a complete project list without the name) or ``unreadable`` (any error,
timeout, non-2xx other than a clean exact-name 404, a partial or failed list, or an ambiguous
answer). Fail closed: nothing that is not proven absent is ever ``absent``.

Rate: one provider read of this kind per guardian every GROUP_STATE_MIN_INTERVAL_SECONDS (a
refusal, not a read, inside it). It never spends the loop pass's lost-create absence slot, and
every GET runs under the guardian's own per-request alarm (``_send``) inside the admin request's
whole-request budget. No credential, provider body or path is ever part of the answer.
"""

from __future__ import annotations

import re

from .remote_execution_models import RemoteProposal

ACTION = "group_state"
OUTCOMES = frozenset({"exists", "stopped", "absent", "unreadable"})
IDENTITIES = frozenset({"provider_id", "group_name"})
# The provider states a group read may report (the transport's closed set).
PROVIDER_STATUSES = frozenset({"pending", "running", "stopped", "succeeded", "failed", "deploying"})
# The most provider GETs one answer may make (bound: group read, then name read + list read).
MAX_PROVIDER_READS = 3
GROUP_STATE_MIN_INTERVAL_SECONDS = 10.0
REPLY_KEYS = frozenset(
    {
        "reservation",
        "outcome",
        "identity_used",
        "identity_recorded",
        "provider_id",
        "group_name",
        "instance_count",
        "instance_counts_complete",
        "provider_status",
        "read_at",
        "provider_reads",
        "detail",
        "group_label",
    }
)
_RESERVATION = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LAST_READ_ATTRIBUTE = "_group_state_last_read_at"


def _token(value, default):
    return value if type(value) is str and _TOKEN.fullmatch(value) else default


def _failure_detail(error):
    """A closed token for a failed read: the transport's reason, ``timeout`` or the guardian's
    own closed refusal code; never error text that is not identifier-shaped."""
    if isinstance(error, TimeoutError):
        return "timeout"
    reason = getattr(error, "reason", None)
    if type(reason) is str and _TOKEN.fullmatch(reason):
        return reason
    if isinstance(error, ValueError) and len(error.args) == 1:
        return _token(error.args[0], "read_failed")
    return "read_failed"


def _counted(service, row, action, provider_id, reads):
    reads[0] += 1
    calling = getattr(service, "_calling", None)  # the call counter's purpose label (v0.150.0)
    if calling is None:
        return service._send(row, action, provider_id)
    with calling("operator_read"):
        return service._send(row, action, provider_id)


def _group_fields(observation):
    """``(provider_status, instance_count, counts_complete)`` from a group read, or None."""
    if type(observation) is not dict:
        return None
    state = observation.get("state")
    counts = observation.get("instance_status_counts")
    if state not in PROVIDER_STATUSES or type(counts) is not dict:
        return None
    values = list(counts.values())
    if any(type(v) is not int or v < 0 for v in values):
        return None
    complete = observation.get("instance_counts_complete", True)
    return state, sum(values), complete is True


def _from_group(answer, observation):
    fields = _group_fields(observation)
    if fields is None:
        return dict(answer, outcome="unreadable", detail="malformed_group_read")
    state, count, complete = fields
    return dict(
        answer,
        outcome="stopped" if state == "stopped" else "exists",
        provider_status=state,
        instance_count=count,
        instance_counts_complete=complete,
    )


def _absence(service, row, answer, reads):
    """The lost-create exact-name lookup (``_absence_observation``) as an answer. A name that
    is present returns None (the caller reads it); anything not proven is unreadable."""
    lists_before = service.list_reads
    try:
        observation = service._absence_observation(row)
    except Exception as error:  # noqa: BLE001 - every failure is unreadable, never absence
        return dict(answer, outcome="unreadable", detail=_failure_detail(error))
    finally:
        # One exact-name (or read_absence) request, plus the list read when one was made.
        reads[0] += 1 + max(0, service.list_reads - lists_before)
    if type(observation) is not dict:
        return dict(answer, outcome="unreadable", detail="malformed_absence_read")
    found = observation.get("group_not_found")
    listed = observation.get("list_read")
    if found is False:
        return None
    if found is not True:
        return dict(answer, outcome="unreadable", detail="malformed_absence_read")
    if listed == "absent":
        return dict(answer, outcome="absent", instance_count=0, detail="name_404_list_complete")
    detail = {
        "absent_partial": "list_partial",
        "unavailable": "list_unavailable",
        "present": "name_404_but_listed",
    }.get(listed, "malformed_absence_read")
    return dict(answer, outcome="unreadable", detail=detail)


def group_state(service, reservation):
    """The provider's read of ``reservation``'s container group (closed ``REPLY_KEYS``).

    Raises ``ValueError`` with a closed code (a refusal; no provider call was made) for a
    malformed reservation, one this guardian does not hold (``reservation_missing``) or a
    request inside the rate interval (``group_state_rate_limited``)."""
    if type(reservation) is not str or not _RESERVATION.fullmatch(reservation):
        raise ValueError("invalid_admin_request")
    row = service._row(reservation)  # reservation_missing: not held here
    now = service.clock()
    last = getattr(service, _LAST_READ_ATTRIBUTE, None)
    if last is not None and 0 <= now - last < GROUP_STATE_MIN_INTERVAL_SECONDS:
        raise ValueError("group_state_rate_limited")
    setattr(service, _LAST_READ_ATTRIBUTE, now)
    name = RemoteProposal.model_validate_json(row["proposal"]).selection.salad.group
    provider_id = row.get("provider_id") or None
    answer = dict(
        reservation=reservation,
        outcome="unreadable",
        identity_used="provider_id" if provider_id else "group_name",
        identity_recorded=provider_id is not None,
        provider_id=provider_id,
        group_name=name,
        instance_count=None,
        instance_counts_complete=None,
        provider_status=None,
        read_at=None,
        provider_reads=0,
        detail=None if provider_id else "group_identity_unrecorded",
        group_label=getattr(service, "group_label", None),
    )
    reads = [0]
    # Read as an admin call outside a pass: never a pass's cached group list (a fresh, complete
    # list is the only absence proof) and never its retry windows or absence budget.
    saved = (service.retry_windows, service._pass_lists, service._pass_started)
    service.retry_windows = service._pass_lists = service._pass_started = None
    try:
        if provider_id:
            result = _bound(service, row, provider_id, answer, reads)
        else:
            result = _unbound(service, row, answer, reads)
    finally:
        service.retry_windows, service._pass_lists, service._pass_started = saved
    result["provider_reads"] = reads[0]
    result["read_at"] = service.clock()
    assert set(result) == REPLY_KEYS and result["outcome"] in OUTCOMES
    return result


def _bound(service, row, provider_id, answer, reads):
    try:
        result = _counted(service, row, "read_group", provider_id, reads)
    except Exception as error:  # noqa: BLE001 - only the gone case below reads on
        if getattr(error, "reason", None) != "group_gone":
            return dict(answer, outcome="unreadable", detail=_failure_detail(error))
        # The recorded group answered a definite 404: absent only with the lost-create proof.
        proven = _absence(service, row, dict(answer, detail="group_gone"), reads)
        if proven is None:
            # The exact name is present again but the recorded group is gone: ambiguous.
            return dict(answer, outcome="unreadable", detail="group_gone_name_present")
        return proven
    if result.status != "observed":
        return dict(answer, outcome="unreadable", detail="not_observed")
    return _from_group(answer, result.observation)


def _unbound(service, row, answer, reads):
    proven = _absence(service, row, answer, reads)
    if proven is not None:
        return proven
    # The exact name answered 2xx: the group exists. One read of it gives its state; if that
    # read fails the group still exists, but its status stays unknown.
    try:
        result = _counted(service, row, "read_group", None, reads)
    except Exception as error:  # noqa: BLE001
        return dict(answer, outcome="exists", detail="state_" + _failure_detail(error)[:58])
    if result.status != "observed":
        return dict(answer, outcome="exists", detail="state_not_observed")
    observed = _from_group(answer, result.observation)
    if observed["outcome"] == "unreadable":
        return dict(answer, outcome="exists", detail="state_malformed")
    return observed
