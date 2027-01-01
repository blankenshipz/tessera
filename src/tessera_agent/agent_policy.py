"""Per-agent policy: spend caps, concurrency, delegated auto-approval and sealed scopes.

A named agent (``chem-researcher``) runs under a policy file the operator owns
(``/etc/tessera/agents/<agent>.policy.json``). The loop host loads it with ``load_policy``,
which refuses a file (or directory) that is a symlink, writable by group or others, or owned by
anyone but a trusted uid (root by default): the agent's own process cannot change its caps, and
no tool writes the file.

The caps are enforced at the loop's tool boundary, in the loop host, before a call reaches the
control plane, and they only ever narrow. The platform's own checks (grant, project budget,
paid-route admission, the model-spend ledger's per-call and daily caps, delegation and
self-approval rules) all still run after them, unchanged:

* model spend: ``AgentSpendLedger`` wraps the run's ``SpendLedger``; a reservation that would
  take the agent's UTC-day model spend past ``model_cents_per_day`` is refused
  ``agent_cap_model_day`` before the control plane is asked (the loop then trips the run
  ``budget_exhausted`` with that code, a guard row in the run log).
* review jobs: a ``tessera_submit_review_job`` call is delegated model spend, so its
  ``budget_cents`` is held against the same UTC-day ``model_cents_per_day`` (with the run's own
  model calls and the agent's other review jobs that day) before it is sent, refused
  ``agent_cap_model_day`` past it (or without an integer budget or an idempotency key). The hold
  counts the job's whole budget (the receipt's actual cost is not read back) and is released
  only when the control plane definitely refused the submit; a re-sent submit under the same key
  is not held twice. The control plane still checks the destination, tier, data classes, sealed
  inputs and job budget, and holds an approval-tier job for a person.
* compute: ``PolicyToolExecutor`` checks every ``tessera_submit_campaign`` preview and commit:
  the campaign's cap (what the platform reserves for it) against ``compute_cents_per_campaign``
  (``agent_cap_campaign``), and with the agent's other charged campaigns against
  ``compute_cents_per_day`` (UTC day, ``agent_cap_compute_day``) and ``compute_cents_per_week``
  (ISO week, UTC, ``agent_cap_compute_week``); a campaign without a readable cap is refused
  ``agent_cap_campaign``.
* concurrency, through the layered limits of ADR 0254 (``tessera_control.campaign_limits``):
  - live campaigns: at most the lowest of the policy's ``max_live_campaigns`` and the project's
    human-set ``max_concurrency`` layer (read through ``ConcurrencyLayers``) of the agent's
    campaigns submitted, approved or running (``agent_cap_concurrency``, naming the binding
    layer);
  - campaign width: the policy's ``max_concurrent_stages`` is written as the campaign layer
    (``max_concurrent_stages``, an agent-set limit) on every campaign the agent submits, and a
    ``tessera_limit_campaign_concurrency`` call is checked against the policy and the campaign's
    own layered view first: it may only lower (or keep) the campaign's limit, a first limit
    only at or below the policy and the binding human/operator layer; any raise is refused
    ``agent_cap_concurrency`` because a person raises limits (ADR 0281; the server refuses an
    agent's raise again with the same code). No agent call touches the project, operator or
    route layers, and none can raise them.
* operations on the agent's own campaigns (ADR 0281, ``agent_ops``): pause, resume, cancel,
  cancel one stage, the stage retry (``tessera_rerun_campaign`` of infrastructure-failed stages:
  a new campaign under the compute caps, approved by a person) and the concurrency limit go
  through ``AgentOps``: own campaign only (``not_own_campaign``), a plain-words reason, an
  idempotency key, at most six per campaign per hour and no resume within five minutes of the
  agent's own pause. Every attempt is audited on the campaign's proposal.
* sealed scopes: a call to a holdout or scorer tool, a campaign that declares a holdout
  (would open the sealed scorer), or any call whose arguments name a scope the policy lists as
  sealed is refused ``sealed_partition`` (the platform's own code for sealed partitions), at
  preview and at commit.
* approval: the loop's own run never approves a campaign of this agent (``self_approval``,
  also refused by the platform). ``approval_route`` says whether a submitted campaign may be
  approved under the owner's delegation named in the policy (only within
  ``auto_approve.max_campaign_cents``) or waits for the owner.

* unknown outcomes: a submit or a stage retry is recorded in the host store as an open commit
  intent before it is sent. While no definite answer settled it (``classify_outcome``,
  ``settles``) it counts against the compute and live-campaign caps like a submitted campaign,
  a second submission of the same specification is refused ``submission_outcome_unknown``, and a
  re-send under its own key only asks for the outcome, so it is not checked against caps again.

What is left of a cap is read and taken under one lock (``cap_lock``), so runs that work at the
same time, in one process or several, never exceed it together.

Any failure to read the policy state is a refusal (``agent_policy_unavailable``): fail closed.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from tessera_control.campaign_holdout import SEALED_PARTITION
from tessera_control.tool_registry import Refusal
from tessera_control.tool_registry_models import canonical_json_bytes, sha256_hex
from tessera_control.trusted_files import (
    DIRECTORY_OWNER,
    DIRECTORY_WRITABLE,
    NOT_REGULAR,
    OWNER,
    UNREADABLE,
    WRITABLE,
    trust_problem,
)

from .agent_ops import DONE, FAILED, OPS_TOOLS, AgentOps, outcome_of
from .agent_proposals import LIVE, ProposalLog, charged, describe_request, valid_agent_name
from .model_spend_client import CAP_EXCEEDED, Reservation
from .model_spend_client import UNAVAILABLE as MODEL_SPEND_UNAVAILABLE
from .remote_reasoning_store import ReasoningStore, utc_day

AGENT_CAP_MODEL_DAY = "agent_cap_model_day"
# One call's worst case is above a cap by itself, so no new day admits it: above the agent's whole
# daily cap, or above the control plane's per-call cap (or its whole daily one).
AGENT_CAP_MODEL_CALL = "agent_cap_model_call"
MODEL_SPEND_CALL_CAP = "model_spend_call_cap_exceeded"
AGENT_CAP_CAMPAIGN = "agent_cap_campaign"
AGENT_CAP_COMPUTE_DAY = "agent_cap_compute_day"
AGENT_CAP_COMPUTE_WEEK = "agent_cap_compute_week"
AGENT_CAP_CONCURRENCY = "agent_cap_concurrency"
AGENT_POLICY_UNAVAILABLE = "agent_policy_unavailable"
AGENT_PROPOSAL_SUBMITTED = "agent_proposal_submitted"
SUBMISSION_OUTCOME_UNKNOWN = "submission_outcome_unknown"
SELF_APPROVAL = "self_approval"
OUTSIDE_DELEGATION = "outside_delegation"
REFUSAL_CODES = (
    AGENT_CAP_MODEL_DAY,
    AGENT_CAP_MODEL_CALL,
    AGENT_CAP_CAMPAIGN,
    AGENT_CAP_COMPUTE_DAY,
    AGENT_CAP_COMPUTE_WEEK,
    AGENT_CAP_CONCURRENCY,
    AGENT_POLICY_UNAVAILABLE,
    AGENT_PROPOSAL_SUBMITTED,
    SUBMISSION_OUTCOME_UNKNOWN,
    SEALED_PARTITION,
    SELF_APPROVAL,
    OUTSIDE_DELEGATION,
)
SUBMIT_TOOL = "tessera_submit_campaign"
REVIEW_SUBMIT_TOOL = "tessera_submit_review_job"
# The hold a review job's budget takes in ``agent_model_spend`` (one per idempotency key).
_REVIEW_HOLD = "review-job:"
# Control-plane answers that do not prove the submit did not land (ADR 0340): a timeout, a
# conflict (an idempotent replay or an in-flight request under the same key may answer 409
# while the job exists) and a rate limit. Every 5xx, a transport failure and a refusal with no
# HTTP status are uncertain too, so the hold stays (fail closed).
_UNCERTAIN_4XX = frozenset({408, 409, 429})


def _definitely_not_created(outcome: Any) -> bool:
    """True only for a control-plane refusal that proves no review job was created: a 4xx
    status other than 408, 409 and 429. A refusal without an HTTP status is never treated as
    definite: it may be a transport failure, or come from an executor that does not report it."""
    if getattr(outcome, "refusal", None) is None:
        return False
    status = getattr(outcome, "http_status", None)
    return type(status) is int and 400 <= status < 500 and status not in _UNCERTAIN_4XX


# What is known about a mutating call after it was sent.
SUCCEEDED = "succeeded"
DEFINITELY_REFUSED = "definitely_refused"
DEFINITELY_NOT_SENT = "definitely_not_sent"
UNKNOWN = "unknown"
TRANSPORT_FAILED = "tool_transport_failed"


def classify_outcome(outcome: Any) -> str:
    """One of the four outcomes of a mutating call. An executor that saw the answer says so
    itself (``ToolOutcome.certainty``); otherwise it is read from the refusal and its status. A
    refusal without a status that is no transport failure was made in this process, before
    anything was sent."""
    found = getattr(outcome, "certainty", None)
    if found is not None:
        return found
    refusal = getattr(outcome, "refusal", None)
    if refusal is None:
        return SUCCEEDED
    status = getattr(outcome, "http_status", None)
    if status is None:
        return UNKNOWN if refusal.code == TRANSPORT_FAILED else DEFINITELY_NOT_SENT
    if status == 409 or _definitely_not_created(outcome):
        return DEFINITELY_REFUSED
    return UNKNOWN


# Refusals the control plane's commit route can give before it looks the idempotency key up: the
# tool is not registered, not an agent's or not mounted there now, or the request's form is not
# accepted. ``invalid_request`` is also a guardrail's answer after the lookup; the two look the
# same, so it proves nothing either.
_BEFORE_KEY_LOOKUP = frozenset({"tool_not_allowed", "tool_unavailable", "invalid_request"})


def settles(outcome: Any) -> bool:
    """Whether an answer to a RE-SENT call also says what became of the earlier send. A success
    does (the server replays the first result), and so does a coded refusal the server gives only
    after it looked the key up. Anything it can say before that proves nothing about the earlier
    send, which an earlier release or configuration may have accepted: a refusal of the
    credential (401, 403), of the tool or of the request's form (``_BEFORE_KEY_LOOKUP``, and a
    422 without a code), or a 404 without a code. Nor does a refusal of this process."""
    found = classify_outcome(outcome)
    if found != DEFINITELY_REFUSED:
        return found == SUCCEEDED
    if getattr(outcome, "http_status", None) in (401, 403):
        return False
    return outcome.refusal.code not in _BEFORE_KEY_LOOKUP


def submission_spec_sha256(arguments: Any) -> str | None:
    """The digest of a submission's specification: the platform's own where it parses, so two
    spellings of one specification match, else that of the specification as written."""
    spec = arguments.get("spec") if isinstance(arguments, Mapping) else None
    if spec is None:
        return None
    try:
        from tessera_control.campaign_models import parse_spec_json, spec_digest

        return spec_digest(parse_spec_json(json.dumps(spec)))
    except Exception:  # noqa: BLE001 - not a valid specification: compared as written
        return sha256_hex(canonical_json_bytes(spec))


APPROVE_TOOL = "tessera_delegated_approve_campaign"
# A tool that reads, opens or scores a holdout is the sealed scorer's surface: never an agent's.
# ``score`` is matched as a word between non-letters, so ``tessera_score_x`` is caught too
# (``\b`` does not separate ``_``) while ``scorecard`` or ``underscore`` are not.
_SEALED_TOOL = re.compile(r"holdout|sealed|(?<![a-z])scor(?:e|er|es|ers|ing)(?![a-z])")
_SCOPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_DELEGATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_CAPS = (
    "model_cents_per_day",
    "compute_cents_per_campaign",
    "compute_cents_per_day",
    "compute_cents_per_week",
    "max_live_campaigns",
    "max_concurrent_stages",
)
LIMIT_TOOL = "tessera_limit_campaign_concurrency"
LIMITS_VIEW_TOOL = "tessera_campaign_concurrency_limits"
SPEND_VIEW_TOOL = "tessera_project_spend"
# ADR 0254 layer names; ``agent_policy`` is this module's own, set by the owner in the file.
LAYER_AGENT_POLICY = "agent_policy"
LAYER_PROJECT = "project"
# The campaign layer's own bound (``campaign_steering.MAX_CONCURRENT_LIMIT``).
MAX_CONCURRENT_STAGES = 64


# The code of a run whose spend cannot be reserved because the ledger does not answer. It says
# nothing about a budget: the run waits and asks again.
SPEND_LEDGER_UNAVAILABLE = "spend_ledger_unavailable"
# Reservation codes that mean "not answered", never "over a cap".
LEDGER_OUTAGE_CODES = frozenset({MODEL_SPEND_UNAVAILABLE, AGENT_POLICY_UNAVAILABLE})


class PolicyError(ValueError):
    """The policy file is missing, unsafe or invalid: the agent does not run. ``code``, when set,
    is what the host prints for it: fixed words that name no path and no content."""

    def __init__(self, message: str = "", code: str | None = None):
        super().__init__(message)
        self.code = code


def key_names(keys: Iterable[Any]) -> str:
    """Sorted key names for an error message: escaped and bounded, never a value."""
    names = sorted(ascii(str(key))[1:-1] for key in keys)
    shown = [name if len(name) <= 64 else name[:64] + "..." for name in names[:20]]
    more = f" (+{len(names) - 20} more)" if len(names) > 20 else ""
    return ", ".join(shown) + more


def _known_only(raw: Mapping[Any, Any], allowed: Iterable[str], what: str) -> None:
    unknown = set(raw) - set(allowed)
    if unknown:
        raise PolicyError(
            f"unknown {what}: {key_names(unknown)} (allowed: {', '.join(sorted(allowed))})"
        )


@dataclass(frozen=True)
class AutoApprove:
    """Delegated approval within an owner-created delegation. Off unless a delegation is named;
    never above the per-campaign compute cap."""

    delegation_id: str | None = None
    max_campaign_cents: int = 0


@dataclass(frozen=True)
class AgentPolicy:
    agent: str
    project_id: str
    model_cents_per_day: int = 300
    compute_cents_per_campaign: int = 100
    compute_cents_per_day: int = 300
    compute_cents_per_week: int = 1000
    max_live_campaigns: int = 1
    max_concurrent_stages: int = 1
    auto_approve: AutoApprove = field(default_factory=AutoApprove)
    sealed_scopes: tuple[str, ...] = ()

    def __post_init__(self):
        if not valid_agent_name(self.agent):
            raise PolicyError("agent name is lower-case letters, digits, '-' or '_'")
        if not isinstance(self.project_id, str) or not _SCOPE.fullmatch(self.project_id):
            raise PolicyError("invalid project_id")
        for name in _CAPS:
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise PolicyError(f"{name} must be a non-negative integer")
        if not 1 <= self.max_concurrent_stages <= MAX_CONCURRENT_STAGES:
            raise PolicyError(f"max_concurrent_stages must be 1 to {MAX_CONCURRENT_STAGES}")
        if self.compute_cents_per_campaign > self.compute_cents_per_day:
            raise PolicyError("compute_cents_per_campaign exceeds compute_cents_per_day")
        if self.compute_cents_per_day > self.compute_cents_per_week:
            raise PolicyError("compute_cents_per_day exceeds compute_cents_per_week")
        auto = self.auto_approve
        if auto.delegation_id is not None and not _DELEGATION.fullmatch(str(auto.delegation_id)):
            raise PolicyError("invalid auto_approve.delegation_id")
        if type(auto.max_campaign_cents) is not int or auto.max_campaign_cents < 0:
            raise PolicyError("auto_approve.max_campaign_cents must be a non-negative integer")
        if auto.max_campaign_cents > self.compute_cents_per_campaign:
            raise PolicyError("auto_approve.max_campaign_cents exceeds the per-campaign cap")
        for scope in self.sealed_scopes:
            if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
                raise PolicyError("invalid sealed scope")

    @classmethod
    def from_dict(cls, raw: Any) -> AgentPolicy:
        if not isinstance(raw, Mapping):
            raise PolicyError("a policy is a JSON object")
        known = {"version", "agent", "project_id", "caps", "auto_approve", "sealed_scopes"}
        _known_only(raw, known, "policy fields")
        if raw.get("version") != 1:
            raise PolicyError("unsupported policy version (expected version 1)")
        caps = raw.get("caps", {})
        if not isinstance(caps, Mapping):
            raise PolicyError("caps is a JSON object")
        _known_only(caps, _CAPS, "caps")
        auto = raw.get("auto_approve") or {}
        if not isinstance(auto, Mapping):
            raise PolicyError("invalid auto_approve")
        _known_only(auto, {"delegation_id", "max_campaign_cents"}, "auto_approve fields")
        scopes = raw.get("sealed_scopes", [])
        if not isinstance(scopes, list):
            raise PolicyError("sealed_scopes is a list")
        return cls(
            agent=raw.get("agent"),
            project_id=raw.get("project_id"),
            **dict(caps),
            auto_approve=AutoApprove(auto.get("delegation_id"), auto.get("max_campaign_cents", 0)),
            sealed_scopes=tuple(sorted(set(scopes))),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "agent": self.agent,
            "project_id": self.project_id,
            "caps": {name: getattr(self, name) for name in _CAPS},
            "auto_approve": asdict(self.auto_approve),
            "sealed_scopes": list(self.sealed_scopes),
        }

    @property
    def digest(self) -> str:
        return sha256_hex(canonical_json_bytes(self.as_dict()))


_UNTRUSTED = {
    UNREADABLE: "file cannot be read",
    NOT_REGULAR: "file must be a regular file, not a link",
    WRITABLE: "file is writable by group or others",
    DIRECTORY_WRITABLE: "directory is writable by group or others",
    OWNER: "file is not owned by a trusted operator",
    DIRECTORY_OWNER: "directory is not owned by a trusted operator",
}


def load_policy(path: str | Path, *, trusted_uids: Iterable[int] = (0,)) -> AgentPolicy:
    """Read an owner-only policy file. ``trusted_uids``: who may own it (root by default)."""
    trusted = frozenset(trusted_uids)
    path = Path(path)
    problem = trust_problem(path, trusted)
    if problem is not None:
        raise PolicyError(f"the policy {_UNTRUSTED[problem]}", f"policy_file_{problem}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            raw = json.loads(handle.read(65536))
    except (OSError, ValueError) as error:
        raise PolicyError("the policy file is not readable JSON") from error
    return AgentPolicy.from_dict(raw)


class ConcurrencyLayers:
    """The ADR 0254 layers above the agent's own, read from the control plane with the run's
    credential (never the owner's). Every method raises on anything it cannot read, so the
    caller fails closed. ``executor`` is the run's unwrapped control executor and ``registry``
    the platform registry holding the two read tools and the limit tool."""

    def __init__(self, executor: Any, registry: Any):
        self.executor, self.registry = executor, registry

    def _call(self, name: str, arguments: Mapping[str, Any], key: str | None = None) -> Any:
        outcome = self.executor.direct(
            self.registry.spec(name), dict(arguments), idempotency_key=key, run_id=None
        )
        if outcome.refusal is not None:
            raise LookupError(outcome.refusal.code)
        return outcome.output

    def project_layers(self) -> list[dict[str, Any]]:
        """The project's human-set ``max_concurrency`` (absent when not configured: no grant
        can then be issued at all, so it never needs to bind here)."""
        found = self._call(SPEND_VIEW_TOOL, {})
        limits = found.get("limits") if isinstance(found, Mapping) else None
        if limits is None:
            return []
        value = limits.get("max_concurrency") if isinstance(limits, Mapping) else None
        if type(value) is not int or value < 0:
            raise ValueError("unreadable project concurrency layer")
        return [{"layer": LAYER_PROJECT, "value": value, "set_by": "human"}]

    def campaign_view(self, campaign_id: str) -> Mapping[str, Any]:
        """``GET /campaigns/{id}/concurrency-limits`` (``campaign_limits.limits_view``)."""
        found = self._call(LIMITS_VIEW_TOOL, {"campaign_id": campaign_id})
        if not isinstance(found, Mapping) or not isinstance(found.get("layers"), list):
            raise ValueError("unreadable campaign concurrency view")
        return found

    def stage_status(self, campaign_id: str) -> Mapping[str, Any]:
        """``GET /campaigns/{id}/stage-status`` (codes, ages and counts only)."""
        found = self._call("tessera_campaign_stage_status", {"campaign_id": campaign_id})
        if not isinstance(found, Mapping) or not isinstance(found.get("stages"), list):
            raise ValueError("unreadable stage status")
        return found

    def set_campaign_width(self, campaign_id: str, width: int, key: str) -> Any:
        """Write the agent's width as the campaign layer (an agent-set limit, ADR 0254)."""
        campaign = self._call("tessera_get_campaign", {"campaign_id": campaign_id})
        revision = campaign.get("revision") if isinstance(campaign, Mapping) else None
        if type(revision) is not int:
            raise ValueError("unreadable campaign revision")
        return self._call(
            LIMIT_TOOL,
            {
                "campaign_id": campaign_id,
                "expected_revision": revision,
                "max_concurrent_stages": width,
                "reason": "agent policy width",
            },
            key,
        )


def campaign_layer(view: Mapping[str, Any]) -> tuple[int | None, str | None]:
    """(the campaign's own limit, who set it) from a limits view."""
    for layer in view.get("layers") or ():
        if isinstance(layer, Mapping) and layer.get("layer") == "campaign":
            value = layer.get("value")
            return (value if type(value) is int else None), layer.get("set_by")
    return None, None


def _walk(value: Any) -> Iterable[tuple[str, Any]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), item
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def sealed_refusal(policy: AgentPolicy, tool: str, arguments: Any) -> Refusal | None:
    """``sealed_partition`` when the call touches the sealed scorer or a sealed scope."""
    if _SEALED_TOOL.search(tool):
        return Refusal(
            SEALED_PARTITION, "Agents never read, open or score a holdout (the sealed scorer)."
        )
    sealed = set(policy.sealed_scopes)
    for key, item in _walk(arguments):
        if (
            key in {"holdout", "evaluation"}
            and isinstance(item, Mapping)
            and (key == "holdout" or item.get("holdout") is not None)
        ):
            return Refusal(
                SEALED_PARTITION,
                "An agent campaign may not declare a holdout: the sealed scorer is off limits.",
            )
        if isinstance(item, str) and item in sealed:
            return Refusal(
                SEALED_PARTITION, "The call names a sealed held-out scope; it is off limits."
            )
        if key in sealed:
            return Refusal(
                SEALED_PARTITION, "The call names a sealed held-out scope; it is off limits."
            )
    return None


def _week_start(day: str) -> str:
    moment = datetime.fromisoformat(day)
    return (moment - timedelta(days=moment.weekday())).date().isoformat()


def cap_lock(store: ReasoningStore, *scope: str) -> Any:
    """Hold ``scope`` of this store until the returned file is closed (use it in a ``with``).

    What a cap still allows is read, and then taken with a record in the store. Under one lock no
    other run, thread or process of the state directory reads in between, so two runs never both
    take what only one may have. The lock ends with its holder, also when that crashes."""
    name = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:32]
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    held = os.fdopen(os.open(store.directory / f"cap-{name}.lock", flags, 0o600), "rb")
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
    except BaseException:
        held.close()
        raise
    return held


class AgentBudget:
    """The agent's caps and what is left of them, read from the reasoning store."""

    def __init__(
        self,
        policy: AgentPolicy,
        store: ReasoningStore,
        *,
        clock: Callable[[], float],
        layers: ConcurrencyLayers | None = None,
    ):
        """``layers``: the control plane's ADR 0254 layers. Without it only the policy's own
        layer is checked (the platform's admission still holds every other layer)."""
        self.policy, self.store, self.clock = policy, store, clock
        self.proposals = ProposalLog(store)
        self.layers = layers

    # -- model spend ------------------------------------------------------------------------
    def model_spent_today(self) -> float:
        today = utc_day(self.clock())
        rows = self.store.db.execute(
            "SELECT run_id, seq, op, cents FROM agent_model_spend WHERE agent=? AND utc_day=?",
            (self.policy.agent, today),
        ).fetchall()
        calls: dict[tuple[str, int], dict[str, float]] = {}
        for row in rows:
            calls.setdefault((row["run_id"], row["seq"]), {})[row["op"]] = float(row["cents"])
        total = 0.0
        for ops in calls.values():
            if "settled" in ops:
                total += ops["settled"]
            elif "released" not in ops:
                total += ops.get("reserved", 0.0)
        return total

    def model_lock(self) -> Any:
        """Held while a model reservation is checked against the agent's daily cap and recorded."""
        return cap_lock(self.store, "model", self.policy.project_id, self.policy.agent)

    def submission_lock(self) -> Any:
        """Held while a new campaign is checked and its intent opened. It covers the project: no
        two of its agents may have the same specification under way either."""
        return cap_lock(self.store, "submission", self.policy.project_id)

    def record_model(self, run_id: str, seq: int, op: str, cents: float) -> None:
        now = self.clock()
        self.store.db.execute(
            "INSERT OR IGNORE INTO agent_model_spend(agent,run_id,seq,op,cents,utc_day,"
            "observed_at) VALUES (?,?,?,?,?,?,?)",
            (self.policy.agent, run_id, seq, op, float(cents), utc_day(now), now),
        )
        self.store.db.commit()

    def model_day_of(self, run_id: str, seq: int) -> bool:
        return (
            self.store.db.execute(
                "SELECT 1 FROM agent_model_spend WHERE run_id=? AND seq=? AND op='reserved'",
                (run_id, seq),
            ).fetchone()
            is not None
        )

    def hold_state(self, run_id: str) -> tuple[int, bool]:
        """``(next_seq, live)`` of a model-spend hold that is not a loop call (a review job's):
        ``live`` when its latest reservation is neither settled nor released."""
        rows = self.store.db.execute(
            "SELECT seq, op FROM agent_model_spend WHERE agent=? AND run_id=?",
            (self.policy.agent, run_id),
        ).fetchall()
        if not rows:
            return 0, False
        last = max(int(row["seq"]) for row in rows)
        ops = {row["op"] for row in rows if int(row["seq"]) == last}
        return last + 1, "reserved" in ops and not ops & {"settled", "released"}

    # -- compute ----------------------------------------------------------------------------
    def _mine(self) -> list[dict]:
        return [
            p
            for p in self.proposals.list(agent=self.policy.agent)
            if p["project_id"] == self.policy.project_id
        ]

    def unresolved(self, *, exclude: str | None = None) -> list[dict]:
        """Open commit intents that may have created a campaign no proposal is charged for yet."""
        held = []
        for intent in self.store.open_commit_intents(
            project_id=self.policy.project_id, agent=self.policy.agent
        ):
            pid = intent["proposal_id"]
            if pid is None or pid == exclude:
                continue
            proposal = self.proposals.show(pid)
            if proposal is None or not charged(proposal):
                held.append(intent)
        return held

    def compute_charged(self, *, exclude: str | None = None) -> tuple[int, int]:
        """Cents charged to (UTC day, ISO week) by the agent's submitted campaigns and by the
        submissions whose outcome is not known."""
        today = utc_day(self.clock())
        week = _week_start(today)
        day_total = week_total = 0
        for p in self._mine():
            if p["proposal_id"] == exclude or not charged(p):
                continue
            at = p.get("submitted_at")
            cost = p.get("est_cost_cents")
            # Fail closed: a charged campaign with an unreadable cost counts as the whole cap.
            cost = cost if type(cost) is int else self.policy.compute_cents_per_week
            when = utc_day(at) if at is not None else today
            if when == today:
                day_total += cost
            if _week_start(when) == week:
                week_total += cost
        for intent in self.unresolved(exclude=exclude):
            cost = intent["cost_cents"]
            cost = cost if type(cost) is int else self.policy.compute_cents_per_week
            when = utc_day(intent["opened_at"])
            if when == today:
                day_total += cost
            if _week_start(when) == week:
                week_total += cost
        return day_total, week_total

    def live_campaigns(self, *, exclude: str | None = None) -> int:
        live = sum(1 for p in self._mine() if p["state"] in LIVE and p["proposal_id"] != exclude)
        return live + len(self.unresolved(exclude=exclude))

    def concurrency_layers(self) -> list[dict[str, Any]]:
        """Every layer bounding the agent's live campaigns, the owner's policy first."""
        found = [
            {
                "layer": LAYER_AGENT_POLICY,
                "value": self.policy.max_live_campaigns,
                "set_by": "owner",
            }
        ]
        if self.layers is not None:
            for layer in self.layers.project_layers():
                if type(layer.get("value")) is not int or layer["value"] < 0:
                    raise ValueError("invalid concurrency layer")
                found.append(dict(layer))
        return found

    def concurrency_binding(self) -> tuple[int, str]:
        binding = min(self.concurrency_layers(), key=lambda layer: layer["value"])
        return binding["value"], binding["layer"]

    def concurrency_limit(self) -> int:
        return self.concurrency_binding()[0]

    def check_width(self, arguments: Any) -> Refusal | None:
        """A ``tessera_limit_campaign_concurrency`` call against the agent's layer and the
        campaign's own ADR 0254 view. Lower-only (ADR 0281): lowering or keeping the campaign's
        limit is the agent's; any raise is refused ``agent_cap_concurrency`` (a person raises
        limits), whoever set the current limit. A first limit (none set yet) stays at or below
        the policy's width and the binding human/operator layer."""
        args = arguments if isinstance(arguments, Mapping) else {}
        campaign, wanted = args.get("campaign_id"), args.get("max_concurrent_stages")
        if type(wanted) is not int or wanted < 1:
            return Refusal(AGENT_CAP_CONCURRENCY, "max_concurrent_stages must be a positive int.")
        if not campaign or not any(p.get("campaign_id") == campaign for p in self._mine()):
            return Refusal(AGENT_CAP_CONCURRENCY, "An agent steers only its own campaigns.")
        if wanted > self.policy.max_concurrent_stages:
            return Refusal(
                AGENT_CAP_CONCURRENCY,
                f"{wanted} stages exceeds this agent's campaign width "
                f"({self.policy.max_concurrent_stages}, layer {LAYER_AGENT_POLICY}).",
            )
        if self.layers is None:
            return None
        view = self.layers.campaign_view(campaign)
        current, _set_by = campaign_layer(view)
        if current is not None and wanted <= current:
            return None  # lowering (or equal: the server answers 409) is always the agent's
        if current is not None:
            return Refusal(
                AGENT_CAP_CONCURRENCY,
                f"{wanted} stages would raise the campaign's limit of {current}; an agent only "
                "lowers limits, a person raises them (ADR 0281).",
            )
        bounds = view.get("campaign_limit_bounds") or {}
        maximum = bounds.get("maximum")
        if type(maximum) is not int:
            raise ValueError("unreadable raise ceiling")
        if wanted > maximum:
            return Refusal(
                AGENT_CAP_CONCURRENCY,
                f"{wanted} stages exceeds the binding layer "
                f"({maximum}, layer {bounds.get('maximum_set_by')}).",
            )
        return None

    def check_campaign(self, arguments: Any, *, exclude: str | None = None) -> Refusal | None:
        policy = self.policy
        sealed = sealed_refusal(policy, SUBMIT_TOOL, arguments)
        if sealed is not None:
            return sealed
        cost = describe_request(arguments if isinstance(arguments, Mapping) else {})[
            "est_cost_cents"
        ]
        if cost is None:
            return Refusal(AGENT_CAP_CAMPAIGN, "The campaign declares no readable cost cap.")
        if cost > policy.compute_cents_per_campaign:
            return Refusal(
                AGENT_CAP_CAMPAIGN,
                f"The campaign cap ({cost} cents) exceeds this agent's per-campaign cap "
                f"({policy.compute_cents_per_campaign} cents).",
            )
        live = self.live_campaigns(exclude=exclude)
        limit, layer = self.concurrency_binding()
        if live >= limit:
            return Refusal(
                AGENT_CAP_CONCURRENCY,
                f"This agent already has {live} live campaign(s); its limit is {limit} "
                f"(layer {layer}).",
            )
        day, week = self.compute_charged(exclude=exclude)
        if day + cost > policy.compute_cents_per_day:
            return Refusal(
                AGENT_CAP_COMPUTE_DAY,
                f"{day} cents charged today plus {cost} exceeds the daily compute cap "
                f"({policy.compute_cents_per_day} cents).",
            )
        if week + cost > policy.compute_cents_per_week:
            return Refusal(
                AGENT_CAP_COMPUTE_WEEK,
                f"{week} cents charged this week plus {cost} exceeds the weekly compute cap "
                f"({policy.compute_cents_per_week} cents).",
            )
        return None

    def apply_widths(self) -> list[dict]:
        """Write the policy's width as the campaign layer (an agent-set limit, ADR 0254) on
        each of the agent's running campaigns that does not have it yet; the outcome is
        annotated on the proposal (a new code only, so a repeated failure is not re-logged).
        Until then the campaign runs under the project, operator and route layers only."""
        if self.layers is None:
            return []
        width = self.policy.max_concurrent_stages
        done = []
        for p in self._mine():
            found = p.get("width") or {}
            if p["state"] != "running" or not p.get("campaign_id") or found.get("applied"):
                continue
            try:
                # ADR 0254: every set, a first one included, stays at or below the binding
                # project/operator/route layer, so the agent writes min(policy, that layer).
                wanted, bound_by = width, None
                view = self.layers.campaign_view(p["campaign_id"])
                for layer in view["layers"]:
                    if not isinstance(layer, Mapping) or layer.get("layer") == "campaign":
                        continue
                    value = layer.get("value")
                    if type(value) is int and value < wanted:
                        wanted, bound_by = value, layer.get("layer")
                if wanted < 1:
                    raise LookupError("binding_layer_zero")
                self.layers.set_campaign_width(
                    p["campaign_id"], wanted, f"agent-width-{p['proposal_id']}"
                )
                result = {"max_concurrent_stages": wanted, "applied": True}
                if bound_by is not None:
                    result["policy_width"], result["bound_by"] = width, str(bound_by)[:64]
            except Exception as error:  # noqa: BLE001 - recorded, never raised
                code = error.args[0] if isinstance(error, LookupError) and error.args else "failed"
                result = {"max_concurrent_stages": width, "applied": False, "code": str(code)[:64]}
            if result != found:
                done.append(
                    self.proposals.annotate(p["proposal_id"], now=self.clock(), width=result)
                )
        return done

    def approval_route(self, cost: int | None) -> dict[str, Any]:
        """``delegation`` only within the owner's delegation and its per-campaign cap."""
        auto = self.policy.auto_approve
        if auto.delegation_id is not None and type(cost) is int and cost <= auto.max_campaign_cents:
            return {"route": "delegation", "delegation_id": auto.delegation_id}
        return {"route": "owner"}

    def view(self) -> dict[str, Any]:
        """What the ``read_agent_budget`` tool returns: caps and what is left today/this week."""
        policy = self.policy
        model = self.model_spent_today()
        day, week = self.compute_charged()
        live = self.live_campaigns()
        layers = self.concurrency_layers()
        binding = min(layers, key=lambda layer: layer["value"])
        return {
            "agent": policy.agent,
            "policy_sha256": policy.digest,
            "caps": {name: getattr(policy, name) for name in _CAPS},
            "effective_max_live_campaigns": binding["value"],
            "concurrency_layers": layers,
            "binding_concurrency_layer": binding["layer"],
            "campaign_width": {
                "max_concurrent_stages": policy.max_concurrent_stages,
                "rule": "lower only (a person raises limits); a first limit at or below this "
                "and the binding project/operator/route layer (ADR 0254, ADR 0281)",
            },
            "auto_approve": {
                "enabled": policy.auto_approve.delegation_id is not None,
                "max_campaign_cents": policy.auto_approve.max_campaign_cents,
            },
            "model_cents_today": round(model, 6),
            "model_cents_remaining_today": max(round(policy.model_cents_per_day - model, 6), 0),
            "compute_cents_today": day,
            "compute_cents_remaining_today": max(policy.compute_cents_per_day - day, 0),
            "compute_cents_this_week": week,
            "compute_cents_remaining_this_week": max(policy.compute_cents_per_week - week, 0),
            "live_campaigns": live,
            "unresolved_submissions": len(self.unresolved()),
            "sealed_scope_count": len(policy.sealed_scopes),
            "note": "Caps narrow the platform's own limits; they never raise them.",
        }


class _LastAnswer:
    """A spend ledger's control client that keeps the last answer: the ledger drops which cap
    refused a reservation, and only a daily one is worth waiting for."""

    def __init__(self, control: Any):
        self.control, self.answer = control, None

    def call(self, *args, **kw) -> Any:
        self.answer = None
        self.answer = self.control.call(*args, **kw)
        return self.answer

    def __getattr__(self, name):
        return getattr(self.control, name)


class AgentSpendLedger:
    """Wraps a run's ``SpendLedger``: the agent's daily model cap is checked first, then the
    control plane's own reservation (with its per-call and daily caps) is asked as before.

    ``AGENT_CAP_MODEL_DAY`` and ``CAP_EXCEEDED`` mean that a new UTC day may admit the call. One
    that no day admits, or whose refusal does not say, gets ``AGENT_CAP_MODEL_CALL`` or
    ``MODEL_SPEND_CALL_CAP``."""

    def __init__(self, inner: Any, budget: AgentBudget):
        self.inner, self.budget, self._last = inner, budget, None
        if getattr(inner, "control", None) is not None:
            self._last = _LastAnswer(inner.control)
            self.inner = copy.copy(inner)  # the caller's own ledger is left as it is
            self.inner.control = self._last

    def _resets(self, worst_cents: float) -> bool:
        """Whether the control plane's refusal was its daily cap, and a whole day's cap would
        cover the call."""
        answer = None if self._last is None else self._last.answer
        if not isinstance(answer, Mapping) or answer.get("cap") != "daily":
            return False
        limit = answer.get("limit_cents")
        return type(limit) in {int, float} and float(worst_cents) <= limit

    def reserve(self, run_id, seq, worst_cents, project_id=None, grant_id=None) -> Reservation:
        try:
            held = self.budget.model_lock()
        except Exception:  # noqa: BLE001 - fail closed
            return Reservation(False, code=AGENT_POLICY_UNAVAILABLE)
        with held:
            return self._reserve(run_id, seq, worst_cents, project_id, grant_id)

    def _reserve(self, run_id, seq, worst_cents, project_id, grant_id) -> Reservation:
        try:
            if not self.budget.model_day_of(run_id, seq):
                if float(worst_cents) > self.budget.policy.model_cents_per_day:
                    return Reservation(False, code=AGENT_CAP_MODEL_CALL)
                spent = self.budget.model_spent_today()
                if spent + float(worst_cents) > self.budget.policy.model_cents_per_day:
                    return Reservation(False, code=AGENT_CAP_MODEL_DAY)
        except Exception:  # noqa: BLE001 - fail closed
            return Reservation(False, code=AGENT_POLICY_UNAVAILABLE)
        if grant_id is None:
            found = self.inner.reserve(run_id, seq, worst_cents, project_id)
        else:
            found = self.inner.reserve(run_id, seq, worst_cents, project_id, grant_id)
        if found.code == CAP_EXCEEDED and not self._resets(worst_cents):
            return replace(found, code=MODEL_SPEND_CALL_CAP)
        if found.allowed:
            try:
                self.budget.record_model(run_id, seq, "reserved", float(worst_cents))
            except Exception:  # noqa: BLE001 - fail closed
                # Kept: the run asks again under the same key, which answers with this one.
                return Reservation(False, code=AGENT_POLICY_UNAVAILABLE)
        return found

    def settle(self, call_id, run_id, seq, actual_cents, receipt_sha256):
        found = self.inner.settle(call_id, run_id, seq, actual_cents, receipt_sha256)
        self.budget.record_model(run_id, seq, "settled", float(actual_cents))
        return found

    def release(self, call_id, run_id, seq):
        found = self.inner.release(call_id, run_id, seq)
        if found:
            self.budget.record_model(run_id, seq, "released", 0.0)
        return found

    def __getattr__(self, name):
        return getattr(self.inner, name)


def review_budget_cents(arguments: Any) -> int | None:
    """A review job's top-level ``budget_cents`` (the loop schema is flat, ADR 0339); None if
    unreadable or if the arguments carry a ``body`` key, which could name another budget."""
    if not isinstance(arguments, Mapping) or "body" in arguments:
        return None
    cents = arguments.get("budget_cents")
    return cents if type(cents) is int and cents >= 0 else None


def _refusal(code: str, detail: str):
    from .agent_loop import ToolOutcome

    return ToolOutcome(refusal=Refusal(code, detail[:500]))


class PolicyToolExecutor:
    """The agent's tool boundary in the loop host: every remote call passes the policy first,
    then goes to the wrapped executor (the control plane, which checks everything again)."""

    def __init__(self, inner: Any, budget: AgentBudget):
        self.inner, self.budget = inner, budget
        self.policy, self.proposals = budget.policy, budget.proposals
        self.ops = AgentOps(budget.policy, budget.proposals, budget.clock)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _common(self, spec, arguments) -> Any:
        try:
            refusal = sealed_refusal(self.policy, spec.name, arguments)
        except Exception:  # noqa: BLE001 - fail closed
            return _refusal(AGENT_POLICY_UNAVAILABLE, "The agent policy could not be checked.")
        return None if refusal is None else _refusal(refusal.code, refusal.detail)

    def _record(self, run_id, state, arguments=None, pid=None, **fields):
        return self.proposals.record(
            agent=self.policy.agent,
            project_id=self.policy.project_id,
            run_id=run_id,
            state=state,
            now=self.budget.clock(),
            request=arguments,
            pid=pid,
            **fields,
        )

    def _pid(self, run_id, arguments) -> str:
        from .agent_proposals import proposal_id

        return proposal_id(self.policy.agent, run_id, describe_request(arguments)["request_sha256"])

    def _check(self, arguments, exclude=None):
        try:
            return self.budget.check_campaign(arguments, exclude=exclude)
        except Exception:  # noqa: BLE001 - fail closed
            return Refusal(AGENT_POLICY_UNAVAILABLE, "The agent's budget could not be read.")

    def read(self, spec, arguments, **kw):
        return self._common(spec, arguments) or self.inner.read(spec, arguments, **kw)

    def _open_intent(self, spec, arguments, kw, *, pid, cost, spec_sha256, detail=None) -> bool:
        """Record the call as an open intent before it is sent; False for a re-send."""
        sent = {"arguments": dict(arguments), "root_run_id": kw.get("root_run_id")}
        return self.budget.store.open_commit_intent(
            kw["idempotency_key"],
            project_id=self.policy.project_id,
            tool_name=spec.name,
            now=self.budget.clock(),
            detail={**(detail or {}), "sent": sent},
            agent=self.policy.agent,
            run_id=kw.get("run_id"),
            spec_sha256=spec_sha256,
            proposal_id=pid,
            preview_digest=kw.get("preview_digest"),
            cost_cents=cost,
        )

    def _resolve(self, key, outcome) -> None:
        self.budget.store.resolve_commit_intent(key, classify_outcome(outcome), self.budget.clock())

    def _resent(self, key) -> dict | None:
        """The open intent this key already has: the call was sent, or may have been, before.
        One without a proposal is the loop's own record: the call did not pass this policy yet."""
        found = None if not key else self.budget.store.commit_intent(key)
        admitted = found is not None and found["proposal_id"] is not None
        return found if admitted and found["resolution"] is None else None

    def _same_spec_open(self, wanted: str | None, key) -> Refusal | None:
        for intent in self.budget.store.open_commit_intents(project_id=self.policy.project_id):
            if (
                wanted is not None
                and intent["spec_sha256"] == wanted
                and intent["idempotency_key"] != key
            ):
                return Refusal(
                    SUBMISSION_OUTCOME_UNKNOWN,
                    "This exact specification was already sent and the platform's answer is not "
                    "known yet. It may have created the campaign, so it is not sent again; wait "
                    "until the first submission is settled.",
                )
        return None

    def _gate(self, spec, arguments, kw, phase):
        """``(pid, found, outcome)``: ``outcome`` is a refusal to return now, or None to go on.
        A proposal already submitted goes on unchecked only as a commit re-sent under the key
        it was submitted with (after a crash): the server replays its first result. Any other
        preview or commit of the same request in the same run would be a second campaign that
        skips the caps and the log, so it is refused (fail closed) and the log is unchanged."""
        refused = self._common(spec, arguments)
        run_id = kw.get("run_id")
        pid = self._pid(run_id, arguments)
        found = self.proposals.show(pid)
        try:
            if phase == "commit" and self._resent(kw.get("idempotency_key")) is not None:
                return pid, found, None  # admitted when it was first sent; this asks what happened
            same = self._same_spec_open(
                submission_spec_sha256(arguments), kw.get("idempotency_key")
            )
        except Exception:  # noqa: BLE001 - fail closed
            same = Refusal(AGENT_POLICY_UNAVAILABLE, "The open submissions could not be read.")
        if same is not None and refused is None:
            return pid, found, _refusal(same.code, same.detail)
        if found is not None and found["state"] not in {"proposed", "refused"}:
            key = kw.get("idempotency_key")
            if refused is None and (
                phase != "commit" or key is None or key != found.get("idempotency_key")
            ):
                refused = _refusal(
                    AGENT_PROPOSAL_SUBMITTED,
                    "This run already submitted this exact campaign; read its status instead "
                    "of submitting it again.",
                )
            return pid, found, refused
        refusal = refused.refusal if refused is not None else self._check(arguments, pid)
        if refusal is not None:
            self._record(run_id, "refused", arguments, code=refusal.code, phase=phase)
            return pid, found, _refusal(refusal.code, refusal.detail)
        return pid, found, None

    def preview(self, spec, arguments, **kw):
        if spec.name != SUBMIT_TOOL:
            return self._common(spec, arguments) or self.inner.preview(spec, arguments, **kw)
        pid, found, stop = self._gate(spec, arguments, kw, "preview")
        if stop is not None:
            return stop
        outcome = self.inner.preview(spec, arguments, **kw)
        if found is not None and found["state"] not in {"proposed", "refused"}:
            return outcome
        run_id = kw.get("run_id")
        if outcome.refusal is not None:
            self._record(run_id, "refused", arguments, code=outcome.refusal.code, phase="preview")
        else:
            self._record(run_id, "proposed", arguments, preview_digest=outcome.preview_digest)
        return outcome

    def commit(self, spec, arguments, **kw):
        if spec.name != SUBMIT_TOOL:
            return self._common(spec, arguments) or self.inner.commit(spec, arguments, **kw)
        try:
            held = self.budget.submission_lock()
        except Exception:  # noqa: BLE001 - fail closed: nothing was sent
            return _refusal(AGENT_POLICY_UNAVAILABLE, "The agent's budget could not be locked.")
        with held:  # until the intent holds the caps
            pid, found, stop = self._gate(spec, arguments, kw, "commit")
            if stop is not None:
                return stop
            key, cost = kw.get("idempotency_key"), describe_request(arguments)["est_cost_cents"]
            if not key:
                return _refusal("invalid_request", "A submission needs an idempotency key.")
            try:
                wanted = submission_spec_sha256(arguments)
                first = self._open_intent(
                    spec, arguments, kw, pid=pid, cost=cost, spec_sha256=wanted
                )
            except Exception:  # noqa: BLE001 - fail closed: nothing was sent
                return _refusal(AGENT_POLICY_UNAVAILABLE, "The submission could not be recorded.")
        outcome = self.inner.commit(spec, arguments, **kw)
        if classify_outcome(outcome) == UNKNOWN or not (first or settles(outcome)):
            # Not a refusal: the proposal and its intent stay open and hold the caps.
            return replace(outcome, certainty=UNKNOWN)
        if found is not None and found["state"] not in {"proposed", "refused"}:
            self._resolve(key, outcome)
            return outcome
        run_id = kw.get("run_id")
        if outcome.refusal is not None:
            self._record(run_id, "refused", arguments, code=outcome.refusal.code, phase="commit")
            self._resolve(key, outcome)
            return outcome
        self._record(run_id, "proposed", arguments, preview_digest=kw.get("preview_digest"))
        result = outcome.output if isinstance(outcome.output, Mapping) else {}
        campaign = (
            result.get("campaign_id")
            or (result.get("campaign") or {}).get("id")
            or result.get("id")
        )
        self._record(
            run_id,
            "submitted",
            # Steering applies to running campaigns only: ``AgentBudget.apply_widths`` writes
            # the width once the owner (or a delegation) approved and the campaign runs.
            width={
                "max_concurrent_stages": self.policy.max_concurrent_stages,
                "applied": False,
                "code": "awaiting_running",
            },
            pid=pid,
            campaign_id=campaign,
            spec_digest=result.get("spec_digest"),
            receipts=[r for r in (result.get("receipt_id"),) if r],
            idempotency_key=key,
            approval=self.budget.approval_route(cost),
        )
        self._resolve(key, outcome)  # after the proposal is charged: the hold never lapses
        return outcome

    def operate(self, spec, arguments, *, by: str = "agent", **kw):
        """An operation on one of the agent's own campaigns (ADR 0281): the sealed check, then
        ``AgentOps`` (own campaign, reason, key, rate), then the operation's own checks, then
        the control plane (which checks again). Every attempt on an own campaign is audited on
        its proposal; one naming another campaign is refused before the control plane."""
        action = OPS_TOOLS[spec.name]
        # The watchdog's own facts for its audit record (event ids, rule, digest), never sent.
        note = {k: v for k, v in dict(kw.pop("audit_note", None) or {}).items() if v is not None}
        run_id = kw.get("run_id")
        sealed = self._common(spec, arguments)
        try:
            proposal, refusal = self.ops.check(
                action,
                arguments,
                idempotency_key=kw.get("idempotency_key"),
                now=self.budget.clock(),
            )
        except Exception:  # noqa: BLE001 - fail closed
            return _refusal(AGENT_POLICY_UNAVAILABLE, "The proposal log could not be read.")
        if sealed is not None:
            refusal = sealed.refusal
        key = kw.get("idempotency_key")
        try:
            # A retry is a new campaign: held until its intent holds the caps, as in ``commit``.
            held = self.budget.submission_lock() if action == "retry" else contextlib.nullcontext()
        except Exception:  # noqa: BLE001 - fail closed: nothing was sent
            return _refusal(AGENT_POLICY_UNAVAILABLE, "The agent's budget could not be locked.")
        with held:
            try:
                resent = self._resent(key) if proposal is not None and action == "retry" else None
            except Exception:  # noqa: BLE001 - fail closed
                return _refusal(AGENT_POLICY_UNAVAILABLE, "The open submissions could not be read.")
            retry: dict[str, Any] = {}
            if resent is not None:
                refusal, retry = None, dict(resent["detail"])  # asks what became of the first send
            if refusal is None and action == "limit":
                try:
                    refusal = self.budget.check_width(arguments)
                except Exception:  # noqa: BLE001 - fail closed
                    refusal = Refusal(
                        AGENT_POLICY_UNAVAILABLE, "The campaign's concurrency layers did not read."
                    )
            if refusal is None and action == "retry" and resent is None:
                refusal, retry = self._check_retry(arguments, proposal, key)
            if refusal is not None:
                if proposal is not None:
                    self._audit(
                        proposal, action, arguments, "refused", refusal.code, run_id, by, **note
                    )
                return _refusal(refusal.code, refusal.detail)
            if action == "retry" and resent is None and not retry.get("replay"):
                try:
                    pid = self._pid(None, retry["request"])
                    wanted = describe_request(retry["request"])["request_sha256"]
                    self._open_intent(
                        spec,
                        arguments,
                        kw,
                        pid=pid,
                        cost=retry["cap"],
                        spec_sha256=wanted,
                        detail=retry,
                    )
                except Exception:  # noqa: BLE001 - fail closed: nothing was sent
                    return _refusal(AGENT_POLICY_UNAVAILABLE, "The retry could not be recorded.")
        outcome = self.inner.direct(spec, arguments, **kw)
        if classify_outcome(outcome) == UNKNOWN or not (resent is None or settles(outcome)):
            if resent is None:
                self._audit(
                    proposal, action, arguments, FAILED, TRANSPORT_FAILED, run_id, by, **note
                )
            return replace(outcome, certainty=UNKNOWN)
        kind, code = outcome_of(outcome)
        extra: dict[str, Any] = dict(note)
        if action == "limit" and isinstance(arguments, Mapping):
            extra["max_concurrent_stages"] = arguments.get("max_concurrent_stages")
        if action == "retry":
            extra["stages"] = retry.get("stages")
            extra["budget_cap_cents"] = retry.get("cap")
        self._audit(proposal, action, arguments, kind, code, run_id, by, **extra)
        if action == "retry" and kind == DONE and not retry.get("replay"):
            self._record_retry(outcome, retry, run_id, key)
        if action == "retry":
            self._resolve(key, outcome)
        return outcome

    def _audit(self, proposal, action, arguments, outcome, code, run_id, by, **extra):
        try:
            self.ops.record(
                proposal,
                action,
                arguments,
                outcome=outcome,
                code=code,
                run_id=run_id,
                by=by,
                now=self.budget.clock(),
                **extra,
            )
        except Exception:  # noqa: BLE001 - the call's answer stands; the run log keeps it
            pass

    def _check_retry(self, arguments, proposal, key) -> tuple[Refusal | None, dict]:
        """A stage retry is a NEW campaign: ``failed_stages`` mode with an explicit cap, every
        compute and live-campaign cap as for a submit, and (read with the run's credential)
        only stages whose latest attempt failed for an infrastructure reason."""
        from tessera_control.agent_campaign_ops import (
            AGENT_RETRY_MODE,
            AGENT_RETRY_NOT_INFRA,
            retryable_failure,
        )

        args = arguments if isinstance(arguments, Mapping) else {}
        cap = args.get("budget_cap_cents")
        if args.get("mode", "failed_stages") != "failed_stages" or type(cap) is not int or cap < 0:
            refusal = Refusal(
                AGENT_RETRY_MODE,
                "A retry re-runs only the failed stages and names its cap (budget_cap_cents).",
            )
            return refusal, {}
        keys = args.get("stage_keys")
        stages = sorted(str(k) for k in keys) if isinstance(keys, list) and keys else None
        if self.budget.layers is not None:
            try:
                view = self.budget.layers.stage_status(args.get("campaign_id"))
                found = {s["stage_key"]: s for s in view["stages"] if isinstance(s, Mapping)}
            except Exception:  # noqa: BLE001 - fail closed
                return Refusal(AGENT_POLICY_UNAVAILABLE, "The stage status did not read."), {}
            wanted = stages or sorted(k for k, s in found.items() if s.get("status") != "succeeded")
            for stage_key in wanted:
                latest = (found.get(stage_key) or {}).get("latest_attempt")
                status = (found.get(stage_key) or {}).get("status")
                if latest is None and status in {"skipped", "cancelled"}:
                    continue
                if not isinstance(latest, Mapping) or not retryable_failure(
                    latest.get("failure_class"), latest.get("exit_code")
                ):
                    return Refusal(
                        AGENT_RETRY_NOT_INFRA,
                        f"Stage {stage_key} did not end in an infrastructure failure; an agent "
                        "never retries a scientific or verdict failure.",
                    ), {}
            stages = wanted
        name = str((proposal or {}).get("hypothesis") or "campaign")
        pseudo = {
            "rerun_of": args.get("campaign_id"),
            "spec": {
                "name": f"Retry of {name}"[:200],
                "budget_cap_cents": cap,
                "stages": [{"key": k} for k in (stages or (proposal or {}).get("tests") or [])],
            },
        }
        retry = {"cap": cap, "stages": stages, "request": pseudo}
        pid = self._pid(None, pseudo)
        found_retry = self.proposals.show(pid)
        if found_retry is not None and found_retry["state"] not in {"proposed", "refused"}:
            if key is not None and key == found_retry.get("idempotency_key"):
                return None, {**retry, "replay": True}  # a crash re-send: the server replays
            return Refusal(
                AGENT_PROPOSAL_SUBMITTED,
                "This retry was already submitted; read its status instead of asking again.",
            ), retry
        try:
            same = self._same_spec_open(describe_request(pseudo)["request_sha256"], key)
        except Exception:  # noqa: BLE001 - fail closed
            same = Refusal(AGENT_POLICY_UNAVAILABLE, "The open submissions could not be read.")
        return same or self._check(pseudo), retry

    def _record_retry(self, outcome, retry, run_id, key) -> None:
        result = outcome.output if isinstance(outcome.output, Mapping) else {}
        campaign = result.get("campaign_id") or result.get("id")
        pseudo = retry["request"]
        pid = self._pid(None, pseudo)
        try:
            self._record(None, "proposed", pseudo, pid=pid, retry_of_run=run_id)
            self._record(
                None,
                "submitted",
                pid=pid,
                campaign_id=campaign,
                spec_digest=result.get("spec_digest"),
                idempotency_key=key,
                approval=self.budget.approval_route(retry["cap"]),
                width={
                    "max_concurrent_stages": self.policy.max_concurrent_stages,
                    "applied": False,
                    "code": "awaiting_running",
                },
            )
        except Exception:  # noqa: BLE001 - the campaign exists; the next sync shows it
            pass

    def submit_review(self, spec, arguments, **kw):
        """A review job request: the sealed check, then its budget held against the agent's
        daily model cap, then the control plane (which checks destination, tier, inputs and
        budget again and holds an approval-tier job for a person)."""
        refused = self._common(spec, arguments)
        if refused is not None:
            return refused
        key = kw.get("idempotency_key")
        cents = review_budget_cents(arguments)
        if not key or cents is None:
            return _refusal(
                AGENT_CAP_MODEL_DAY,
                "A review job names a top-level integer budget_cents (no body key) and is sent "
                "with an idempotency key.",
            )
        hold = _REVIEW_HOLD + str(key)
        try:
            with self.budget.model_lock():
                seq, live = self.budget.hold_state(hold)
                if not live:
                    spent = self.budget.model_spent_today()
                    if spent + cents > self.policy.model_cents_per_day:
                        return _refusal(
                            AGENT_CAP_MODEL_DAY,
                            f"This review job's budget ({cents} cents) would take the agent past "
                            "its daily model cap; read_agent_budget shows what is left today.",
                        )
                    self.budget.record_model(hold, seq, "reserved", float(cents))
                    seq += 1
        except Exception:  # noqa: BLE001 - fail closed
            return _refusal(AGENT_POLICY_UNAVAILABLE, "The agent's model spend could not be read.")
        outcome = self.inner.direct(spec, arguments, **kw)
        # Released only when the control plane definitely created no job; otherwise the hold
        # (new or replayed, always at ``seq - 1``) stays until the UTC day ends.
        # A credential refusal of a re-send says nothing about the first send, so it keeps it.
        if _definitely_not_created(outcome) and not (live and not settles(outcome)):
            try:
                self.budget.record_model(hold, seq - 1, "released", 0.0)
            except Exception:  # noqa: BLE001 - the hold stays: fail closed
                pass
        return outcome

    def direct(self, spec, arguments, **kw):
        if spec.name in OPS_TOOLS:
            return self.operate(spec, arguments, **kw)
        if spec.name == REVIEW_SUBMIT_TOOL:
            return self.submit_review(spec, arguments, **kw)
        refused = self._common(spec, arguments)
        if refused is not None:
            return refused
        if spec.name == APPROVE_TOOL:
            campaign = arguments.get("campaign_id") if isinstance(arguments, Mapping) else None
            try:
                mine = campaign is not None and any(
                    p.get("campaign_id") == campaign
                    for p in self.proposals.list(agent=self.policy.agent)
                )
            except Exception:  # noqa: BLE001 - fail closed
                return _refusal(AGENT_POLICY_UNAVAILABLE, "The proposal log could not be read.")
            if mine:
                return _refusal(
                    SELF_APPROVAL,
                    "An agent never approves its own campaign; the owner (or the owner's "
                    "delegated approver) decides.",
                )
            delegation = self.policy.auto_approve.delegation_id
            if delegation is None or arguments.get("delegation_id") != delegation:
                return _refusal(
                    OUTSIDE_DELEGATION, "This agent's policy names no such owner delegation."
                )
        return self.inner.direct(spec, arguments, **kw)


__all__ = [
    "AGENT_CAP_CAMPAIGN",
    "AGENT_CAP_COMPUTE_DAY",
    "AGENT_CAP_COMPUTE_WEEK",
    "AGENT_CAP_CONCURRENCY",
    "AGENT_CAP_MODEL_CALL",
    "AGENT_CAP_MODEL_DAY",
    "AGENT_POLICY_UNAVAILABLE",
    "AGENT_PROPOSAL_SUBMITTED",
    "MODEL_SPEND_CALL_CAP",
    "REFUSAL_CODES",
    "REVIEW_SUBMIT_TOOL",
    "SUBMISSION_OUTCOME_UNKNOWN",
    "AgentBudget",
    "ConcurrencyLayers",
    "AgentPolicy",
    "AgentSpendLedger",
    "AutoApprove",
    "PolicyError",
    "PolicyToolExecutor",
    "campaign_layer",
    "classify_outcome",
    "load_policy",
    "review_budget_cents",
    "sealed_refusal",
    "settles",
    "submission_spec_sha256",
]
