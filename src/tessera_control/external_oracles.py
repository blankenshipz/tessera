"""Durable requests to, and signed receipts from, evaluators Tessera cannot run.

An agent may draft a request. Only the owner releases it, against the exact digest
shown. Registered oracle keys sign receipts, one item at a time, and corrections
append instead of overwriting. A signature shows who sent a receipt and that it was
not altered; it does not show that the measurement is right.

The request is the durable wait. No campaign or stage waits for an oracle: the
campaign that drafted a request ends, and a later one takes the settlement artifact as
an ordinary input.

Nothing here contacts a laboratory, robot or provider. Requests and receipts are
labelled synthetic unless a caller explicitly says otherwise.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    model_validator,
)

from tessera_control.oracle_calibration import (
    OracleCalibrationError,
    OracleCalibrationRegistry,
)
from tessera_control.oracle_journal import (
    Digest,
    FrozenDict,
    Identifier,
    OracleJournal,
    OracleJournalError,
    Prose,
    UtcTimestamp,
    attach_journal,
    canonical_json,
    format_utc,
    freeze,
    is_finite_number,
    parse_utc,
    resolve_now,
    sha256_digest,
)

__all__ = [
    "CrossScopeReceiptError",
    "ExternalOracleError",
    "ExternalOracleStore",
    "IdempotencyConflictError",
    "InvalidRequestStateError",
    "InvalidSignatureError",
    "OracleActor",
    "OracleBatchSettlement",
    "OracleJournalError",
    "OracleKeyMaterial",
    "OracleReceipt",
    "OracleRequest",
    "OracleRequestState",
    "OracleSettlementArtifact",
    "OracleSignerIdentity",
    "OracleSignerKey",
    "OracleSignerRegistry",
    "OwnerAuthorityRequiredError",
    "PhysicalRequestProposal",
    "ReceiptRefusedError",
    "ReceiptSupersessionError",
    "ReplayAttackError",
    "RequestNotFoundError",
    "SelfGradingForbiddenError",
    "SettledReceipt",
    "SignatureAlgorithmUnavailableError",
    "SignerIdentityError",
    "SignerKeyError",
    "StaleDigestError",
    "canonical_json",
    "generate_key_material",
    "sha256_digest",
    "sign_receipt",
    "verify_receipt_signature",
]

RECEIPT_SCHEMA = "tessera.oracle-receipt.v1"
REQUEST_SCHEMA = "tessera.oracle-request.v1"
PROPOSAL_SCHEMA = "tessera.physical-request-proposal.v1"
SETTLEMENT_SCHEMA = "tessera.oracle-settlement.v1"

SignatureAlgorithm = Literal["ed25519", "hmac-sha256"]
# An agent run can never hold an ``oracle_signer`` principal.
SignerPrincipalKind = Literal["oracle_signer", "agent_run"]


class ExternalOracleError(Exception):
    """An external-oracle command was refused. ``code`` is stable; the text is not."""

    code = "external_oracle_refused"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class OwnerAuthorityRequiredError(ExternalOracleError):
    code = "owner_authority_required"


class RequestNotFoundError(ExternalOracleError):
    """Also raised for another project's request, so IDs cannot be probed."""

    code = "request_not_found"


class InvalidRequestStateError(ExternalOracleError):
    code = "invalid_request_state"


class StaleDigestError(ExternalOracleError):
    code = "item_changed"


class IdempotencyConflictError(ExternalOracleError):
    code = "idempotency_conflict"


class CrossScopeReceiptError(ExternalOracleError):
    code = "cross_scope_receipt"


class SelfGradingForbiddenError(ExternalOracleError):
    code = "self_grading_forbidden"


class SignerIdentityError(ExternalOracleError):
    code = "signer_identity_undeterminable"


class SignerKeyError(ExternalOracleError):
    code = "signer_key_refused"


class InvalidSignatureError(ExternalOracleError):
    code = "invalid_signature"


class SignatureAlgorithmUnavailableError(ExternalOracleError):
    code = "signature_algorithm_unavailable"


class ReplayAttackError(ExternalOracleError):
    code = "receipt_replayed"


class ReceiptSupersessionError(ExternalOracleError):
    code = "receipt_supersession_refused"


class ReceiptRefusedError(ExternalOracleError):
    code = "receipt_refused"


def _unique(values: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(values)) != len(values):
        raise ValueError("Values must be unique.")
    return values


def _id_tuple(name: str, values: Iterable[str]) -> tuple[str, ...]:
    # A string is itself a sequence of strings, so it would silently become characters.
    if isinstance(values, str | bytes | bytearray):
        raise TypeError(f"{name} must be a sequence of IDs, not a single string.")
    return tuple(values)


def _json_object(value: Any) -> Any:
    if value is not None and not isinstance(value, Mapping):
        raise ValueError("Value must be a JSON object.")
    return freeze(value)


def _quantities(value: Any) -> Any:
    if not isinstance(value, Mapping):
        raise ValueError("Quantities must map a unit name to a number.")
    for amount in value.values():
        if not is_finite_number(amount) or amount < 0:
            raise ValueError("Quantities must be finite, non-negative numbers.")
    return value


UniqueIds = Annotated[tuple[Identifier, ...], AfterValidator(_unique)]
JsonObject = Annotated[dict[str, Any], BeforeValidator(_json_object), AfterValidator(FrozenDict)]
MAX_INTEGER = 2**63 - 1
Cents = Annotated[StrictInt, Field(ge=0, le=MAX_INTEGER)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def _fill_digest(self, name: str, expected: str) -> None:
        """Compute a derived digest when absent, and refuse one that does not match."""
        supplied = getattr(self, name)
        if supplied is None:
            object.__setattr__(self, name, expected)
        elif supplied != expected:
            raise ValueError(f"{name} does not match the content.")


@dataclass(frozen=True)
class OracleActor:
    """A caller identity the authentication layer has already established."""

    id: str
    role: Literal["owner", "agent"]


def _require_owner(actor: OracleActor) -> None:
    if actor.role != "owner":
        raise OwnerAuthorityRequiredError("Only the owner may do this.")


# --- Signatures -----------------------------------------------------------------


@dataclass(frozen=True)
class OracleKeyMaterial:
    """New hex key material for tests. For HMAC both halves are the same secret."""

    algorithm: SignatureAlgorithm
    signing_key: str = field(repr=False)
    verification_key: str = field(repr=False)


def _ed25519() -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as error:
        raise SignatureAlgorithmUnavailableError(
            "Ed25519 needs the optional 'cryptography' package."
        ) from error
    return ed25519


def generate_key_material(algorithm: SignatureAlgorithm) -> OracleKeyMaterial:
    """Make keys for tests and synthetic oracles.

    A real oracle generates its own Ed25519 pair and shares only the public key.
    """
    if algorithm == "hmac-sha256":
        secret = secrets.token_hex(32)
        return OracleKeyMaterial(algorithm, secret, secret)
    if algorithm == "ed25519":
        private = _ed25519().Ed25519PrivateKey.generate()
        return OracleKeyMaterial(
            algorithm,
            private.private_bytes_raw().hex(),
            private.public_key().public_bytes_raw().hex(),
        )
    raise SignatureAlgorithmUnavailableError(f"Unsupported signature algorithm {algorithm!r}.")


class OracleSignerKey(_Model):
    """A verification key scoped to one oracle in one project, held by one principal.

    ``verification_key`` is a public key for Ed25519 but a shared secret for HMAC,
    so it is left out of ``repr`` and ``public_view``. A key that is not
    ``synthetic_only`` must use Ed25519 and belong to an ``oracle_signer`` principal.
    """

    key_id: Identifier
    project_id: Identifier
    oracle_id: Identifier
    algorithm: SignatureAlgorithm
    verification_key: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{2}){32,128}$", repr=False)]
    principal_id: Identifier
    principal_kind: SignerPrincipalKind
    run_tree_id: Identifier | None = None
    synthetic_only: bool = True
    revoked_at: UtcTimestamp | None = None
    revocation_reason: Prose | None = None

    @model_validator(mode="after")
    def _consistent(self) -> OracleSignerKey:
        if (self.principal_kind == "agent_run") != (self.run_tree_id is not None):
            raise ValueError("run_tree_id is required for an agent_run key, and only for one.")
        if self.algorithm == "ed25519" and len(self.verification_key) != 64:
            raise ValueError("An Ed25519 public key is exactly 32 bytes.")
        if (self.revoked_at is None) != (self.revocation_reason is None):
            raise ValueError("revoked_at and revocation_reason must be set together.")
        return self

    def in_run_tree(self, tree: frozenset[str]) -> bool:
        return not tree.isdisjoint({self.principal_id, self.run_tree_id})

    def public_view(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"verification_key"})

    def material_fingerprint(self) -> str:
        """Identify the key material itself, whatever its ID, scope or spelling.

        HMAC hashes a key longer than its 64-byte block and zero-pads a shorter one
        (RFC 2104), so differently written secrets can be the same key. Ed25519 keys
        have a fixed length, so the same rule keeps them distinct.
        """
        raw = bytes.fromhex(self.verification_key)
        effective = (hashlib.sha256(raw).digest() if len(raw) > 64 else raw).ljust(64, b"\x00")
        return hashlib.sha256(effective).hexdigest()


def _require_registrable(key: OracleSignerKey) -> None:
    """Refuse a key that could sign non-synthetic receipts without being fit to."""
    if key.synthetic_only:
        return
    if key.algorithm != "ed25519":
        raise SignerKeyError(
            "Only an Ed25519 key can sign non-synthetic receipts.",
            code="signer_key_algorithm_not_allowed",
        )
    if key.principal_kind != "oracle_signer":
        raise SignerKeyError(
            "An agent run's key cannot sign non-synthetic receipts.",
            code="signer_key_principal_not_allowed",
        )


class OracleSignerIdentity(_Model):
    """Who the transport authenticated as sending a receipt, never what it says.

    ``run_tree_ids`` is the lineage of the credential used: every run in the tree that
    minted it, ``()`` when it is known that no run did, and None when that could not be
    determined. ``credential_id`` names the credential and must not be the secret itself.
    """

    principal_id: Identifier
    principal_kind: SignerPrincipalKind
    credential_id: Identifier
    run_tree_ids: UniqueIds | None = None


class OracleSignerRegistry:
    """Durable signer keys. Only a synthetic-only HMAC key puts a secret in the journal.

    Lookups and revocation take the caller's authenticated ``project_id``;
    ``register_key`` takes it from the key. Another project's key is reported as unknown.
    ``journal`` is an ``OracleJournal``, or a path for a JSONL one.
    """

    def __init__(self, journal: str | os.PathLike[str] | OracleJournal) -> None:
        self._keys: dict[str, OracleSignerKey] = {}
        self._key_ids_by_material: dict[str, str] = {}
        self._journal = attach_journal(
            journal, stream="oracle_signers", parse=self._parse, apply=self._apply
        )

    @staticmethod
    def _parse(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        if kind not in ("signer_key_registered", "signer_key_revoked"):
            raise ValueError(f"Unknown signer event {kind}.")
        key = OracleSignerKey.model_validate(payload["key"])
        # Parsing precedes every write, so an unfit key's secret is never stored.
        _require_registrable(key)
        return {**payload, "key": key}

    def _apply(self, kind: str, payload: dict[str, Any]) -> None:
        key = payload["key"]
        self._keys[key.key_id] = key
        self._key_ids_by_material[key.material_fingerprint()] = key.key_id

    def transaction(self) -> AbstractContextManager[None]:
        """Hold the registry steady while another store acts on its answer."""
        return self._journal.transaction()

    def register_key(self, key: OracleSignerKey, *, actor: OracleActor) -> OracleSignerKey:
        """Register once. Repeating it returns the current key and never un-revokes.

        Key material belongs to one key ID for good, so revoking that ID revokes it.
        """
        _require_owner(actor)
        # model_copy skips validation, and an invalid entry would block every reopen.
        key = OracleSignerKey.model_validate(key.model_dump(warnings=False))
        _require_registrable(key)
        if key.revoked_at is not None:
            raise SignerKeyError("Register a key before revoking it.", code="signer_key_revoked")
        if key.algorithm == "ed25519":
            _ed25519()
        with self._journal.transaction():
            known = self._keys.get(key.key_id)
            if known is not None:
                original = known.model_copy(update={"revoked_at": None, "revocation_reason": None})
                if original.model_dump() != key.model_dump():
                    raise SignerKeyError(
                        "This key ID is already registered with different content.",
                        code="signer_key_conflict",
                    )
                return known
            holder = self._key_ids_by_material.get(key.material_fingerprint())
            if holder is not None:
                if self._keys[holder].revoked_at is not None:
                    raise SignerKeyError(
                        "Revoked key material cannot be registered again.",
                        code="signer_key_revoked",
                    )
                raise SignerKeyError(
                    "This key material is already registered under another key ID.",
                    code="signer_key_duplicate",
                )
            self._journal.append("signer_key_registered", {"key": key.model_dump(mode="json")})
            return self._keys[key.key_id]

    def revoke_key(
        self,
        key_id: str,
        *,
        project_id: str,
        reason: str,
        actor: OracleActor,
        now: str | datetime | None = None,
    ) -> OracleSignerKey:
        """Revoke permanently. Receipts already accepted from the key stay recorded."""
        _require_owner(actor)
        with self._journal.transaction():
            key = self.get(key_id, project_id=project_id)
            if key is None:
                raise SignerKeyError("Signer key not found.", code="signer_key_unknown")
            if key.revoked_at is None:
                revoked = OracleSignerKey.model_validate(
                    {
                        **key.model_dump(mode="json"),
                        "revoked_at": format_utc(resolve_now(now)),
                        "revocation_reason": reason,
                    }
                )
                self._journal.append("signer_key_revoked", {"key": revoked.model_dump(mode="json")})
            return self._keys[key_id]

    def get(self, key_id: str, *, project_id: str) -> OracleSignerKey | None:
        with self._journal.transaction():
            key = self._keys.get(key_id)
            return key if key is not None and key.project_id == project_id else None

    def list_keys(self, *, project_id: str, oracle_id: str) -> tuple[OracleSignerKey, ...]:
        with self._journal.transaction():
            return tuple(
                key
                for key in self._keys.values()
                if key.project_id == project_id and key.oracle_id == oracle_id
            )

    def require_active_key(
        self, key_id: str, *, project_id: str, oracle_id: str
    ) -> OracleSignerKey:
        key = self.get(key_id, project_id=project_id)
        if key is None:
            raise SignerKeyError("Signer key not found.", code="signer_key_unknown")
        if key.oracle_id != oracle_id:
            raise CrossScopeReceiptError("The signer key belongs to another oracle.")
        if key.revoked_at is not None:
            raise SignerKeyError("The signer key was revoked.", code="signer_key_revoked")
        return key


# --- Proposal -------------------------------------------------------------------


class PhysicalRequestProposal(_Model):
    """Why a costly physical trial is worth doing, in the proposer's own words.

    ``server_rate_card_cost_cents`` is the exception: the store sets it from the
    server's rate card and refuses a draft in which the proposer supplied it.
    """

    decision_changed_by: Prose
    uncertainty_before: Prose
    expected_after: Prose
    cheaper_alternatives: Annotated[tuple[Prose, ...], Field(min_length=1)]
    max_cost_cents: Cents
    physical_units: Annotated[
        dict[Identifier, int | float],
        BeforeValidator(_quantities),
        Field(min_length=1),
        AfterValidator(FrozenDict),
    ]
    failure_plan: Prose
    hazard_class: Literal["none", "low", "moderate", "high"]
    hazard_screen_required: bool = False
    hazard_screen_digest: Digest | None = None
    server_rate_card_cost_cents: Cents | None = None

    @model_validator(mode="after")
    def _consistent(self) -> PhysicalRequestProposal:
        needs_screen = self.hazard_screen_required or self.hazard_class != "none"
        if needs_screen and self.hazard_screen_digest is None:
            raise ValueError("hazard_screen_digest is required for this request.")
        cost = self.server_rate_card_cost_cents
        if cost is not None and cost > self.max_cost_cents:
            raise ValueError("The server rate-card cost exceeds max_cost_cents.")
        return self

    def proposal_digest(self) -> str:
        return sha256_digest({"schema": PROPOSAL_SCHEMA, **self.model_dump(mode="json")})

    def to_owner_inbox_item(
        self,
        *,
        request_id: str,
        request_digest: str,
        server_facts: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Project one owner decision, keeping server facts apart from agent claims."""
        cost = self.server_rate_card_cost_cents
        return {
            "kind": "physical_oracle_release",
            "request_id": request_id,
            "request_digest": request_digest,
            "server_facts": {
                **(server_facts or {}),
                "proposal_digest": self.proposal_digest(),
                "rate_card_cost_cents": cost,
                "cost_basis": "unavailable" if cost is None else "server_rate_card",
            },
            "agent_justification": self.model_dump(
                mode="json", exclude={"server_rate_card_cost_cents"}
            ),
        }


# --- Request --------------------------------------------------------------------


class OracleRequestState(StrEnum):
    DRAFTED = "drafted"
    AWAITING_OWNER_RELEASE = "awaiting_owner_release"
    RELEASED = "released"
    PARTIALLY_SETTLED = "partially_settled"
    SETTLED = "settled"
    CANCELED = "canceled"
    FAILED = "failed"


_S = OracleRequestState
_TRANSITIONS: dict[OracleRequestState, frozenset[OracleRequestState]] = {
    _S.DRAFTED: frozenset({_S.AWAITING_OWNER_RELEASE, _S.CANCELED}),
    _S.AWAITING_OWNER_RELEASE: frozenset({_S.RELEASED, _S.CANCELED}),
    _S.RELEASED: frozenset({_S.PARTIALLY_SETTLED, _S.SETTLED, _S.CANCELED, _S.FAILED}),
    _S.PARTIALLY_SETTLED: frozenset({_S.SETTLED, _S.CANCELED, _S.FAILED}),
    _S.SETTLED: frozenset(),
    _S.CANCELED: frozenset(),
    _S.FAILED: frozenset(),
}
_EDITABLE = (_S.DRAFTED, _S.AWAITING_OWNER_RELEASE)
_WAITING = (_S.RELEASED, _S.PARTIALLY_SETTLED)
_TERMINAL = (_S.SETTLED, _S.CANCELED, _S.FAILED)
# Lifecycle bookkeeping. Everything else is what the owner approves.
_UNDIGESTED = {
    "state",
    "request_digest",
    "created_at",
    "updated_at",
    "released_at",
    "released_by",
    "closed_reason",
}


class OracleRequest(_Model):
    """One revision of a request. ``request_digest`` binds what the owner approves."""

    request_id: Identifier
    project_id: Identifier
    # Provenance only: where the draft came from. Neither of them waits for the oracle.
    campaign_id: Identifier
    stage_id: Identifier
    oracle_id: Identifier
    oracle_version: Identifier
    # What the oracle is asked to measure. A calibration must cover it.
    quantity: Identifier
    protocol_digest: Digest
    item_ids: Annotated[UniqueIds, Field(min_length=1)]
    # Per-item query points for the calibration domain check, pinned by the digest.
    item_parameters: Annotated[dict[Identifier, JsonObject], AfterValidator(FrozenDict)] = Field(
        default_factory=FrozenDict
    )
    item_set_digest: Digest | None = None
    proposal: PhysicalRequestProposal
    proposer_run_id: Identifier
    proposer_run_tree_ids: UniqueIds = ()
    calibration_id: Identifier | None = None
    settlement_deadline: UtcTimestamp
    state: OracleRequestState = OracleRequestState.DRAFTED
    revision: Annotated[StrictInt, Field(ge=1)] = 1
    request_digest: Digest | None = None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp
    released_at: UtcTimestamp | None = None
    released_by: Identifier | None = None
    closed_reason: Prose | None = None
    synthetic: bool = True

    @model_validator(mode="after")
    def _derive(self) -> OracleRequest:
        if not set(self.item_parameters) <= set(self.item_ids):
            raise ValueError("item_parameters names an item outside the request.")
        # Digest the JSON form, which is what the journal stores and replays.
        items = self.model_dump(mode="json", include={"item_ids", "item_parameters"})
        self._fill_digest("item_set_digest", sha256_digest(items))
        content = self.model_dump(mode="json", exclude=_UNDIGESTED)
        self._fill_digest("request_digest", sha256_digest({"schema": REQUEST_SCHEMA, **content}))
        return self

    @property
    def proposer_tree(self) -> frozenset[str]:
        return frozenset({self.proposer_run_id, *self.proposer_run_tree_ids})

    def past_deadline(self, now: str | datetime | None = None) -> bool:
        """True for an open request at or after its deadline. It triggers nothing."""
        return self.state not in _TERMINAL and resolve_now(now) >= parse_utc(
            self.settlement_deadline
        )


# --- Receipt --------------------------------------------------------------------


class OracleReceipt(_Model):
    """One signed statement about one item. What ran is separate from what was found."""

    receipt_id: Identifier
    request_id: Identifier
    # The released request's digest, so the signature covers what the owner approved.
    request_digest: Digest
    project_id: Identifier
    oracle_id: Identifier
    sequence: Annotated[StrictInt, Field(ge=1, le=MAX_INTEGER)]
    item_id: Identifier
    execution_outcome: Literal[
        "executed_as_protocol", "executed_with_deviation", "not_executed", "aborted_for_safety"
    ]
    scientific_result: JsonObject | None = None
    result_digest: Digest | None = None
    raw_data_digests: tuple[Digest, ...] = ()
    deviations: tuple[Prose, ...] = ()
    custody_chain: tuple[JsonObject | Prose, ...] = ()
    calibration_id: Identifier | None = None
    nonce: Annotated[Identifier, Field(min_length=16)]
    signer_key_id: Identifier
    algorithm: SignatureAlgorithm
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]*$", max_length=128)] = ""
    supersedes_receipt_id: Identifier | None = None
    issued_at: UtcTimestamp
    synthetic: bool = True

    @model_validator(mode="after")
    def _consistent(self) -> OracleReceipt:
        if self.scientific_result is not None:
            result = self.model_dump(mode="json", include={"scientific_result"})
            self._fill_digest("result_digest", sha256_digest(result["scientific_result"]))
        if self.execution_outcome == "not_executed" and self.result_digest is not None:
            raise ValueError("An item that was not executed cannot carry a result.")
        if self.execution_outcome == "executed_with_deviation" and not self.deviations:
            raise ValueError("executed_with_deviation must list its deviations.")
        if self.execution_outcome == "executed_as_protocol" and self.deviations:
            raise ValueError("executed_as_protocol cannot list deviations.")
        if self.supersedes_receipt_id == self.receipt_id:
            raise ValueError("A receipt cannot supersede itself.")
        return self

    def signing_payload(self) -> dict[str, Any]:
        """Every field except the signature, tagged so it cannot pass as another record."""
        return {"schema": RECEIPT_SCHEMA, **self.model_dump(mode="json", exclude={"signature"})}

    def canonical_digest(self) -> str:
        """The digest the oracle signs."""
        return sha256_digest(self.signing_payload())


def sign_receipt(receipt: OracleReceipt, signing_key: str) -> OracleReceipt:
    """Return a signed copy, signing the ASCII hex of ``canonical_digest``."""
    message = receipt.canonical_digest().encode("ascii")
    key = bytes.fromhex(signing_key)
    if receipt.algorithm == "hmac-sha256":
        signature = hmac.new(key, message, hashlib.sha256).hexdigest()
    else:
        signature = _ed25519().Ed25519PrivateKey.from_private_bytes(key).sign(message).hex()
    return receipt.model_copy(update={"signature": signature})


def verify_receipt_signature(receipt: OracleReceipt, key: OracleSignerKey) -> None:
    """Raise unless the registered key signed exactly this receipt.

    The key's algorithm decides how to verify. The receipt's tag only has to agree.
    """
    if receipt.signer_key_id != key.key_id or receipt.algorithm != key.algorithm:
        raise InvalidSignatureError("The receipt does not match its signer key.")
    message = receipt.canonical_digest().encode("ascii")
    material = bytes.fromhex(key.verification_key)
    if key.algorithm == "hmac-sha256":
        expected = hmac.new(material, message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, receipt.signature):
            raise InvalidSignatureError("The receipt signature is not valid.")
        return
    ed25519 = _ed25519()
    from cryptography.exceptions import InvalidSignature

    try:
        public = ed25519.Ed25519PublicKey.from_public_bytes(material)
        public.verify(bytes.fromhex(receipt.signature), message)
    except (InvalidSignature, ValueError) as error:
        raise InvalidSignatureError("The receipt signature is not valid.") from error


# --- Settlement -----------------------------------------------------------------


@dataclass(frozen=True)
class OracleBatchSettlement:
    """A read-only summary. Settled means every item was reported, not that it worked."""

    request_id: str
    state: OracleRequestState
    total_items: int
    settled_items: Mapping[str, OracleReceipt]
    missing_items: tuple[str, ...]
    receipt_history: tuple[OracleReceipt, ...]
    correction_chains: Mapping[str, tuple[str, ...]]
    execution_summary: Mapping[str, int]
    is_complete: bool
    past_deadline: bool
    synthetic: bool

    @classmethod
    def build(
        cls,
        request: OracleRequest,
        receipts: Iterable[OracleReceipt],
        *,
        now: str | datetime | None = None,
    ) -> OracleBatchSettlement:
        """Summarize receipts in recorded order; corrections follow what they supersede."""
        history = tuple(receipts)
        chains: dict[str, list[OracleReceipt]] = {}
        for receipt in history:
            chains.setdefault(receipt.item_id, []).append(receipt)
        active = {item: chains[item][-1] for item in request.item_ids if item in chains}
        missing = tuple(item for item in request.item_ids if item not in chains)
        return cls(
            request_id=request.request_id,
            state=request.state,
            total_items=len(request.item_ids),
            settled_items=FrozenDict(active),
            missing_items=missing,
            receipt_history=history,
            correction_chains=FrozenDict(
                {
                    item: tuple(receipt.receipt_id for receipt in chain)
                    for item, chain in chains.items()
                    if len(chain) > 1
                }
            ),
            execution_summary=FrozenDict(
                Counter(receipt.execution_outcome for receipt in active.values())
            ),
            is_complete=not missing,
            past_deadline=request.past_deadline(now),
            synthetic=request.synthetic,
        )


class SettledReceipt(_Model):
    item_id: Identifier
    receipt_id: Identifier
    # The digest the oracle signed.
    receipt_digest: Digest
    supersedes_receipt_id: Identifier | None = None


class OracleSettlementArtifact(_Model):
    """The final receipt set of one request, for a later campaign to pin as an input.

    ``receipts`` lists every receipt in recorded order, so a correction gives a new
    artifact with a new digest. It never changes one that was already pinned.
    """

    request_id: Identifier
    project_id: Identifier
    request_digest: Digest
    protocol_digest: Digest
    state: Literal["settled", "canceled", "failed"]
    receipts: Annotated[tuple[SettledReceipt, ...], Field(min_length=1)]
    missing_items: UniqueIds
    synthetic: bool

    def artifact_digest(self) -> str:
        """The receipt-set digest: the content address of this artifact."""
        return sha256_digest({"schema": SETTLEMENT_SCHEMA, **self.model_dump(mode="json")})


# --- Store ----------------------------------------------------------------------

_Key = tuple[str, str]
_EVENTS = frozenset(
    {
        "request_drafted",
        "request_revised",
        "request_submitted",
        "request_released",
        "request_canceled",
        "request_failed",
        "receipt_recorded",
    }
)


class ExternalOracleStore:
    """Requests, releases and receipts, rebuilt from one journal on open.

    ``journal`` is an ``OracleJournal``, or a path for a JSONL one.

    Every operation takes the caller's authenticated ``project_id``. Each journal
    entry holds a command's whole effect, so request state, receipt and idempotency
    key are recorded together or not at all.
    """

    def __init__(
        self,
        journal: str | os.PathLike[str] | OracleJournal,
        *,
        signers: OracleSignerRegistry,
        calibrations: OracleCalibrationRegistry | None = None,
    ) -> None:
        self._signers = signers
        self._calibrations = calibrations
        self._requests: dict[_Key, OracleRequest] = {}
        self._draft_digests: dict[_Key, str] = {}
        self._receipts: dict[_Key, list[OracleReceipt]] = {}
        self._receipts_by_id: dict[_Key, OracleReceipt] = {}
        self._nonces: set[tuple[str, str, str]] = set()
        # (project, idempotency key) -> (request ID, released digest, owner)
        self._releases: dict[_Key, tuple[str, str, str]] = {}
        self._journal = attach_journal(
            journal, stream="external_oracles", parse=self._parse, apply=self._apply
        )

    @staticmethod
    def _parse(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        if kind not in _EVENTS:
            raise ValueError(f"Unknown external-oracle event {kind}.")
        parsed = {**payload, "request": OracleRequest.model_validate(payload["request"])}
        if kind == "receipt_recorded":
            parsed["receipt"] = OracleReceipt.model_validate(payload["receipt"])
            if payload["signer"] is not None:
                parsed["signer"] = OracleSignerIdentity.model_validate(payload["signer"])
        if kind == "request_released" and not isinstance(payload["idempotency_key"], str):
            raise ValueError("A release needs a text idempotency key.")
        return parsed

    def _apply(self, kind: str, payload: dict[str, Any]) -> None:
        request = payload["request"]
        scope = (request.project_id, request.request_id)
        if kind == "request_drafted":
            self._draft_digests[scope] = request.request_digest
        elif kind == "request_released":
            self._releases[(request.project_id, payload["idempotency_key"])] = (
                request.request_id,
                request.request_digest,
                request.released_by,
            )
        elif kind == "receipt_recorded":
            receipt = payload["receipt"]
            self._receipts.setdefault(scope, []).append(receipt)
            self._receipts_by_id[(receipt.project_id, receipt.receipt_id)] = receipt
            self._nonces.add((receipt.project_id, receipt.oracle_id, receipt.nonce))
        self._requests[scope] = request

    def _require(self, project_id: str, request_id: str) -> OracleRequest:
        request = self._requests.get((project_id, request_id))
        if request is None:
            raise RequestNotFoundError("Oracle request not found.")
        return request

    @staticmethod
    def _change(request: OracleRequest, **changes: Any) -> OracleRequest:
        target = changes.get("state", request.state)
        if target != request.state and target not in _TRANSITIONS[request.state]:
            raise InvalidRequestStateError(
                f"A {request.state.value} request cannot become {target.value}."
            )
        changes.setdefault("updated_at", format_utc(datetime.now(UTC)))
        return OracleRequest.model_validate({**request.model_dump(mode="json"), **changes})

    def _save(self, kind: str, request: OracleRequest, **extra: Any) -> OracleRequest:
        self._journal.append(kind, {"request": request.model_dump(mode="json"), **extra})
        return self._requests[(request.project_id, request.request_id)]

    @staticmethod
    def _costed(proposal: PhysicalRequestProposal, cost: int | None) -> PhysicalRequestProposal:
        if proposal.server_rate_card_cost_cents is not None:
            raise ExternalOracleError(
                "A proposal cannot supply the server's rate-card cost.",
                code="server_fact_in_proposal",
            )
        return PhysicalRequestProposal.model_validate(
            {**proposal.model_dump(warnings=False), "server_rate_card_cost_cents": cost}
        )

    def draft_request(
        self,
        *,
        project_id: str,
        campaign_id: str,
        stage_id: str,
        oracle_id: str,
        oracle_version: str,
        quantity: str,
        protocol_digest: str,
        item_ids: Sequence[str],
        proposal: PhysicalRequestProposal,
        proposer_run_id: str,
        settlement_deadline: str,
        proposer_run_tree_ids: Sequence[str] = (),
        item_parameters: Mapping[str, Mapping[str, Any]] | None = None,
        calibration_id: str | None = None,
        server_rate_card_cost_cents: int | None = None,
        request_id: str | None = None,
        synthetic: bool = True,
    ) -> OracleRequest:
        """Store a draft. Nothing is sent.

        Pass ``request_id`` to make a retry safe: the same content returns the
        existing request, and different content is refused.
        """
        now = format_utc(datetime.now(UTC))
        request = OracleRequest(
            request_id=f"oreq_{uuid.uuid4().hex}" if request_id is None else request_id,
            project_id=project_id,
            campaign_id=campaign_id,
            stage_id=stage_id,
            oracle_id=oracle_id,
            oracle_version=oracle_version,
            quantity=quantity,
            protocol_digest=protocol_digest,
            item_ids=_id_tuple("item_ids", item_ids),
            item_parameters=item_parameters or {},
            proposal=self._costed(proposal, server_rate_card_cost_cents),
            proposer_run_id=proposer_run_id,
            proposer_run_tree_ids=_id_tuple("proposer_run_tree_ids", proposer_run_tree_ids),
            calibration_id=calibration_id,
            settlement_deadline=settlement_deadline,
            created_at=now,
            updated_at=now,
            synthetic=synthetic,
        )
        with self._journal.transaction():
            scope = (request.project_id, request.request_id)
            known = self._draft_digests.get(scope)
            if known is None:
                return self._save("request_drafted", request)
            if known != request.request_digest:
                raise IdempotencyConflictError("This request ID already has different content.")
            return self._requests[scope]

    def revise_request(
        self,
        request_id: str,
        *,
        project_id: str,
        expected_digest: str,
        reviser_run_ids: Sequence[str],
        proposal: PhysicalRequestProposal | None = None,
        server_rate_card_cost_cents: int | None = None,
        quantity: str | None = None,
        protocol_digest: str | None = None,
        item_ids: Sequence[str] | None = None,
        item_parameters: Mapping[str, Mapping[str, Any]] | None = None,
        calibration_id: str | None = None,
        settlement_deadline: str | None = None,
    ) -> OracleRequest:
        """Replace parts of an unreleased request, giving it a new revision and digest.

        A release holding the old digest is then refused. ``reviser_run_ids`` join the
        proposer tree, so those runs cannot sign the receipts; pass ``()`` only when no
        run took part, such as an owner's own edit. A new proposal needs its own server
        cost; the old one is not carried over.
        """
        revisers = _id_tuple("reviser_run_ids", reviser_run_ids)
        items = None if item_ids is None else _id_tuple("item_ids", item_ids)
        with self._journal.transaction():
            request = self._require(project_id, request_id)
            if request.state not in _EDITABLE:
                raise InvalidRequestStateError("Only an unreleased request can be revised.")
            if request.request_digest != expected_digest:
                raise StaleDigestError("The request changed. Review the current version.")
            changes: dict[str, Any] = {
                name: value
                for name, value in (
                    ("quantity", quantity),
                    ("protocol_digest", protocol_digest),
                    ("item_ids", items),
                    ("item_parameters", item_parameters),
                    ("calibration_id", calibration_id),
                    ("settlement_deadline", settlement_deadline),
                )
                if value is not None
            }
            if proposal is not None:
                changes["proposal"] = self._costed(proposal, server_rate_card_cost_cents)
            elif server_rate_card_cost_cents is not None:
                changes["proposal"] = {
                    **request.proposal.model_dump(mode="json"),
                    "server_rate_card_cost_cents": server_rate_card_cost_cents,
                }
            tree = dict.fromkeys((*request.proposer_run_tree_ids, *revisers))
            return self._save(
                "request_revised",
                self._change(
                    request,
                    **changes,
                    proposer_run_tree_ids=tuple(tree),
                    revision=request.revision + 1,
                    item_set_digest=None,
                    request_digest=None,
                ),
            )

    def submit_for_release(self, request_id: str, *, project_id: str) -> OracleRequest:
        """Ask the owner to decide. Repeating it while the owner decides is harmless."""
        with self._journal.transaction():
            request = self._require(project_id, request_id)
            if request.state is _S.AWAITING_OWNER_RELEASE:
                return request
            return self._save(
                "request_submitted", self._change(request, state=_S.AWAITING_OWNER_RELEASE)
            )

    def release_request(
        self,
        request_id: str,
        *,
        project_id: str,
        actor: OracleActor,
        expected_digest: str,
        idempotency_key: str,
        now: str | datetime | None = None,
    ) -> OracleRequest:
        """Release exactly the content the owner saw, once.

        An exact retry returns the request as it stands now, even if its calibration
        has since lapsed: the release already happened.
        """
        _require_owner(actor)
        if not idempotency_key.strip():
            raise ValueError("A release needs an idempotency key.")
        with self._journal.transaction():
            request = self._require(project_id, request_id)
            earlier = self._releases.get((project_id, idempotency_key))
            if earlier is not None:
                if earlier != (request_id, expected_digest, actor.id):
                    raise IdempotencyConflictError(
                        "This idempotency key was used for a different release."
                    )
                return request
            if request.request_digest != expected_digest:
                raise StaleDigestError("The request changed. Review the current version.")
            if request.state is not _S.AWAITING_OWNER_RELEASE:
                raise InvalidRequestStateError(
                    f"A {request.state.value} request cannot be released."
                )
            current = format_utc(resolve_now(now))
            released = self._change(
                request,
                state=_S.RELEASED,
                released_at=current,
                released_by=actor.id,
                updated_at=current,
            )
            with self._calibrations.transaction() if self._calibrations else nullcontext():
                self._check_calibration(request, now)
                return self._save("request_released", released, idempotency_key=idempotency_key)

    def _check_calibration(self, request: OracleRequest, now: str | datetime | None) -> None:
        """Require a valid calibration for every item. Does nothing without a registry."""
        if self._calibrations is None:
            return
        if request.calibration_id is None:
            raise OracleCalibrationError(
                "calibration_missing", "The request does not name a calibration."
            )
        for item_id in request.item_ids:
            # An item without parameters is checked as an empty point, so a bounded
            # domain refuses it instead of assuming that it is covered.
            record = self._calibrations.require_valid_calibration(
                project_id=request.project_id,
                calibration_id=request.calibration_id,
                oracle_id=request.oracle_id,
                oracle_version=request.oracle_version,
                quantity=request.quantity,
                query_point=request.item_parameters.get(item_id, {}),
                now=now,
            )
            if record.synthetic and not request.synthetic:
                raise OracleCalibrationError(
                    "calibration_synthetic",
                    "A synthetic calibration cannot admit a non-synthetic request.",
                )

    def cancel_request(
        self, request_id: str, *, project_id: str, actor: OracleActor, reason: str
    ) -> OracleRequest:
        """Close the record as canceled. This does not prove that physical work stopped."""
        return self._close("request_canceled", _S.CANCELED, request_id, project_id, actor, reason)

    def fail_request(
        self, request_id: str, *, project_id: str, actor: OracleActor, reason: str
    ) -> OracleRequest:
        """Close a released request that cannot settle. Accepted receipts are kept."""
        return self._close("request_failed", _S.FAILED, request_id, project_id, actor, reason)

    def _close(
        self,
        kind: str,
        state: OracleRequestState,
        request_id: str,
        project_id: str,
        actor: OracleActor,
        reason: str,
    ) -> OracleRequest:
        _require_owner(actor)
        with self._journal.transaction():
            request = self._require(project_id, request_id)
            if request.state is state:
                return request
            closed = self._change(request, state=state, closed_reason=reason)
            return self._save(kind, closed, actor_id=actor.id)

    def record_receipt(
        self,
        receipt: OracleReceipt,
        *,
        project_id: str,
        signer: OracleSignerIdentity | None = None,
    ) -> OracleReceipt:
        """Verify and append one signed receipt, or raise and record nothing.

        ``signer`` is the identity the transport authenticated. Build it from the
        credential, never from the receipt. Only a synthetic request may omit it.
        """
        if signer is not None:
            signer = OracleSignerIdentity.model_validate(signer.model_dump(warnings=False))
        # model_copy skips validation, so re-check whatever the caller built. A JSON dump
        # would rewrite invalid text before it could be refused.
        receipt = OracleReceipt.model_validate(receipt.model_dump(warnings=False))
        if receipt.project_id != project_id:
            raise CrossScopeReceiptError("The receipt belongs to another project.")
        with self._journal.transaction(), self._signers.transaction():
            request = self._require(project_id, receipt.request_id)
            if receipt.oracle_id != request.oracle_id:
                raise CrossScopeReceiptError("The receipt comes from another oracle.")
            self._check_signer_identity(request, signer)
            known = self._receipts_by_id.get((project_id, receipt.receipt_id))
            if known == receipt:
                return known
            if request.state not in (*_WAITING, _S.SETTLED):
                raise InvalidRequestStateError(
                    f"A {request.state.value} request does not accept receipts."
                )
            if not request.synthetic and receipt.algorithm != "ed25519":
                raise ReceiptRefusedError(
                    "A non-synthetic request accepts only Ed25519 receipts.",
                    code="receipt_algorithm_not_allowed",
                )
            key = self._signers.require_active_key(
                receipt.signer_key_id, project_id=project_id, oracle_id=request.oracle_id
            )
            if key.in_run_tree(request.proposer_tree):
                raise SelfGradingForbiddenError("The signer key belongs to the proposer's tree.")
            if key.synthetic_only and not request.synthetic:
                raise SignerKeyError(
                    "This key may sign only synthetic receipts.", code="signer_key_synthetic_only"
                )
            if signer is not None and (signer.principal_id, signer.principal_kind) != (
                key.principal_id,
                key.principal_kind,
            ):
                raise SignerIdentityError(
                    "The authenticated sender does not hold this signer key.",
                    code="signer_identity_mismatch",
                )
            verify_receipt_signature(receipt, key)
            if known is not None:
                raise ReplayAttackError("This receipt ID was already used for other content.")
            if (project_id, receipt.oracle_id, receipt.nonce) in self._nonces:
                raise ReplayAttackError("This nonce was already used by another receipt.")
            history = self._receipts.get((project_id, request.request_id), [])
            self._check_receipt_fits(request, receipt, history)
            settled = {earlier.item_id for earlier in history} | {receipt.item_id}
            complete = settled == set(request.item_ids)
            updated = self._change(request, state=_S.SETTLED if complete else _S.PARTIALLY_SETTLED)
            self._save(
                "receipt_recorded",
                updated,
                receipt=receipt.model_dump(mode="json"),
                signer=None if signer is None else signer.model_dump(mode="json"),
            )
            return self._receipts_by_id[(project_id, receipt.receipt_id)]

    @staticmethod
    def _check_signer_identity(request: OracleRequest, signer: OracleSignerIdentity | None) -> None:
        """Decide from the authenticated identity alone whether it may send receipts."""
        if signer is None:
            if request.synthetic:
                return
            raise SignerIdentityError("A non-synthetic receipt needs an authenticated sender.")
        lineage = signer.run_tree_ids
        if lineage is None or (signer.principal_kind == "agent_run" and not lineage):
            raise SignerIdentityError("The lineage of the sender's credential is not known.")
        if not request.proposer_tree.isdisjoint({signer.principal_id, *lineage}):
            raise SelfGradingForbiddenError("The proposer's run tree cannot send its receipts.")
        if not request.synthetic and (signer.principal_kind != "oracle_signer" or lineage):
            raise SignerIdentityError(
                "A credential held or minted by an agent run cannot send non-synthetic receipts.",
                code="signer_principal_not_allowed",
            )

    @staticmethod
    def _check_receipt_fits(
        request: OracleRequest, receipt: OracleReceipt, history: Sequence[OracleReceipt]
    ) -> None:
        if receipt.request_digest != request.request_digest:
            raise ReceiptRefusedError(
                "The receipt was signed for other content than the owner released.",
                code="receipt_request_mismatch",
            )
        if parse_utc(receipt.issued_at) < parse_utc(request.released_at):
            raise ReceiptRefusedError(
                "The receipt was issued before the request was released.",
                code="receipt_predates_release",
            )
        if receipt.item_id not in request.item_ids:
            raise ReceiptRefusedError("The receipt names an item outside the request.")
        if receipt.synthetic != request.synthetic:
            raise ReceiptRefusedError("The receipt and request disagree on being synthetic.")
        if receipt.calibration_id not in (None, request.calibration_id):
            raise ReceiptRefusedError("The receipt names a calibration the owner did not release.")
        if any(earlier.sequence == receipt.sequence for earlier in history):
            raise ReceiptRefusedError("This receipt sequence number was already used.")
        active = next(
            (earlier for earlier in reversed(history) if earlier.item_id == receipt.item_id), None
        )
        if active is None:
            if receipt.supersedes_receipt_id is not None:
                raise ReceiptSupersessionError("There is no receipt for this item to correct.")
            return
        if receipt.supersedes_receipt_id is None:
            raise ReceiptSupersessionError(
                "This item already has a receipt. A correction must name the one it supersedes."
            )
        if receipt.supersedes_receipt_id != active.receipt_id:
            raise ReceiptSupersessionError(
                "A correction must supersede the item's current receipt."
            )
        if receipt.sequence < active.sequence:
            raise ReceiptRefusedError("A correction needs a later sequence number.")

    def get_request(self, request_id: str, *, project_id: str) -> OracleRequest:
        with self._journal.transaction():
            return self._require(project_id, request_id)

    def list_requests(self, *, project_id: str) -> tuple[OracleRequest, ...]:
        with self._journal.transaction():
            return tuple(
                request for request in self._requests.values() if request.project_id == project_id
            )

    def get_receipt(self, receipt_id: str, *, project_id: str) -> OracleReceipt | None:
        """Return one named receipt, superseded or not, so a score can stay bound to it."""
        with self._journal.transaction():
            return self._receipts_by_id.get((project_id, receipt_id))

    def settlement(
        self, request_id: str, *, project_id: str, now: str | datetime | None = None
    ) -> OracleBatchSettlement:
        with self._journal.transaction():
            request = self._require(project_id, request_id)
            receipts = self._receipts.get((project_id, request_id), ())
            return OracleBatchSettlement.build(request, receipts, now=now)

    def settlement_artifact(self, request_id: str, *, project_id: str) -> OracleSettlementArtifact:
        """Return the content-addressed result of a settled or owner-closed request.

        An open request, or one closed without any receipt, has no artifact.
        """
        with self._journal.transaction():
            summary = self.settlement(request_id, project_id=project_id)
            if summary.state not in _TERMINAL or not summary.receipt_history:
                raise InvalidRequestStateError(
                    "Only a settled request, or one closed with receipts, has an artifact.",
                    code="settlement_not_final",
                )
            request = self._require(project_id, request_id)
            return OracleSettlementArtifact(
                request_id=request.request_id,
                project_id=request.project_id,
                request_digest=request.request_digest,
                protocol_digest=request.protocol_digest,
                state=request.state.value,
                receipts=tuple(
                    SettledReceipt(
                        item_id=receipt.item_id,
                        receipt_id=receipt.receipt_id,
                        receipt_digest=receipt.canonical_digest(),
                        supersedes_receipt_id=receipt.supersedes_receipt_id,
                    )
                    for receipt in summary.receipt_history
                ),
                missing_items=summary.missing_items,
                synthetic=request.synthetic,
            )

    def owner_inbox(
        self, *, project_id: str, now: str | datetime | None = None
    ) -> tuple[dict[str, Any], ...]:
        """Project the owner's open decisions. Reading it never changes a request.

        Requests awaiting release appear as ``physical_oracle_release``. Released
        requests past their deadline appear as ``physical_oracle_deadline``.
        """
        current = resolve_now(now)
        items = []
        with self._journal.transaction():
            for request in self.list_requests(project_id=project_id):
                if request.state is _S.AWAITING_OWNER_RELEASE:
                    items.append(
                        request.proposal.to_owner_inbox_item(
                            request_id=request.request_id,
                            request_digest=request.request_digest,
                            server_facts=self._server_facts(request, current),
                        )
                    )
                elif request.state in _WAITING and request.past_deadline(current):
                    summary = self.settlement(
                        request.request_id, project_id=project_id, now=current
                    )
                    items.append(
                        {
                            "kind": "physical_oracle_deadline",
                            "request_id": request.request_id,
                            "request_digest": request.request_digest,
                            "server_facts": {
                                **self._server_facts(request, current),
                                "settled_item_count": len(summary.settled_items),
                                "missing_items": list(summary.missing_items),
                            },
                        }
                    )
        return tuple(items)

    def _server_facts(self, request: OracleRequest, now: datetime) -> dict[str, Any]:
        calibration = {"status": "not_checked", "reason": "no calibration registry is configured"}
        if self._calibrations is not None:
            calibration = {"status": "valid", "reason": "calibration covers every item"}
            try:
                self._check_calibration(request, now)
            except OracleCalibrationError as error:
                calibration = {
                    "status": error.code.removeprefix("calibration_"),
                    "reason": str(error),
                }
        usable_keys = [
            key
            for key in self._signers.list_keys(
                project_id=request.project_id, oracle_id=request.oracle_id
            )
            if key.revoked_at is None
            and not key.in_run_tree(request.proposer_tree)
            and (request.synthetic or not key.synthetic_only)
        ]
        facts = request.model_dump(
            mode="json",
            include={
                "campaign_id",
                "stage_id",
                "oracle_id",
                "oracle_version",
                "quantity",
                "protocol_digest",
                "item_set_digest",
                "calibration_id",
                "settlement_deadline",
                "state",
                "revision",
                "synthetic",
            },
        )
        return {
            **facts,
            "item_count": len(request.item_ids),
            "past_deadline": request.past_deadline(now),
            "calibration": calibration,
            "usable_signer_key_count": len(usable_keys),
        }
