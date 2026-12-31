"""Explicit allowlisted HTTP calls; no generic proxy and no response/error logging."""

import base64
import hashlib
import json
import ssl
from urllib.parse import quote, urlencode

import httpx

from tessera_control.tool_refusals import OUTSIDE_DELEGATION, refusal_code, safe_code
from tessera_mcp.config import Config


class ControlError(Exception):
    """A refused or failed control call. ``denied_status`` is the HTTP status of an answer that
    was a plain denial; None for every other failure. ``status`` is the HTTP status of any
    refusal, and ``code`` the safe refusal code control sent with it, if it sent one. Nothing
    else of a refusal's body is kept."""

    denied_status: int | None = None
    status: int | None = None
    code: str | None = None


def _denied(status: int, code: str | None = None) -> ControlError:
    error = ControlError(f"Control API denied or rejected request (HTTP {status})")
    error.denied_status = error.status = status
    error.code = code
    return error


class ControlRefusal(ControlError):
    """A 409 refusal carrying the control's stable ``reason`` code."""

    status = 409

    def __init__(self, reason: str):
        super().__init__(f"Refused (HTTP 409): {reason}")
        self.reason = self.code = reason


class OutsideDelegation(ControlError):
    """A 409 ``outside_delegation``: the delegation's rule is not met.

    The owner is asked, unless control says the escalation was not recorded."""

    status = 409
    code = OUTSIDE_DELEGATION

    def __init__(self, reasons: list[str], escalation_recorded: bool = True):
        asked = (
            "The owner has been asked; do not retry in a loop."
            if escalation_recorded
            else "The escalation could not be recorded, so the owner was not asked; "
            "do not retry in a loop, tell the owner directly."
        )
        super().__init__(
            "Refused (HTTP 409 outside_delegation): the delegation's written rule is not met "
            f"(reasons: {', '.join(reasons) or 'unspecified'}). {asked}"
        )
        self.reasons = reasons
        self.escalation_recorded = escalation_recorded


class ControlNotSent(ControlError):
    """A keyed write whose connection was never established: control received nothing."""

    def __init__(self, key: str):
        super().__init__(
            "Control API unavailable: the connection failed, so the request was not sent "
            f"(idempotency key {key}); no automatic retry"
        )
        self.key = key


class ControlOutcomeUnknown(ControlError):
    """A keyed write that may have been applied: its answer was lost, a 5xx or unreadable.

    The message carries what an exact replay needs and never a token or a response body.
    ``replay`` names arguments the replay must also repeat (the tool computed them itself)."""

    def __init__(self, key: str, status: int | None = None, replay: dict | None = None):
        cause = "no usable answer" if status is None else f"HTTP {status}"
        extra = "".join(f" and {name} {value}" for name, value in (replay or {}).items())
        super().__init__(
            f"Outcome unknown ({cause}): the control API may have applied this write. To retry "
            f"safely, repeat the identical request with idempotency key {key}{extra}; a new key "
            "could apply it twice. No automatic retry"
        )
        self.key = key
        self.status = status

    def with_replay(self, **replay) -> "ControlOutcomeUnknown":
        return ControlOutcomeUnknown(self.key, self.status, replay)


MAX_ARTIFACT_BYTES = 65536
MAX_CONTEXT_JSON_BYTES = 128 * 1024
# A refusal body is read up to this bound, parsed whole, and only then cut for display.
MAX_REFUSAL_BYTES = 256 * 1024


def query_value(value: str) -> str:
    """One encoded query-string value (a slash stays data there)."""
    if not value or len(value) > 256 or value in {".", ".."}:
        raise ControlError("Invalid record identifier")
    return quote(value, safe="")


def segment(value: str) -> str:
    """One encoded path segment.

    The server unquotes the path before it routes, so an encoded slash would become a separator
    again and name another route: separators and control characters are refused, not encoded."""
    encoded = query_value(value)
    if any(c in "/\\" or ord(c) < 32 or ord(c) == 127 for c in value):
        raise ControlError("Invalid record identifier")
    return encoded


def _as_of(as_of_cursor) -> str:
    """The ``as_of_cursor`` query suffix of a pinned research read."""
    return "" if as_of_cursor is None else "?" + urlencode({"as_of_cursor": as_of_cursor})


# Stable codes a lock commit relays to the agent; prose is never relayed.
LOCK_COMMIT_REFUSALS = frozenset(
    {
        "preview_stale",
        "lock_escalated",
        "experiment_version_not_pending",
        "experiment_digest_stale",
        "experiment_current_changed",
        "experiment_content_invalid",
        "experiment_content_digest_changed",
        "score_kind_ambiguous",
    }
)

# Stable codes a score compute or record relays to the agent; prose never is.
SCORE_REFUSALS = frozenset(
    {
        "score_result_changed",
        "receipt_missing",
        "ledger_chain_broken",
        "campaign_required",
        "campaign_not_in_program",
        "scoring_terms_missing",
        "scoring_terms_not_enforced",
        "plan_terms_not_enforced",
        "score_terms_differ_from_plan",
        "score_output_unbound",
        "score_plan_mismatch",
        "score_pinned_input_missing",
        "score_input_invalid",
        "score_series_incomplete",
        "score_series_unplanned",
        "score_evidence_missing",
        "score_evidence_unplanned",
        "score_evidence_unbound",
        "score_evidence_misaligned",
        "score_declaration_missing",
        "score_declaration_unbound",
        "score_declaration_rule_mismatch",
        "score_declaration_basis_mismatch",
        "score_stage_not_planned",
        "score_stage_partial",
        "score_plan_unscored",
        "score_source_is_holdout",
        "score_prerequisite_missing",
        "score_prerequisite_failed",
        "honesty_battery_failed",
    }
)

GATE_COMPUTE_LOST = (
    "Outcome unknown: control gave no usable answer, and this gate compute may already be "
    "recorded. A retry counts as a second look. Read tessera_attempt_score_computes_list before "
    "repeating it. No automatic retry"
)

# A pinned read whose state moved (``as_of_cursor``).
CURSOR_REFUSALS = frozenset({"cursor_moved", "cursor_unstable"})

# Per-route allowlists of the documented 409 codes; tests/test_mcp_refusal_codes.py checks them
# against the research tool manifest, so a newly documented code cannot stay hidden.
MODULE_CONFIG_REFUSALS = frozenset(
    {
        "module_already_enabled",
        "module_config_refused",
        "module_no_state",
        "module_not_enabled",
        "module_nothing_to_change",
        "module_reenable_keeps_config",
        "module_revision_stale",
    }
)
MODULE_DISABLE_REFUSALS = frozenset({"module_not_enabled", "module_revision_stale"})
MODULE_PROPOSAL_REFUSALS = frozenset({"proposal_digest_stale", "proposal_not_pending"})
EXPERIMENT_PENDING_REFUSALS = frozenset(
    {"experiment_digest_stale", "experiment_version_not_pending"}
)
EXPERIMENT_VERSION_REFUSALS = frozenset(
    {"experiment_content_unchanged", "experiment_current_changed", "experiment_version_pending"}
)
EXPERIMENT_JUDGE_REFUSALS = frozenset({"experiment_not_locked"})
ENROLLMENT_REFUSALS = frozenset({"already_enrolled", "enrollment_already_pending"})
CONNECTOR_READ_REFUSALS = frozenset(
    {"connector_unknown", "data_config_invalid", "data_not_configured"}
)
CUT_READ_REFUSALS = frozenset(
    {
        "cut_not_ready",
        "cut_too_large",
        "dated_rows_invalid",
        "plan_seal_unreadable",
        "sealed_window_refused",
    }
)
INGEST_REFUSALS = frozenset(
    {
        "connector_broken",
        "connector_not_runnable",
        "connector_unknown",
        "ingest_request_invalid",
        "ingest_window_too_long",
    }
)
CUT_REFUSALS = frozenset(
    {"connector_broken", "connector_unknown", "plan_seal_unreadable", "sealed_window_refused"}
)
FOLD_CUT_REFUSALS = CUT_REFUSALS | {
    "fold_cut_lock_not_policy_fold",
    "fold_cut_pre_test_reaches_test",
    "fold_cut_reaches_sealed_window",
    "fold_cut_sealed_incomplete",
    "fold_cut_sessions_mismatch",
    "fold_cut_sessions_unpinned",
    "plan_terms_not_enforced",
    "plan_unresolvable",
    "scoring_terms_not_enforced",
}
DATA_REQUEST_REFUSALS = frozenset({"data_request_digest_stale", "data_request_not_pending"})
LICENCE_PROPOSE_REFUSALS = frozenset({"licence_policy_label_reserved"})
LICENCE_WITHDRAW_REFUSALS = frozenset({"licence_policy_digest_stale", "licence_policy_not_pending"})
LICENCE_REVOKE_REFUSALS = frozenset({"licence_policy_digest_stale", "licence_policy_not_active"})
# Ending a hung live check: the hang gate's terms and the agent steering guard (ADR 0281).
HANG_REFUSALS = frozenset(
    {
        "hang_not_running",
        "hang_not_fenced",
        "hang_fence_unknown",
        "hang_timestamp_unknown",
        "hang_too_early",
        "hang_action_in_flight",
        "agent_ops_reason",
        "agent_ops_rate",
        "agent_ops_too_soon",
    }
)
# A trading tool set's route refuses at use while the module is off, whatever was registered.
TRADING_REFUSALS = frozenset({"trading_module_disabled"})
# Refusals control words as "<code>: <prose>" with no ``code`` field; only the code is relayed.
APPROVE_REFUSAL_PREFIXES = frozenset({"review_delegation_not_named"})


async def _refusal_body(response) -> dict:
    """The bounded JSON object of a refusal, or {} (an unreadable refusal is still a refusal)."""
    content = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            if len(content) + len(chunk) > MAX_REFUSAL_BYTES:
                return {}
            content.extend(chunk)
        parsed = json.loads(content)
    except (httpx.HTTPError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class ControlClient:
    def __init__(self, config: Config, transport=None):
        self.config = config
        self.transport = transport

    async def _request(
        self,
        method,
        path,
        *,
        body=None,
        key=None,
        max_bytes=2 * 1024 * 1024,
        raise_refusal=False,
        relay_outside_delegation=False,
        refusal_codes=frozenset(),
        refusal_prefixes=frozenset(),
        lost_answer=None,
    ):
        """``lost_answer`` replaces the generic text when an unkeyed call that records something
        may have reached control but gave no usable answer."""
        headers = {
            "Authorization": "Bearer " + self.config.token(),
            "X-Agent-Destination": self.config.destination,
        }
        if key is not None:
            if not 1 <= len(key) <= 128 or any(ord(c) < 33 or ord(c) > 126 for c in key):
                raise ControlError("Idempotency key must be 1–128 printable non-space characters")
            headers["Idempotency-Key"] = key
        try:
            verify = (
                ssl.create_default_context(cafile=str(self.config.ca_file))
                if self.config.ca_file
                else True
            )
        except OSError:  # missing, unreadable or not a PEM bundle; never name the path
            raise ControlError(
                "Control CA bundle reference is unavailable or invalid; nothing was sent"
            ) from None
        status = None  # the answer's status once headers arrive
        try:
            async with httpx.AsyncClient(
                base_url=self.config.endpoint,
                timeout=20,
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
                verify=verify,
            ) as client:
                async with client.stream(method, path, json=body, headers=headers) as response:
                    status = response.status_code
                    # Read once: a streamed body cannot be read again.
                    refused = await _refusal_body(response) if status >= 400 else {}
                    if status == 409 and raise_refusal:
                        reason = safe_code(refused.get("reason"))
                        if reason is not None:
                            raise ControlRefusal(reason)
                    if status == 409 and relay_outside_delegation:
                        reasons = refused.get("reasons")
                        if refused.get("outside_delegation") is True and isinstance(reasons, list):
                            raise OutsideDelegation(
                                [r for r in reasons[:20] if safe_code(r) is not None],
                                # Absent on an older control, which does not report it.
                                escalation_recorded=refused.get("escalation_recorded") is not False,
                            )
                    if status == 409 and (refusal_codes or refusal_prefixes):
                        # Only a stable code from the caller's allowlist is relayed, never text.
                        for candidate in (refused.get("code"), refused.get("detail")):
                            if isinstance(candidate, str) and candidate in refusal_codes:
                                raise ControlRefusal(candidate)
                        detail = refused.get("detail")
                        for code in refusal_prefixes:
                            if isinstance(detail, str) and detail.startswith(code + ": "):
                                raise ControlRefusal(code)
                    if status not in {200, 201}:
                        if key is not None and (status >= 500 or 200 <= status < 300):
                            raise ControlOutcomeUnknown(key, status)
                        if lost_answer is not None and (status >= 500 or 200 <= status < 300):
                            raise ControlError(lost_answer)
                        # Only a safe code is relayed: the rest could be protected content.
                        raise _denied(status, refusal_code(refused))
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > max_bytes:
                            if key is not None:
                                raise ControlOutcomeUnknown(key)
                            raise ControlError(
                                lost_answer
                                or "Control response exceeds adapter serialization bound"
                            )
                        content.extend(chunk)
            answer = json.loads(content)
            if not isinstance(answer, dict):  # every control answer is a JSON object
                raise ValueError("not a JSON object")
            return answer
        except (httpx.HTTPError, ValueError) as error:
            if key is not None:
                if isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
                    raise ControlNotSent(key) from None
                # A ValueError before any answer is a body that could not be encoded: not sent.
                if status is not None or isinstance(error, httpx.HTTPError):
                    raise ControlOutcomeUnknown(key) from None
            if (
                lost_answer is not None
                and not isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)
                and (status is not None or isinstance(error, httpx.HTTPError))
            ):
                raise ControlError(lost_answer) from None
            raise ControlError(
                "Control API unavailable or invalid response; no automatic retry"
            ) from None

    async def status(self):
        return await self._request("GET", "/external-agent/status")

    async def me(self):
        """Who the configured token is (``GET /me``), read by the agent start guard (ADR 0202)."""
        return await self._request("GET", "/me")

    async def contexts(self, offset=0, limit=20):
        result = await self._request(
            "GET",
            self._collection("agent-contexts", offset, limit),
            max_bytes=MAX_CONTEXT_JSON_BYTES * limit,
        )
        for context in result["contexts"]:
            self._validate_context(context)
        return result

    async def context(self, context_id):
        result = await self._request(
            "GET", "/agent-contexts/" + segment(context_id), max_bytes=MAX_CONTEXT_JSON_BYTES
        )
        self._validate_context(result)
        return result

    @staticmethod
    def _validate_context(context):
        """Defense-in-depth output bound, not a substitute for backend disclosure authority."""
        if len(json.dumps(context).encode()) > MAX_CONTEXT_JSON_BYTES:
            raise ControlError("Context exceeds adapter serialization bound")
        if "content_base64" not in context:
            return
        encoded = context["content_base64"]
        try:
            if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_ARTIFACT_BYTES + 2) // 3):
                raise ValueError
            content = base64.b64decode(encoded, validate=True)
            if (
                len(content) > MAX_ARTIFACT_BYTES
                or context.get("size") != len(content)
                or context.get("sha256") != hashlib.sha256(content).hexdigest()
            ):
                raise ValueError
        except ValueError:
            raise ControlError("Invalid or oversized disclosed artifact context") from None

    async def proposals(self, offset=0, limit=20):
        return await self._request("GET", self._collection("agent-proposals", offset, limit))

    async def proposal(self, proposal_id):
        return await self._request("GET", "/agent-proposals/" + segment(proposal_id))

    async def propose(self, plan, provenance, idempotency_key):
        return await self._request(
            "POST",
            f"/projects/{segment(self.config.project_id)}/agent-proposals",
            body={"proposal_type": "task_plan", "plan": plan, "provenance": provenance},
            key=idempotency_key,
        )

    async def submit_campaign(self, spec, idempotency_key, predecessors=None):
        body = {"spec": spec}
        if predecessors:
            body["predecessors"] = dict(predecessors)
        return await self._request(
            "POST",
            f"/projects/{segment(self.config.project_id)}/campaigns",
            body=body,
            key=idempotency_key,
        )

    async def storage_retention_status(self):
        return await self._request("GET", "/storage-retention/status")

    async def storage_retention_plan(self):
        return await self._request("POST", "/storage-retention/plan", body={})

    async def storage_retention_apply(self, plan_digest):
        return await self._request(
            "POST",
            "/storage-retention/apply",
            body={"plan_digest": plan_digest},
        )

    async def list_campaign_providers(self):
        return await self._request("GET", "/admin/campaign-providers")

    async def list_salad_gpu_classes(self, days=14):
        if type(days) is not int or not 1 <= days <= 90:
            raise ControlError("days must be an integer from 1 to 90")
        return await self._request(
            "GET", f"/admin/campaign-providers/salad-gpu-classes?days={days}"
        )

    async def deploy_check_report(self):
        return await self._request("GET", "/admin/deploy-check")

    async def deploy_requests(self):
        return await self._request("GET", "/admin/deploy-requests")

    async def register_campaign_provider(self, body, idempotency_key):
        return await self._request(
            "POST",
            "/admin/campaign-providers",
            body=body,
            key=idempotency_key,
        )

    async def model_spend(self, project_id=None, days=7):
        """Model-spend totals for a project (read only; limits are set by a person)."""
        if type(days) is not int or not 1 <= days <= 90:
            raise ControlError("days must be an integer from 1 to 90")
        project = query_value(project_id or self.config.project_id)
        return await self._request("GET", f"/model-spend?project_id={project}&days={days}")

    async def issue_reasoning_grant(self, bounds, idempotency_key):
        """Issue a reasoning-only agent authority grant (a person's credential; ADR 0155)."""
        return await self._request(
            "POST",
            f"/projects/{segment(self.config.project_id)}/agent-authority-grants",
            body={"bounds": bounds, "request_id": None},
            key=idempotency_key,
            refusal_codes=frozenset({"model_spend_not_configured"}),
        )

    async def resolve_model_spend(self, call_id, outcome, actual_cents, reason, idempotency_key):
        """Close an open model-spend reservation as not_sent or spent (a person's credential)."""
        if outcome not in ("not_sent", "spent"):
            raise ControlError("outcome must be not_sent or spent")
        if (outcome == "spent") != (actual_cents is not None):
            raise ControlError("actual_cents is required for, and only for, outcome spent")
        if actual_cents is not None and (
            type(actual_cents) not in (int, float) or not 0 <= actual_cents <= 10**9
        ):
            raise ControlError("actual_cents must be a number of cents from 0 up")
        if not isinstance(reason, str) or not 1 <= len(reason) <= 500:
            raise ControlError("reason must be 1 to 500 characters")
        body = {"outcome": outcome, "reason": reason}
        if actual_cents is not None:
            body["actual_cents"] = actual_cents
        return await self._request(
            "POST",
            f"/model-spend/reservations/{segment(call_id)}/resolution",
            body=body,
            key=idempotency_key,
        )

    async def request_agent_loop_pause(self, project, body, key):
        """POST the agent-loop pause request; `project` is an already-escaped path segment."""
        return await self._request(
            "POST", f"/projects/{project}/agent-loop/pause", body=body, key=key
        )

    async def provider_trust(self):
        return await self._request("GET", "/admin/provider-trust")

    async def credential_health(self):
        return await self._request("GET", "/credential-health")

    async def campaign(self, campaign_id):
        return await self._request("GET", "/campaigns/" + segment(campaign_id))

    async def campaign_report(self, campaign_id, detail=False):
        suffix = "?detail=true" if detail else ""
        return await self._request("GET", f"/campaigns/{segment(campaign_id)}/report{suffix}")

    async def campaign_window_report(self, since, until, detail=False, limit=100):
        if not 1 <= limit <= 200:
            raise ControlError("limit must be 1–200")
        project = segment(self.config.project_id)
        query = urlencode(
            {
                "since": since,
                "until": until,
                "limit": limit,
                **({"detail": "true"} if detail else {}),
            }
        )
        return await self._request("GET", f"/projects/{project}/campaign-report?{query}")

    async def list_campaigns(self, offset=0, limit=50):
        if not 0 <= offset or not 1 <= limit <= 200:
            raise ControlError("Pagination requires offset >= 0 and limit 1–200")
        project = segment(self.config.project_id)
        return await self._request(
            "GET", f"/projects/{project}/campaigns?offset={offset}&limit={limit}"
        )

    STUCK_STATUSES = ("open", "acknowledged", "resolved", "all")

    async def list_stuck(self, status="open", limit=50):
        """Stuck-campaign findings of this project (campaign:read); read only."""
        if status not in self.STUCK_STATUSES or not 1 <= limit <= 200:
            raise ControlError("Stuck findings need a known status and limit 1–200")
        project = segment(self.config.project_id)
        return await self._request(
            "GET", f"/projects/{project}/campaign-stuck?status={status}&limit={limit}"
        )

    async def heavy_local_audit(self):
        """Heavy stages running on a local provider now, with reasons (campaign:read)."""
        project = segment(self.config.project_id)
        return await self._request("GET", f"/projects/{project}/campaign-stuck/heavy-local-audit")

    async def scan_stuck(self, idempotency_key):
        """Run the platform's detector now (detections are recorded on receipts)."""
        project = segment(self.config.project_id)
        return await self._request(
            "POST", f"/projects/{project}/campaign-stuck/scan", body={}, key=idempotency_key
        )

    async def acknowledge_stuck(self, finding_id, note, idempotency_key):
        """Mark one finding seen (campaign:cancel); the campaign itself is untouched."""
        if not isinstance(note, str) or len(note) > 500:
            raise ControlError("A note is at most 500 characters")
        project = segment(self.config.project_id)
        return await self._request(
            "POST",
            f"/projects/{project}/campaign-stuck/{segment(finding_id)}/acknowledge",
            body={"note": note},
            key=idempotency_key,
        )

    async def campaign_results(self, campaign_id):
        return await self._request("GET", f"/campaigns/{segment(campaign_id)}/results-digest")

    async def campaign_wave_results(self, wave_label, offset=0, limit=64):
        if not 0 <= offset or not 1 <= limit <= 64:
            raise ControlError("Pagination requires offset >= 0 and limit 1–64")
        project = segment(self.config.project_id)
        return await self._request(
            "GET",
            f"/projects/{project}/campaign-waves/{segment(wave_label)}/results-digest"
            f"?offset={offset}&limit={limit}",
        )

    async def campaign_comparison(self, campaign_id, **query):
        """Recorded-number deltas between stages; unset and empty arguments are left out."""
        given = urlencode({k: v for k, v in query.items() if v not in (None, [])}, doseq=True)
        return await self._request("GET", f"/campaigns/{segment(campaign_id)}/comparison?{given}")

    async def expand_campaign_wave(self, body):
        """Dry-run of a wave on the control plane: every expanded spec checked, nothing stored."""
        project = segment(self.config.project_id)
        return await self._request("POST", f"/projects/{project}/campaign-waves/expand", body=body)

    async def submit_campaign_wave(self, body, idempotency_key):
        project = segment(self.config.project_id)
        return await self._request(
            "POST", f"/projects/{project}/campaign-waves", body=body, key=idempotency_key
        )

    async def campaign_receipt(self, campaign_id):
        return await self._request("GET", f"/campaigns/{segment(campaign_id)}/receipt")

    async def list_snapshots(self, offset=0, limit=50):
        if not 0 <= offset or not 1 <= limit <= 200:
            raise ControlError("Pagination requires offset >= 0 and limit 1–200")
        project = segment(self.config.project_id)
        return await self._request(
            "GET", f"/projects/{project}/agent-snapshots?offset={offset}&limit={limit}"
        )

    async def get_snapshot(self, snapshot_id):
        project = segment(self.config.project_id)
        return await self._request(
            "GET", f"/projects/{project}/agent-snapshots/{segment(snapshot_id)}"
        )

    async def snapshot_license_labels(self, snapshot_id):
        project = segment(self.config.project_id)
        return await self._request(
            "GET", f"/projects/{project}/snapshots/{segment(snapshot_id)}/license-labels"
        )

    async def campaign_view(self, campaign_id, view):
        if view not in {
            "outputs",
            "logs",
            "budget",
            "grants",
            "retries",
            "holdout",
            "stage-status",
            "watch-facts",
            "concurrency-limits",
        }:
            raise ControlError("Unknown campaign view")
        return await self._request("GET", f"/campaigns/{segment(campaign_id)}/{view}")

    async def campaign_stage_watch(self, campaign_id, offset=0, limit=20):
        if not 0 <= offset or not 1 <= limit <= 100:
            raise ControlError("Pagination requires offset >= 0 and limit 1–100")
        return await self._request(
            "GET", f"/campaigns/{segment(campaign_id)}/stage-watch?offset={offset}&limit={limit}"
        )

    async def holdout_claims(self, partition_digest=None):
        project = segment(self.config.project_id)
        query = (
            "" if partition_digest is None else f"?partition_digest={query_value(partition_digest)}"
        )
        return await self._request("GET", f"/projects/{project}/holdout-claims{query}")

    async def standing_status(self):
        project = segment(self.config.project_id)
        return await self._request("GET", f"/projects/{project}/agent-standing-status")

    async def project_spend(self):
        project = segment(self.config.project_id)
        return await self._request("GET", f"/projects/{project}/agent-spend")

    async def gate_decisions(self, campaign_id):
        return await self._request("GET", f"/campaigns/{segment(campaign_id)}/gate-decisions")

    async def cancel_campaign(self, campaign_id, expected_revision, reason, idempotency_key):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/cancel",
            body={"expected_revision": expected_revision, "reason": reason},
            key=idempotency_key,
        )

    async def validate_campaign_spec(self, spec, predecessors=None):
        """Dry-run of submit on the control plane: same checks, nothing stored."""
        body = {"spec": spec}
        if predecessors:
            body["predecessors"] = dict(predecessors)
        return await self._request(
            "POST",
            f"/projects/{segment(self.config.project_id)}/campaign-specs/validate",
            body=body,
        )

    async def reduce_campaign_budget(
        self, campaign_id, expected_revision, budget_cap_cents, reason, idempotency_key
    ):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/budget-reduction",
            body={
                "expected_revision": expected_revision,
                "budget_cap_cents": budget_cap_cents,
                "reason": reason,
            },
            key=idempotency_key,
        )

    async def rerun_campaign(
        self, campaign_id, idempotency_key, mode="failed_stages", stage_keys=None, cap=None
    ):
        body: dict = {"mode": mode}
        if stage_keys is not None:
            body["stage_keys"] = list(stage_keys)
        if cap is not None:
            body["budget_cap_cents"] = cap
        return await self._request(
            "POST", f"/campaigns/{segment(campaign_id)}/rerun", body=body, key=idempotency_key
        )

    async def _steer(self, campaign_id, action, body, key):
        return await self._request(
            "POST", f"/campaigns/{segment(campaign_id)}/{action}", body=body, key=key
        )

    async def pause_campaign(self, campaign_id, expected_revision, reason, idempotency_key):
        body = {"expected_revision": expected_revision, "reason": reason}
        return await self._steer(campaign_id, "pause", body, idempotency_key)

    async def resume_campaign(self, campaign_id, expected_revision, reason, idempotency_key):
        body = {"expected_revision": expected_revision, "reason": reason}
        return await self._steer(campaign_id, "resume", body, idempotency_key)

    async def limit_campaign_concurrency(
        self, campaign_id, expected_revision, max_concurrent_stages, reason, idempotency_key
    ):
        body = {
            "expected_revision": expected_revision,
            "max_concurrent_stages": max_concurrent_stages,
            "reason": reason,
        }
        return await self._steer(campaign_id, "concurrency-limit", body, idempotency_key)

    async def cancel_campaign_stage(
        self, campaign_id, stage_key, expected_revision, reason, idempotency_key
    ):
        body = {"expected_revision": expected_revision, "reason": reason}
        return await self._steer(
            campaign_id, f"stages/{segment(stage_key)}/cancel", body, idempotency_key
        )

    async def end_hung_live_check(self, campaign_id, stage_key, attempt, reason, idempotency_key):
        body = {"attempt": attempt, "reason": reason}
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/stages/{segment(stage_key)}/end-hung-live-check",
            body=body,
            key=idempotency_key,
            refusal_codes=HANG_REFUSALS,
        )

    async def steer_campaign_placement(
        self, campaign_id, expected_revision, stage_key, pin, exclude, reason, idempotency_key
    ):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/placement-steering",
            body={
                "expected_revision": expected_revision,
                "stage_key": stage_key,
                "pin": pin,
                "exclude": list(exclude),
                "reason": reason,
            },
            key=idempotency_key,
        )

    async def list_pending_submissions(self, project_id, offset=0, limit=50):
        if not 0 <= offset or not 1 <= limit <= 100:
            raise ControlError("Pagination requires offset >= 0 and limit 1–100")
        return await self._request(
            "GET",
            f"/projects/{segment(project_id)}/submission-approvals"
            f"?status=pending&offset={offset}&limit={limit}",
        )

    async def read_submission(self, approval_id):
        return await self._request("GET", f"/submission-approvals/{segment(approval_id)}")

    async def cancel_submission(self, approval_id, expected_revision, reason, idempotency_key):
        return await self._request(
            "POST",
            f"/submission-approvals/{segment(approval_id)}/cancel",
            body={"expected_revision": expected_revision, "reason": reason},
            key=idempotency_key,
        )

    async def submit_cleared_campaign(self, approval_id, expected_revision, idempotency_key):
        return await self._request(
            "POST",
            f"/submission-approvals/{segment(approval_id)}/submit",
            body={"expected_revision": expected_revision},
            key=idempotency_key,
            raise_refusal=True,
        )

    async def record_gate_decision(
        self, campaign_id, expected_revision, decision, note, idempotency_key
    ):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/gate-decision",
            body={"expected_revision": expected_revision, "decision": decision, "note": note},
            key=idempotency_key,
        )

    async def list_approval_delegations(self, status=None, offset=0, limit=50):
        if not 0 <= offset or not 1 <= limit <= 100:
            raise ControlError("Pagination requires offset >= 0 and limit 1–100")
        query = f"?offset={offset}&limit={limit}"
        if status is not None:
            query += "&status=" + query_value(status)
        return await self._request(
            "GET", f"/projects/{segment(self.config.project_id)}/approval-delegations{query}"
        )

    async def get_approval_delegation(self, delegation_id):
        delegation = await self._request("GET", f"/approval-delegations/{segment(delegation_id)}")
        decisions = await self._request(
            "GET", f"/approval-delegations/{segment(delegation_id)}/decisions"
        )
        return {"delegation": delegation, "decisions": decisions}

    async def delegation_escalations(self, offset=0, limit=50):
        if not 0 <= offset or not 1 <= limit <= 100:
            raise ControlError("Pagination requires offset >= 0 and limit 1–100")
        return await self._request(
            "GET",
            f"/projects/{segment(self.config.project_id)}/delegation-escalations"
            f"?offset={offset}&limit={limit}",
        )

    async def unattended_authority(self):
        """What the project's agents may do without a person, and what needs one (ADR 0353)."""
        return await self._request(
            "GET", f"/projects/{segment(self.config.project_id)}/unattended-authority"
        )

    async def delegation_pending_campaigns(self, delegation_id, offset=0, limit=50):
        """The delegated approver's work list for one delegation (ADR 0353)."""
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 200:
            raise ControlError("Pagination requires offset >= 0 and limit 1–200")
        return await self._request(
            "GET",
            f"/approval-delegations/{segment(delegation_id)}/pending-campaigns"
            f"?offset={offset}&limit={limit}",
        )

    async def delegated_approve_campaign(
        self, campaign_id, delegation_id, expected_revision, expected_spec_digest, idempotency_key
    ):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/delegated-approval",
            body={
                "delegation_id": delegation_id,
                "expected_revision": expected_revision,
                "expected_spec_digest": expected_spec_digest,
            },
            key=idempotency_key,
            relay_outside_delegation=True,
        )

    async def delegated_gate_decision(
        self, campaign_id, delegation_id, rule, expected_revision, idempotency_key
    ):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/delegated-gate-decision",
            body={
                "delegation_id": delegation_id,
                "rule": rule,
                "expected_revision": expected_revision,
            },
            key=idempotency_key,
            relay_outside_delegation=True,
        )

    async def approve_campaign(
        self,
        campaign_id,
        expected_revision,
        expected_spec_digest,
        idempotency_key,
        review_delegation_id=None,
        no_review_delegation=False,
    ):
        """The ordinary approve body (``ApproveCampaign``). ``review_delegation_id`` binds one of
        the approver's own review delegations (ADR 0150); ``no_review_delegation`` states a
        deliberate manual review (ADR 0302). Unset options are omitted, as in the CLI."""
        body = {
            "expected_revision": expected_revision,
            "expected_spec_digest": expected_spec_digest,
        }
        if review_delegation_id is not None:
            body["review_delegation_id"] = review_delegation_id
        if no_review_delegation:
            body["no_review_delegation"] = True
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/approve",
            body=body,
            key=idempotency_key,
            refusal_prefixes=APPROVE_REFUSAL_PREFIXES,
        )

    async def revoke_campaign_release(
        self, campaign_id, release_id, expected_revision, reason, idempotency_key
    ):
        return await self._request(
            "POST",
            f"/campaigns/{segment(campaign_id)}/releases/{segment(release_id)}/revoke",
            body={"expected_revision": expected_revision, "reason": reason},
            key=idempotency_key,
        )

    def _collection(self, name, offset, limit):
        if not 0 <= offset or not 1 <= limit <= 100:
            raise ControlError("Pagination requires offset >= 0 and limit 1–100")
        return f"/projects/{segment(self.config.project_id)}/{name}?offset={offset}&limit={limit}"

    async def list_modules(self):
        return await self._request("GET", "/modules")

    async def module_status(self, module_id):
        return await self._request("GET", "/modules/" + segment(module_id))

    async def list_module_proposals(self, status=None):
        query = f"?status={query_value(status)}" if status else ""
        return await self._request("GET", "/modules/proposals" + query)

    async def propose_module_enable(self, module_id, config, expected_revision, idempotency_key):
        body = {"config": config, "expected_revision": expected_revision}
        return await self._request(
            "POST",
            f"/modules/{segment(module_id)}/enable",
            body=body,
            key=idempotency_key,
            refusal_codes=MODULE_CONFIG_REFUSALS,
        )

    async def propose_module_configure(self, module_id, config, expected_revision, idempotency_key):
        body = {"config": config, "expected_revision": expected_revision}
        return await self._request(
            "POST",
            f"/modules/{segment(module_id)}/configure",
            body=body,
            key=idempotency_key,
            refusal_codes=MODULE_CONFIG_REFUSALS,
        )

    async def propose_module_disable(self, module_id, expected_revision, idempotency_key):
        body = {"expected_revision": expected_revision}
        return await self._request(
            "POST",
            f"/modules/{segment(module_id)}/disable",
            body=body,
            key=idempotency_key,
            refusal_codes=MODULE_DISABLE_REFUSALS,
        )

    async def get_module_proposal(self, proposal_id):
        return await self._request("GET", "/modules/proposals/" + segment(proposal_id))

    async def withdraw_module_proposal(
        self, proposal_id, expected_proposal_digest, reason, idempotency_key
    ):
        body = {"expected_proposal_digest": expected_proposal_digest}
        if reason is not None:
            body["reason"] = reason
        return await self._request(
            "POST",
            f"/modules/proposals/{segment(proposal_id)}/withdraw",
            body=body,
            key=idempotency_key,
            refusal_codes=MODULE_PROPOSAL_REFUSALS,
        )

    async def module_delegated_decision(
        self,
        proposal_id,
        delegation_id,
        decision,
        expected_proposal_digest,
        rationale,
        idempotency_key,
    ):
        body = {
            "delegation_id": delegation_id,
            "decision": decision,
            "expected_proposal_digest": expected_proposal_digest,
        }
        if rationale is not None:
            body["rationale"] = rationale
        return await self._request(
            "POST",
            f"/modules/proposals/{segment(proposal_id)}/delegated-decision",
            body=body,
            key=idempotency_key,
            relay_outside_delegation=True,
            refusal_codes=MODULE_PROPOSAL_REFUSALS,
        )

    async def experiment_version(self, version_id, as_of_cursor=None):
        return await self._pinned_get("/experiments/versions/" + segment(version_id), as_of_cursor)

    async def experiment_delegated_decision(
        self,
        version_id,
        delegation_id,
        decision,
        expected_content_digest,
        rationale,
        idempotency_key,
    ):
        body = {
            "delegation_id": delegation_id,
            "decision": decision,
            "expected_content_digest": expected_content_digest,
        }
        if rationale is not None:
            body["rationale"] = rationale
        return await self._request(
            "POST",
            f"/experiment-definitions/versions/{segment(version_id)}/delegated-decision",
            body=body,
            key=idempotency_key,
            relay_outside_delegation=True,
            refusal_codes=EXPERIMENT_PENDING_REFUSALS,
        )

    async def experiment_lock_preview(self, version_id):
        return await self._request(
            "GET", f"/experiments/versions/{segment(version_id)}/lock-preview"
        )

    async def experiment_lock_commit(
        self,
        version_id,
        preview_digest,
        expected_content_digest,
        delegation_id,
        rationale,
        idempotency_key,
    ):
        body = {
            "preview_digest": preview_digest,
            "expected_content_digest": expected_content_digest,
        }
        if delegation_id is not None:
            body["delegation_id"] = delegation_id
        if rationale is not None:
            body["rationale"] = rationale
        return await self._request(
            "POST",
            f"/experiments/versions/{segment(version_id)}/lock-commit",
            body=body,
            key=idempotency_key,
            relay_outside_delegation=True,
            refusal_codes=LOCK_COMMIT_REFUSALS,
        )

    async def check_experiment_bindings(self, experiments):
        return await self._request(
            "POST", "/experiment-definitions/bindings/check", body={"experiments": experiments}
        )

    async def judge_experiment(self, experiment_id, metrics, version=None):
        body = {"metrics": metrics}
        if version is not None:
            body["version"] = version
        return await self._request(
            "POST",
            f"/experiment-definitions/{segment(experiment_id)}/judge",
            body=body,
            refusal_codes=EXPERIMENT_JUDGE_REFUSALS,
        )

    async def withdraw_experiment_version(
        self, version_id, expected_content_digest, reason, idempotency_key
    ):
        body = {"expected_content_digest": expected_content_digest}
        if reason is not None:
            body["reason"] = reason
        return await self._request(
            "POST",
            f"/experiments/versions/{segment(version_id)}/withdraw",
            body=body,
            key=idempotency_key,
            refusal_codes=EXPERIMENT_PENDING_REFUSALS,
        )

    async def list_experiments(
        self, type=None, kind=None, project_id=None, as_of_cursor=None, offset=None, limit=None
    ):
        """List experiments. ``type`` is run, plan, gate or all (the default: one typed read
        of every type the caller can see). ``kind`` is a plan/gate alias kept for the
        compatibility list. ``project_id`` scopes runs and defaults to this client's project;
        ``offset`` and ``limit`` page the runs.

        A caller that asked for no particular type or project gets what it may see: control
        refuses runs to an enrolled agent, so that 403 is followed by one read without them.
        An explicit type or project is never narrowed; its refusal is passed on."""
        if (offset is not None and offset < 0) or (limit is not None and not 1 <= limit <= 200):
            raise ControlError("Pagination requires offset >= 0 and limit 1–200")
        chosen = type or kind or "all"
        query: dict[str, str] = {"type": chosen}
        pid = project_id or self.config.project_id
        if chosen in {"run", "all"} and pid:
            query["project_id"] = pid
        for name, value in (("offset", offset), ("limit", limit), ("as_of_cursor", as_of_cursor)):
            if value is not None:
                query[name] = str(value)
        try:
            return await self._request(
                "GET", "/experiments?" + urlencode(query), refusal_codes=CURSOR_REFUSALS
            )
        except ControlError as refused:
            if (
                refused.denied_status != 403
                or type is not None
                or kind is not None
                or project_id is not None
                or "project_id" not in query
            ):
                raise
        # Without a project the list holds plans and gates only, and its project_id is null.
        del query["project_id"]
        return await self._request(
            "GET", "/experiments?" + urlencode(query), refusal_codes=CURSOR_REFUSALS
        )

    async def experiment_status(self, experiment_id, as_of_cursor=None):
        return await self._pinned_get("/experiments/" + segment(experiment_id), as_of_cursor)

    async def propose_experiment(self, content, idempotency_key):
        return await self._request(
            "POST", "/experiments", body={"content": content}, key=idempotency_key
        )

    async def propose_experiment_version(
        self, experiment_id, content, reason, expected_current_version, idempotency_key
    ):
        body = {"content": content}
        if reason is not None:
            body["reason"] = reason
        if expected_current_version is not None:
            body["expected_current_version"] = expected_current_version
        return await self._request(
            "POST",
            f"/experiments/{segment(experiment_id)}/versions",
            body=body,
            key=idempotency_key,
            refusal_codes=EXPERIMENT_VERSION_REFUSALS,
        )

    async def plan_seals(self, project_id=None):
        """The project's plan seals; other projects' only as a count (read only)."""
        project = segment(project_id or self.config.project_id)
        return await self._request("GET", f"/projects/{project}/plan-seals")

    async def validate_experiment_plan(self, content):
        """Field errors in a plan or gate document, or its digest (read only; stores nothing)."""
        return await self._request(
            "POST", "/experiment-definitions/validate", body={"content": content}
        )

    async def experiment_schema(self, namespace=None):
        """The experiment JSON Schema and each module's extension schema (read only)."""
        query = "" if namespace is None else "?" + urlencode({"namespace": namespace})
        return await self._request("GET", "/experiment-schema" + query)

    async def split_lock(self, lock_id):
        """One split lock with its leakage audits (read only)."""
        return await self._request("GET", f"/gate-evidence/split-locks/{segment(lock_id)}")

    async def attempt_split_binding(self, attempt_id):
        """The split lock an admitted attempt is bound to (read only)."""
        return await self._request(
            "GET", f"/gate-evidence/experiment-attempts/{segment(attempt_id)}/split-binding"
        )

    async def _pinned_get(self, path, as_of_cursor):
        return await self._request(
            "GET", path + _as_of(as_of_cursor), refusal_codes=CURSOR_REFUSALS
        )

    async def list_attempt_programs(self, as_of_cursor=None):
        return await self._pinned_get("/attempt-programs", as_of_cursor)

    async def attempt_program_status(self, program_id, as_of_cursor=None):
        return await self._pinned_get("/attempt-programs/" + segment(program_id), as_of_cursor)

    async def attempt_budget(self, program_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/" + segment(program_id) + "/budget", as_of_cursor
        )

    async def list_attempts(self, program_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/" + segment(program_id) + "/attempts", as_of_cursor
        )

    async def attempt_status(self, program_id, entry_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/" + segment(program_id) + "/attempts/" + segment(entry_id),
            as_of_cursor,
        )

    async def list_attempt_scores(self, program_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/" + segment(program_id) + "/scores", as_of_cursor
        )

    async def list_attempt_score_computes(self, program_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/" + segment(program_id) + "/score-computes", as_of_cursor
        )

    async def attempt_score_status(self, program_id, score_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/" + segment(program_id) + "/scores/" + segment(score_id),
            as_of_cursor,
        )

    async def list_attempt_enrollment_proposals(self, program_id, status=None, as_of_cursor=None):
        query = {
            name: value
            for name, value in (("status", status), ("as_of_cursor", as_of_cursor))
            if value is not None
        }
        suffix = "?" + urlencode(query) if query else ""
        return await self._request(
            "GET",
            "/attempt-programs/" + segment(program_id) + "/enrollment-proposals" + suffix,
            refusal_codes=CURSOR_REFUSALS,
        )

    async def attempt_enrollment_proposal(self, program_id, proposal_id, as_of_cursor=None):
        return await self._pinned_get(
            "/attempt-programs/"
            + segment(program_id)
            + "/enrollment-proposals/"
            + segment(proposal_id),
            as_of_cursor,
        )

    async def compute_attempt_score(
        self,
        program_id,
        periods,
        evidence_class,
        bps_per_turn,
        role,
        campaign_id,
        n_resamples,
        seed,
        kill_threshold,
        periods_per_year=None,
        evidence_series=None,
        declarations=None,
        label=None,
        series=None,
    ):
        body = _score_body(
            periods,
            evidence_class,
            bps_per_turn,
            role,
            campaign_id,
            n_resamples,
            seed,
            kill_threshold,
            periods_per_year,
            evidence_series=evidence_series,
            declarations=declarations,
            label=label,
            series=series,
        )
        return await self._request(
            "POST",
            "/attempt-programs/" + segment(program_id) + "/scores/compute",
            body=body,
            refusal_codes=SCORE_REFUSALS,
            lost_answer=GATE_COMPUTE_LOST if role == "gate" else None,
        )

    async def propose_attempt_enrollment(self, program_id, experiment_id, reason, idempotency_key):
        body = {"experiment_id": experiment_id}
        if reason is not None:
            body["reason"] = reason
        return await self._request(
            "POST",
            f"/attempt-programs/{segment(program_id)}/enrollment-proposals",
            body=body,
            key=idempotency_key,
            refusal_codes=ENROLLMENT_REFUSALS,
        )

    async def propose_attempt_score(
        self,
        program_id,
        periods,
        evidence_class,
        bps_per_turn,
        role,
        campaign_id,
        n_resamples,
        seed,
        kill_threshold,
        idempotency_key,
        expected_result_digest=None,
        periods_per_year=None,
        evidence_series=None,
        declarations=None,
        label=None,
        series=None,
    ):
        body = _score_body(
            periods,
            evidence_class,
            bps_per_turn,
            role,
            campaign_id,
            n_resamples,
            seed,
            kill_threshold,
            periods_per_year,
            evidence_series=evidence_series,
            declarations=declarations,
            label=label,
            series=series,
        )
        if expected_result_digest is not None:
            body["expected_result_digest"] = expected_result_digest
        return await self._request(
            "POST",
            f"/attempt-programs/{segment(program_id)}/scores",
            body=body,
            key=idempotency_key,
            refusal_codes=SCORE_REFUSALS,
        )

    # -- research data (ADR 0199): reads and proposals only ------------------------

    async def _data_get(self, path, as_of_cursor, query=None, refusal_codes=frozenset()):
        params = {name: value for name, value in (query or {}).items() if value is not None}
        if as_of_cursor is not None:
            params["as_of_cursor"] = as_of_cursor
        suffix = "?" + urlencode(params) if params else ""
        return await self._request(
            "GET", path + suffix, refusal_codes=CURSOR_REFUSALS | refusal_codes
        )

    async def research_get(self, path, as_of_cursor=None, query=None):
        """Public read of a research route (plugin tool sets use this, not ``_data_get``)."""
        return await self._data_get(path, as_of_cursor, query, TRADING_REFUSALS)

    async def research_post(self, path, body, key):
        """Public idempotent write of a research proposal route (``key`` is required)."""
        return await self._request("POST", path, body=body, key=key, refusal_codes=TRADING_REFUSALS)

    # -- the hosted agent's memory, context search and questions to the owner ---------------------
    def _own_project(self, tail):
        return f"/projects/{segment(self.config.project_id)}{tail}"

    async def _project_read(self, tail, query):
        given = {
            name: value if isinstance(value, str) else json.dumps(value)
            for name, value in query.items()
            if value is not None
        }
        return await self._request(
            "GET", self._own_project(tail) + ("?" + urlencode(given) if given else "")
        )

    async def memory_search(self, **filters):
        return await self._project_read("/memory-records", filters)

    async def memory_read(self, memory_id, include_revisions=None):
        query = {"include_revisions": include_revisions}
        return await self._project_read(f"/memory-records/{segment(memory_id)}", query)

    async def memory_write(self, record, idempotency_key):
        return await self._request(
            "POST", self._own_project("/memory-records"), body=record, key=idempotency_key
        )

    async def memory_archive(self, memory_id, expected_revision, idempotency_key):
        return await self._request(
            "POST",
            self._own_project(f"/memory-records/{segment(memory_id)}/archive"),
            body={"expected_revision": expected_revision},
            key=idempotency_key,
        )

    async def context_search(self, **filters):
        return await self._project_read("/context-search", filters)

    async def request_decision(self, question, idempotency_key):
        return await self._request(
            "POST",
            self._own_project("/owner-decision-requests"),
            body=question,
            key=idempotency_key,
        )

    async def data_connectors(self, as_of_cursor=None):
        return await self._data_get("/data/connectors", as_of_cursor)

    async def data_storage(self, as_of_cursor=None):
        return await self._data_get("/data/storage", as_of_cursor)

    async def data_sealed_windows(self, as_of_cursor=None):
        return await self._data_get("/data/sealed-windows", as_of_cursor)

    async def data_requests(self, kind=None, status=None, as_of_cursor=None):
        return await self._data_get(
            "/data/requests", as_of_cursor, {"kind": kind, "status": status}
        )

    async def data_request(self, request_id, as_of_cursor=None):
        return await self._data_get("/data/requests/" + segment(request_id), as_of_cursor)

    async def data_journal(self, connector_id, as_of_cursor=None):
        return await self._data_get(
            "/data/journal/" + segment(connector_id),
            as_of_cursor,
            refusal_codes=CONNECTOR_READ_REFUSALS,
        )

    async def data_verify_log(self, connector_id, as_of_cursor=None):
        return await self._data_get(
            f"/data/logs/{segment(connector_id)}/verify",
            as_of_cursor,
            refusal_codes=CONNECTOR_READ_REFUSALS,
        )

    async def data_cut_export(self, request_id, as_of_cursor=None):
        return await self._data_get(
            f"/data/cuts/{segment(request_id)}/export",
            as_of_cursor,
            refusal_codes=CUT_READ_REFUSALS,
        )

    async def data_cut_availability(self, request_id, as_of_cursor=None):
        return await self._data_get(
            f"/data/cuts/{segment(request_id)}/availability",
            as_of_cursor,
            refusal_codes=CUT_READ_REFUSALS,
        )

    async def data_snapshot_availability(self, snapshot_id, as_of_cursor=None):
        return await self._data_get(
            f"/data/snapshots/{segment(snapshot_id)}/availability", as_of_cursor
        )

    async def data_availability_check(self, spec):
        return await self._request("POST", "/data/availability-check", body={"spec": spec})

    async def data_propose_ingest(
        self, connector_id, request, window_start, window_end, idempotency_key
    ):
        body = {
            "connector_id": connector_id,
            "request": request,
            "window": {"start": window_start, "end": window_end},
        }
        return await self._request(
            "POST", "/data/ingests", body=body, key=idempotency_key, refusal_codes=INGEST_REFUSALS
        )

    async def data_propose_cut(self, body, idempotency_key):
        return await self._request(
            "POST", "/data/cuts", body=body, key=idempotency_key, refusal_codes=CUT_REFUSALS
        )

    async def data_propose_fold_cuts(self, body, idempotency_key):
        return await self._request(
            "POST",
            "/data/fold-cuts",
            body=body,
            key=idempotency_key,
            refusal_codes=FOLD_CUT_REFUSALS,
        )

    async def data_plan_fold_cuts(self, body):
        return await self._request(
            "POST", "/data/fold-cuts/plan", body=body, refusal_codes=FOLD_CUT_REFUSALS
        )

    async def data_fold_cuts(self, plan_digest, as_of_cursor=None):
        return await self._data_get("/data/fold-cuts/" + segment(plan_digest), as_of_cursor)

    async def data_withdraw(self, request_id, expected_request_digest, rationale, idempotency_key):
        body = {"expected_request_digest": expected_request_digest}
        if rationale is not None:
            body["rationale"] = rationale
        return await self._request(
            "POST",
            f"/data/requests/{segment(request_id)}/withdraw",
            body=body,
            key=idempotency_key,
            refusal_codes=DATA_REQUEST_REFUSALS,
        )

    # Licence policies (read and propose; approval is the owner's)
    async def data_licence_policies(self, licence_label=None, as_of_cursor=None):
        return await self._data_get(
            "/data/licence-policies", as_of_cursor, {"licence_label": licence_label}
        )

    async def data_licence_policy(self, policy_id, as_of_cursor=None):
        return await self._data_get("/data/licence-policies/" + segment(policy_id), as_of_cursor)

    async def data_propose_licence_policy(self, policy, idempotency_key):
        return await self._request(
            "POST",
            "/data/licence-policies",
            body=policy,
            key=idempotency_key,
            refusal_codes=LICENCE_PROPOSE_REFUSALS,
        )

    async def data_withdraw_licence_policy(
        self, policy_id, expected_policy_digest, rationale, idempotency_key
    ):
        body = {"expected_policy_digest": expected_policy_digest}
        if rationale is not None:
            body["rationale"] = rationale
        return await self._request(
            "POST",
            f"/data/licence-policies/{segment(policy_id)}/withdraw",
            body=body,
            key=idempotency_key,
            refusal_codes=LICENCE_WITHDRAW_REFUSALS,
        )

    async def data_revoke_licence_policy(
        self, policy_id, expected_policy_digest, rationale, idempotency_key
    ):
        """Owner credential only (the control API refuses any other)."""
        body = {"expected_policy_digest": expected_policy_digest}
        if rationale is not None:
            body["rationale"] = rationale
        return await self._request(
            "POST",
            f"/data/licence-policies/{segment(policy_id)}/revoke",
            body=body,
            key=idempotency_key,
            refusal_codes=LICENCE_REVOKE_REFUSALS,
        )


def _score_body(
    periods,
    evidence_class,
    bps_per_turn,
    role,
    campaign_id,
    n_resamples,
    seed,
    kill_threshold,
    periods_per_year=None,
    *,
    evidence_series=None,
    declarations=None,
    label=None,
    series=None,
):
    """A gate score leaves cost, threshold, evidence class, annualisation and the bootstrap's
    resamples and seed to the locked plan (None is omitted); a diagnostic score names its own.
    ``evidence_series`` (criterion name to per-period values), ``declarations`` (stage
    declaration files), ``label`` and ``series`` (a diagnostic's) are sent only when given."""
    body = {"periods": periods, "role": role}
    optional = {
        "n_resamples": n_resamples,
        "seed": seed,
        "evidence_class": evidence_class,
        "bps_per_turn": bps_per_turn,
        "kill_threshold": kill_threshold,
        "periods_per_year": periods_per_year,
        "campaign_id": campaign_id,
        "evidence_series": evidence_series,
        "declarations": declarations,
        "label": label,
        "series": series,
    }
    body.update({key: value for key, value in optional.items() if value is not None})
    return body


class SubmissionActionClient:
    """Synchronous adapter giving CampaignSubmitAction list_pending/submit over a ControlClient.

    It exposes no approve, create or widen call.
    """

    def __init__(self, client: ControlClient, refused=None):
        """``refused(reason)`` builds the exception for a refusal (SubmitRefused by default)."""
        self._client = client
        self._refused = refused

    def list_pending(self, project_id):
        import asyncio

        return asyncio.run(self._client.list_pending_submissions(project_id, 0, 100))

    def submit(self, approval_id, expected_revision, idempotency_key):
        import asyncio

        refused = self._refused
        if refused is None:
            from tessera_agent.campaign_submit_action import SubmitRefused as refused
        try:
            return asyncio.run(
                self._client.submit_cleared_campaign(
                    approval_id, expected_revision, idempotency_key
                )
            )
        except ControlRefusal as refusal:
            raise refused(refusal.reason) from None
