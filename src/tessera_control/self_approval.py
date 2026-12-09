"""The self-approval rule for delegated decisions (ADR 0122, ADR 0201, ADR 0203).

An agent may approve a campaign under an owner-signed delegation so the owner does not wait,
but never the agent that proposed the work, and never another run of the same agent-run tree.
``self_approval_code`` is checked inside the delegated approval's transaction, before anything
is written; a refusal carries the stable escalation code ``self_approval`` (or
``self_approval_undeterminable`` when the platform cannot tell) and hands the decision to the
owner.

Run identity. The loop runtime sends every control-plane call of a run with two headers it
fills itself (never from the model's arguments): ``X-Tessera-Agent-Run`` (the run) and
``X-Tessera-Agent-Run-Root`` (the root of its run tree, from the loop's parent lineage). A campaign
submitted through the loop's preview/commit records both on its ``campaign.submitted`` event,
in the submission's own transaction. Two calls are of the same run tree when their roots match.

The rule, for an approving credential that is not a person acting directly (a person's own
approval is the owner's decision and is unaffected):

* the campaign's submitting principal is unknown: ``self_approval_undeterminable``;
* the approver is the submitting principal: ``self_approval``;
* the campaign was submitted from a run tree, and the approver is a run of that tree:
  ``self_approval``;
* the campaign was submitted from a run tree, and the approver declares no run lineage (or a
  malformed one), or the recorded lineage does not read: ``self_approval_undeterminable``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

SELF_APPROVAL = "self_approval"
SELF_APPROVAL_UNDETERMINABLE = "self_approval_undeterminable"
RUN_HEADER = "X-Tessera-Agent-Run"
RUN_ROOT_HEADER = "X-Tessera-Agent-Run-Root"
RUN_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"
_RUN_ID = re.compile(RUN_ID_PATTERN)

_DETAIL = {
    SELF_APPROVAL: (
        "A delegated approval cannot come from the principal or the agent-run tree that "
        "submitted the campaign; the owner decides (nothing was approved)."
    ),
    SELF_APPROVAL_UNDETERMINABLE: (
        "The platform cannot tell whether this approver proposed the campaign; the owner "
        "decides (nothing was approved)."
    ),
}


def detail(code: str) -> str:
    return _DETAIL[code]


def agent_run(run_id: str | None, root_run_id: str | None) -> dict[str, str] | None:
    """A call's run identity from its headers, or None when it declares none. A declared but
    malformed identity is returned as ``{"invalid": ...}`` so the rule can fail closed."""
    if run_id is None and root_run_id is None:
        return None
    if (
        not isinstance(run_id, str)
        or not isinstance(root_run_id, str)
        or not _RUN_ID.fullmatch(run_id)
        or not _RUN_ID.fullmatch(root_run_id)
    ):
        return {"invalid": "malformed run identity"}
    return {"run_id": run_id, "root_run_id": root_run_id}


def submission_run(
    connection: sqlite3.Connection, campaign: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The run identity recorded when the campaign was submitted, or None when it was submitted
    outside an agent run. A recorded identity that does not read is ``{"invalid": ...}``."""
    rows = connection.execute(
        """SELECT payload_json FROM events WHERE project_id=? AND event_type='campaign.submitted'
        AND json_extract(payload_json, '$.campaign_id')=?""",
        (campaign["project_id"], campaign["id"]),
    ).fetchall()
    found: dict[str, Any] | None = None
    for row in rows:
        try:
            recorded = json.loads(row["payload_json"]).get("agent_run")
        except (ValueError, AttributeError):
            return {"invalid": "unreadable submission event"}
        if recorded is None:
            continue
        if (
            not isinstance(recorded, dict)
            or agent_run(recorded.get("run_id"), recorded.get("root_run_id")) != recorded
        ):
            return {"invalid": "unreadable recorded run identity"}
        found = recorded
    return found


def self_approval_code(
    connection: sqlite3.Connection,
    campaign: Mapping[str, Any],
    actor: Mapping[str, Any],
    run: Mapping[str, Any] | None,
    *,
    person: bool,
) -> str | None:
    """None when this approver may approve the campaign, else the refusal code. ``person``: the
    actor is a human acting directly (the owner's own decision; never refused here)."""
    if person:
        return None
    submitter = campaign["submitted_by_principal_id"]
    if not submitter or not actor.get("id"):
        return SELF_APPROVAL_UNDETERMINABLE
    if actor["id"] == submitter:
        return SELF_APPROVAL
    recorded = submission_run(connection, campaign)
    if recorded is None:
        return None  # submitted outside a run tree: the principal check is the whole rule
    if "invalid" in recorded or run is None or "invalid" in run:
        return SELF_APPROVAL_UNDETERMINABLE
    if run["root_run_id"] == recorded["root_run_id"]:
        return SELF_APPROVAL
    return None
