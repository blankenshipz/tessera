"""Licensed-input admission for platform storage.

Every ``dated_licensed`` placement (and any placement of ``licensed`` data) passes this hard
gate before a reservation row exists or a byte moves. It checks the request against the one
**owner-approved** policy for its licence label:

* the destination profile's provider and region are allowed, and it is private: never
  shared or public, never a compute provider (Salad). A policy's ``compute_tiers`` does not
  change that: it says where the data may be computed on (``licensed_inputs``), not stored;
* the data class is ``licensed`` and the class is ``dated_licensed``;
* placing it would not exceed the policy's number of cloud copies;
* a bucket lock never outlasts the licence (``max_lock_days``) and is never ``compliance``
  (licensed bytes must stay deletable when the licence ends);
* ``on_cancel`` (keep or delete) is recorded with the policy and binds the platform's
  reconcile job (lane 4 skeleton) when a licence is cancelled.

It fails closed with typed refusal codes (``LICENSED_REFUSAL_CODES``). Agents read and
propose policies (``data:read`` / ``data:propose``); approving, rejecting and superseding are
owner-only, as with ingests and cuts. A policy is never changed in place: a new version is
proposed and its approval supersedes the previous approved version in one transaction.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from . import license_labels
from .approval_trust import decision_class
from .storage_refs import LIVE_REF_STATES
from .store import LOCAL_ORG_ID, Conflict, NotFound, StoreError, utc_now
from .store import canonical_digest as _digest

LICENSED_REFUSAL_CODES: dict[str, str] = {
    "licence_label_missing": "a licensed placement must name its licence label",
    "licence_policy_missing": "no policy has been proposed for the licence label",
    "licence_policy_not_approved": "the licence label has no owner-approved policy",
    "licence_policy_revoked": "the owner revoked the licence label's policy",
    "licence_label_unexpected": "an unlicensed placement must not carry a licence label",
    "data_class_not_allowed": "licensed bytes go only to dated_licensed, as data class licensed",
    "backend_not_allowed": "the destination provider is not in the approved policy",
    "region_not_allowed": "the destination region is not in the approved policy",
    "destination_shared_or_public": "licensed bytes never go to a shared or public target",
    "destination_salad": "licensed bytes never go to a compute provider such as Salad",
    "cloud_copies_exceeded": "the placement would pass the policy's number of cloud copies",
    "lock_outlasts_licence": "the destination's lock would outlast the policy's max_lock_days",
    "compliance_lock_forbidden": "licensed bytes must stay deletable; no compliance lock",
    "destination_unknown": "the destination profile is not configured",
}
POLICY_CONFLICT_CODES: dict[str, str] = {
    "licence_policy_not_pending": "the policy was already decided or withdrawn",
    "licence_policy_digest_stale": "expected_policy_digest does not match",
    "licence_policy_label_reserved": "unlabelled and unknown-lineage cannot carry a policy",
    "licence_policy_not_active": "only an approved policy can be revoked",
}
PROVIDER_LABELS = ("backblaze-b2", "cloudflare-r2", "aws-s3", "wasabi", "s3-other")
_COMPUTE_MARKERS = ("salad",)

# Where licensed data may be computed on. A policy that names no tiers allows the operator's own
# host only; one that does can add rented tiers, each on its own, but never take that one away.
OPERATOR_HOST = "operator_host"
ComputeTier = Literal["operator_host", "operator_dedicated", "third_party_shared"]

Label = Annotated[str, StringConstraints(pattern=license_labels.LABEL_RE.pattern)]
Region = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]


class LicensedAdmissionRefused(Conflict):
    """A typed refusal (``code: text``); the text never carries an endpoint or secret."""

    def __init__(self, code: str, text: str | None = None):
        super().__init__(f"{code}: {text or LICENSED_REFUSAL_CODES[code]}")
        self.code = code


class LicencePolicy(BaseModel):
    """What the owner approves for one licence label."""

    model_config = ConfigDict(extra="forbid", strict=True)

    licence_label: Label
    allowed_providers: Annotated[
        list[Literal["backblaze-b2", "cloudflare-r2", "aws-s3", "wasabi", "s3-other"]],
        Field(min_length=1, max_length=5),
    ]
    allowed_regions: Annotated[list[Region], Field(min_length=1, max_length=16)]
    max_cloud_copies: int = Field(ge=1, le=5)
    on_cancel: Literal["keep", "delete"]
    max_lock_days: int = Field(ge=0, le=3650)
    notes: Annotated[str, StringConstraints(max_length=500)] | None = None
    # Omitted from the stored policy when unset, so existing policy digests stand.
    compute_tiers: Annotated[list[ComputeTier], Field(min_length=1, max_length=3)] | None = None

    @field_validator("compute_tiers")
    @classmethod
    def _keeps_operator_host(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (OPERATOR_HOST not in value or len(set(value)) != len(value)):
            raise ValueError("compute_tiers must be unique and include operator_host")
        return value


def policy_digest(policy: dict[str, Any]) -> str:
    return _digest(policy)


# -- the gate ---------------------------------------------------------------------------------


def approved_policy(
    connection: sqlite3.Connection, label: str, org_id: str = LOCAL_ORG_ID
) -> dict[str, Any]:
    rows = connection.execute(
        "SELECT status, policy_json, policy_digest FROM storage_licence_policies "
        "WHERE org_id=? AND licence_label=? ORDER BY version DESC",
        (org_id, label),
    ).fetchall()
    if not rows:
        raise LicensedAdmissionRefused("licence_policy_missing")
    for status, policy_json, digest in rows:
        if status == "revoked":
            # A revoke is the latest owner decision: nothing older is used again.
            raise LicensedAdmissionRefused("licence_policy_revoked")
        if status == "approved":
            policy = json.loads(policy_json)
            if policy_digest(policy) != digest:  # a tampered row fails closed
                raise LicensedAdmissionRefused("licence_policy_not_approved")
            return {"policy": policy, "digest": digest}
    raise LicensedAdmissionRefused("licence_policy_not_approved")


def policy_allows_tier(connection: sqlite3.Connection, label: str, tier: str, org_id: str) -> bool:
    """Whether the label's owner-approved policy lets ``tier`` compute on its data.

    False without a usable approved policy, and for one whose ``compute_tiers`` is malformed or
    leaves out ``operator_host`` (such a row was never accepted by ``LicencePolicy``)."""
    try:
        policy = approved_policy(connection, label, org_id)["policy"]
    except (LicensedAdmissionRefused, ValueError, TypeError):
        return False
    tiers = policy.get("compute_tiers") if isinstance(policy, dict) else []
    if tiers is None:
        tiers = [OPERATOR_HOST]
    return isinstance(tiers, list) and OPERATOR_HOST in tiers and tier in tiers


def cancelling_policy(
    connection: sqlite3.Connection, label: str, org_id: str = LOCAL_ORG_ID
) -> dict[str, Any]:
    """The policy whose ``on_cancel`` binds a licence's end: the latest approved or revoked
    version (a revoke is how the owner records that the licence ended)."""
    row = connection.execute(
        "SELECT status, policy_json, policy_digest FROM storage_licence_policies "
        "WHERE org_id=? AND licence_label=? AND status IN ('approved', 'revoked') "
        "ORDER BY version DESC LIMIT 1",
        (org_id, label),
    ).fetchone()
    if row is None:
        raise LicensedAdmissionRefused("licence_policy_missing")
    policy = json.loads(row[1])
    if policy_digest(policy) != row[2]:
        raise LicensedAdmissionRefused("licence_policy_not_approved")
    return {"policy": policy, "digest": row[2], "status": row[0]}


def _copies(
    connection: sqlite3.Connection, sha256: str, label: str, org_id: str = LOCAL_ORG_ID
) -> set[str]:
    """Destinations that hold, or may hold, this object under this licence. ``publishing``
    covers uploads in progress, stale ones and unconfirmed aborts (``storage_publish``): a copy
    counts until the backend proves it absent. Read in the publisher's reservation
    transaction, so a concurrent publish cannot slip past."""
    marks = ",".join("?" for _ in LIVE_REF_STATES)
    rows = connection.execute(
        "SELECT DISTINCT backend_kind || '/' || profile_id FROM storage_object_refs "
        f"WHERE org_id=? AND sha256=? AND licence_label=? AND state IN ({marks}, 'publishing')",
        (org_id, sha256, label, *sorted(LIVE_REF_STATES)),
    ).fetchall()
    return {row[0] for row in rows}


def evaluate(
    request: dict[str, Any],
    policy: dict[str, Any],
    profile: Any,
    existing_copies: set[str],
) -> dict[str, Any]:
    """The pure decision: raise ``LicensedAdmissionRefused`` or return the placement terms."""
    if request.get("retention_class") != "dated_licensed" or request.get("data_class") != (
        "licensed"
    ):
        raise LicensedAdmissionRefused("data_class_not_allowed")
    host = f"{profile.endpoint_host} {profile.provider_label} {profile.cloud}".lower()
    if any(marker in host for marker in _COMPUTE_MARKERS):
        raise LicensedAdmissionRefused("destination_salad")
    if profile.audience != "private":
        raise LicensedAdmissionRefused("destination_shared_or_public")
    if profile.provider_label not in policy["allowed_providers"]:
        raise LicensedAdmissionRefused("backend_not_allowed")
    if profile.region not in policy["allowed_regions"]:
        raise LicensedAdmissionRefused("region_not_allowed")
    lock = profile.lock
    if lock.mode == "compliance":
        raise LicensedAdmissionRefused("compliance_lock_forbidden")
    if lock.mode != "none" and (lock.retain_days or 0) > policy["max_lock_days"]:
        raise LicensedAdmissionRefused("lock_outlasts_licence")
    target = f"{profile.backend_kind}/{request['profile_id']}"
    if len(existing_copies | {target}) > policy["max_cloud_copies"]:
        raise LicensedAdmissionRefused("cloud_copies_exceeded")
    return {"lock_mode": lock.mode, "retain_until_cap": None, "on_cancel": policy["on_cancel"]}


def admission_gate(state_dir: Path, config=None):
    """The callable ``StoragePublisher`` runs for **every** placement, inside its reservation
    transaction on the publisher's own connection (``gate(request, connection)``), so the
    policy and copy-count reads and the reservation are one atomic step. It only reads; it
    never writes, opens no connection of its own and never touches the network.

    An unlicensed request (no licence label, not ``licensed``, not ``dated_licensed``) is
    admitted with no policy digest. Anything licensed must pass ``evaluate`` under the one
    owner-approved policy for its label."""
    from .storage_backends import load_backends_config

    state = Path(state_dir)

    def gate(request: dict[str, Any], connection: sqlite3.Connection) -> dict[str, Any]:
        label = request.get("licence_label")
        licensed = (
            request.get("retention_class") == "dated_licensed"
            or request.get("data_class") == "licensed"
        )
        if not licensed:
            if label is not None:
                raise LicensedAdmissionRefused("licence_label_unexpected")
            return {"licence_policy_digest": None}
        if not isinstance(label, str) or not license_labels.LABEL_RE.match(label):
            raise LicensedAdmissionRefused("licence_label_missing")
        backends = config if config is not None else load_backends_config(state)
        profile = None if backends is None else backends.profiles.get(request.get("profile_id"))
        if profile is None:
            raise LicensedAdmissionRefused("destination_unknown")
        org_id = request.get("tenant_id") or LOCAL_ORG_ID
        found = approved_policy(connection, label, org_id)
        copies = _copies(connection, request["sha256"], label, org_id)
        decision = evaluate(request, found["policy"], profile, copies)
        return {**decision, "licence_policy_digest": found["digest"]}

    return gate


# -- read / propose / owner decisions (mixed into ResearchDataStore) ----------------------------


def _policy_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["policy"] = json.loads(out.pop("policy_json"))
    out.pop("org_id", None)
    out.pop("created_credential_id", None)
    return out


class LicencePolicyCommands:
    """Policy endpoints for ``ResearchDataStore``: read (``data:read``), propose and withdraw
    one's own (``data:propose``), approve and reject (owner only)."""

    def list_licence_policies(self, principal, *, licence_label: str | None = None):
        from .research_data_commands import READ_SCOPE

        connection, live = self._read(principal, READ_SCOPE)
        try:
            query = "SELECT * FROM storage_licence_policies WHERE org_id=?"
            params: list[Any] = [live["org_id"]]
            if licence_label is not None:
                query += " AND licence_label=?"
                params.append(licence_label)
            rows = connection.execute(query + " ORDER BY licence_label, version", params)
            return {"policies": [_policy_row(row) for row in rows]}
        finally:
            connection.close()

    def get_licence_policy(self, principal, policy_id: str):
        from .research_data_commands import READ_SCOPE

        connection, live = self._read(principal, READ_SCOPE)
        try:
            return _policy_row(self._policy(connection, policy_id, live["org_id"]))
        finally:
            connection.close()

    @staticmethod
    def _policy(connection, policy_id: str, org_id: str | None = None) -> sqlite3.Row:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM storage_licence_policies WHERE policy_id=?", (policy_id,)
        ).fetchone()
        if row is not None and org_id is not None and row["org_id"] != org_id:
            row = None  # another organization's policy reads as absent
        if row is None:
            raise NotFound("Licence policy not found.")
        return row

    def propose_licence_policy(self, principal, key, payload: dict[str, Any]):
        from .research_data_commands import PROPOSE_SCOPE
        from .research_module_commands import _audit

        body = dict(payload)

        def command(connection, live):
            self._require(connection, live, PROPOSE_SCOPE)
            try:
                policy = LicencePolicy.model_validate(body).model_dump(
                    mode="json", exclude_none=True
                )
            except ValidationError as error:
                first = error.errors()[0]
                where = ".".join(str(part) for part in first.get("loc", ())) or "policy"
                raise StoreError(f"licence policy is invalid at {where}") from None
            label = policy["licence_label"]
            if label in license_labels.RESERVED:
                raise Conflict("licence_policy_label_reserved: choose a real licence label")
            version = (
                1
                + (
                    connection.execute(
                        "SELECT coalesce(max(version), 0) FROM storage_licence_policies "
                        "WHERE org_id=? AND licence_label=?",
                        (live["org_id"], label),
                    ).fetchone()[0]
                )
            )
            policy_id = "lpol_" + uuid.uuid4().hex
            now = utc_now()
            connection.execute(
                """INSERT INTO storage_licence_policies (policy_id, licence_label, version,
                policy_json, policy_digest, status, org_id, created_at, created_by,
                created_credential_id) VALUES (?,?,?,?,?,'proposed',?,?,?,?)""",
                (
                    policy_id,
                    label,
                    version,
                    json.dumps(policy, sort_keys=True, separators=(",", ":")),
                    policy_digest(policy),
                    live["org_id"],
                    now,
                    live["id"],
                    live.get("credential_id"),
                ),
            )
            _audit(
                connection,
                "storage.licence_policy_proposed",
                "allowed",
                live["id"],
                {"policy_id": policy_id, "licence_label": label, "version": version},
                now,
            )
            return 201, _policy_row(self._policy(connection, policy_id))

        return self._mutate(
            principal, key, "POST", "/data/licence-policies", _digest(body), command
        )

    def decide_licence_policy(self, principal, key, policy_id: str, verb: str, payload):
        from .research_data_commands import PROPOSE_SCOPE
        from .research_module_commands import _audit

        if verb not in {"approve", "reject", "withdraw"}:
            raise StoreError("unknown decision")
        body = dict(payload)

        def command(connection, live):
            row = self._policy(connection, policy_id, live["org_id"])
            if verb == "withdraw" and row["created_by"] == live["id"]:
                self._require(connection, live, PROPOSE_SCOPE)
            else:
                self._require_owner(connection, live)  # approve and reject: owner only
            if row["status"] != "proposed":
                raise Conflict("licence_policy_not_pending: the policy was already decided")
            if body.get("expected_policy_digest") != row["policy_digest"]:
                raise Conflict("licence_policy_digest_stale: expected_policy_digest differs")
            now = utc_now()
            status = {"approve": "approved", "reject": "rejected", "withdraw": "withdrawn"}[verb]
            approval = "withdrawn" if verb == "withdraw" else decision_class(live)
            if verb == "approve":
                connection.execute(
                    "UPDATE storage_licence_policies SET status='superseded' "
                    "WHERE org_id=? AND licence_label=? AND status='approved'",
                    (row["org_id"], row["licence_label"]),
                )
            connection.execute(
                """UPDATE storage_licence_policies SET status=?, decided_at=?, decided_by=?,
                approval_class=?, rationale=? WHERE policy_id=?""",
                (status, now, live["id"], approval, body.get("rationale"), policy_id),
            )
            _audit(
                connection,
                f"storage.licence_policy_{status}",
                "allowed" if verb == "approve" else "denied",
                live["id"],
                {"policy_id": policy_id, "licence_label": row["licence_label"]},
                now,
            )
            return 200, _policy_row(self._policy(connection, policy_id))

        return self._mutate(
            principal,
            key,
            "POST",
            f"/data/licence-policies/{policy_id}/{verb}",
            _digest(body),
            command,
        )

    def revoke_licence_policy(self, principal, key, policy_id: str, payload):
        """Owner only: revoke an **approved** policy (the licence ended or was withdrawn).

        From the revoke on, every licensed placement under the label is refused
        (``licence_policy_revoked``) until the owner approves a new version. Existing objects
        are not touched here: the policy's ``on_cancel`` (keep or delete) binds the reconcile
        job, and the response says which applies."""
        from .research_module_commands import _audit

        body = dict(payload)

        def command(connection, live):
            self._require_owner(connection, live)
            row = self._policy(connection, policy_id, live["org_id"])
            if row["status"] != "approved":
                raise Conflict("licence_policy_not_active: only an approved policy is revoked")
            if body.get("expected_policy_digest") != row["policy_digest"]:
                raise Conflict("licence_policy_digest_stale: expected_policy_digest differs")
            now = utc_now()
            connection.execute(
                """UPDATE storage_licence_policies SET status='revoked', revoked_at=?,
                revoked_by=?, rationale=coalesce(?, rationale) WHERE policy_id=?""",
                (now, live["id"], body.get("rationale"), policy_id),
            )
            on_cancel = json.loads(row["policy_json"])["on_cancel"]
            _audit(
                connection,
                "storage.licence_policy_revoked",
                "denied",
                live["id"],
                {
                    "policy_id": policy_id,
                    "licence_label": row["licence_label"],
                    "on_cancel": on_cancel,
                },
                now,
            )
            result = _policy_row(self._policy(connection, policy_id))
            result["on_cancel"] = on_cancel
            return 200, result

        return self._mutate(
            principal,
            key,
            "POST",
            f"/data/licence-policies/{policy_id}/revoke",
            _digest(body),
            command,
        )


__all__ = [
    "LICENSED_REFUSAL_CODES",
    "POLICY_CONFLICT_CODES",
    "PROVIDER_LABELS",
    "LicencePolicy",
    "LicencePolicyCommands",
    "LicensedAdmissionRefused",
    "admission_gate",
    "approved_policy",
    "cancelling_policy",
    "evaluate",
    "policy_allows_tier",
]
