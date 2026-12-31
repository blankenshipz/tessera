"""Stored state behind the fidelity-cascade routes: admission, one submission, one promotion.

``fidelity_cascade`` is a pure library. The rules it leaves to the caller are kept here:

* A cascade is admitted once per campaign, before any attempt of its stages exists. The admitted
  cascade is stored, so no later request can carry a rule, a limit or a nonce of its own.
* The server derives each audit nonce from a private key file and a random admission id, so no
  nonce repeats and none is in the database. Only the commitment is stored and returned; the nonce
  becomes public in the promotion record.
* The first submission under a commitment is stored before the nonce is used. Every other one is
  refused, and so is any promotion after a dispute.
* The sent set must have the digest the server recorded when it built that set, and stage results
  must be outputs that the campaign's own succeeded attempts recorded.
* The first sent set depends only on the cascade and its candidates, so it can be pinned as an input
  before the campaign exists. A later set exists only after a promotion, so its level may run in a
  later campaign of the project, whose stage must pin that set and keep the admitted method. The
  stored submission binds that campaign to the level, and it can serve no other cascade.
* A recomputation may come from another campaign, because a stage that succeeded is not run again.
  Its stage must then have the same pinned method, and it must start after the sample was drawn.

State is a chain of project events, written with the idempotency row in one transaction. Nothing
here starts work, approves spending or moves money.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, TypeVar

from pydantic import ValidationError

from .campaign_models import (
    TERMINAL_CAMPAIGN,
    NormalInput,
    NormalSpec,
    NormalStage,
    normalize,
    parse_spec_json,
    pinned_artifacts,
    stage_on_candidate,
)
from .campaign_store import CampaignStore
from .candidate_sets import (
    CandidateRow,
    CandidateSet,
    CandidateSetVerificationError,
    FidelityMixingError,
    build_candidate_set,
    serialize_candidate_set,
    verify_candidate_identity,
    verify_candidate_set,
)
from .connector_kit import fsync_directory
from .fidelity_cascade import (
    AuditNonceError,
    CandidateSetDisputedError,
    CascadeAdmissionError,
    CascadePromotionError,
    CascadeSpec,
    ExternalProposalError,
    LevelCapExceededError,
    PromotionRecord,
    PromotionRecordVerificationError,
    PromotionResult,
    PromotionRule,
    UnevaluatedFractionExceededError,
    cascade_digest,
    commit_audit_nonce,
    compute_promotion_id,
    execute_promotion,
    recomputation_sample_digest,
    rule_digest,
    select_recomputation_sample,
    validate_cascade_admission,
    verify_promotion_record,
)
from .secret_envelope import read_private_file
from .store import (
    Conflict,
    NotFound,
    _connect,
    _parse_utc,
    _read_snapshot,
    canonical_digest,
)

KEY_FILE = "cascade-audit.key"
ADMITTED = "fidelity_cascade.admitted"
SUBMITTED = "fidelity_cascade.submitted"
DISPUTED = "fidelity_cascade.disputed"
PROMOTED = "fidelity_cascade.promoted"
_EVENTS = (ADMITTED, SUBMITTED, DISPUTED, PROMOTED)

# An agent may not lock a rule that tolerates more unevaluated inputs than the engine's default,
# because rejections could be hidden among them. A person may.
MAX_AGENT_UNEVALUATED_FRACTION: float = PromotionRule.model_fields[
    "max_unevaluated_fraction"
].default

# Where a stage runs, what it may cost and how it is retried. Every other field of a stage defines
# its method, so a field added later is compared until someone lists it here.
_NOT_METHOD = frozenset(
    {
        "provider",
        "runtime",
        "provider_config",  # its method-defining part is compared separately
        "alternates",
        "worker_principal_id",
        "send_classes",
        "placement_tags",
        "max_exposure_cents",
        "grant_ttl_seconds",
        "max_duration_seconds",
        "expected_duration_seconds",
        "memory_bytes",
        "scratch_bytes",
        "gpu_count",
        "retry",
        "on_stage_failure",
        "checkpoint_every_seconds",
        "inputs",  # compared one by one
    }
)
_CONFIG_NOT_METHOD = frozenset(
    {"profile", "alternate_profiles", "worker_principal_id", "grant_ttl_seconds", "program"}
)
_WORKLOAD_NOT_METHOD = frozenset({"custody_host", "workload_seconds", "input"})
_PINNED_INPUTS = frozenset({"snapshot", "artifact", "artifact_folder", "public_artifact"})

_T = TypeVar("_T")


class CascadeRefused(Conflict):
    """A refused cascade command: a stable ``code`` plus the candidates concerned."""

    def __init__(self, code: str, detail: str, **details: Any) -> None:
        super().__init__(detail)
        self.code = code
        self.details = details

    def body(self) -> dict[str, Any]:
        return {"detail": str(self), "code": self.code, **self.details}


def refusal_of(error: Exception) -> CascadeRefused:
    """Give every library refusal one stable code; no library message contains a nonce."""
    details: dict[str, Any] = {}
    if isinstance(error, UnevaluatedFractionExceededError):
        code = error.code
        details["requeued_candidate_ids"] = list(error.requeued_candidate_ids)
    elif isinstance(error, CandidateSetDisputedError):
        code = error.code
        details["disputed_candidate_ids"] = list(error.disputed_candidate_ids)
    elif isinstance(error, CascadeAdmissionError):
        code = "cascade_admission_refused"
    elif isinstance(error, LevelCapExceededError):
        code = "level_cap_exceeded"
    elif isinstance(error, ExternalProposalError):
        code = "external_proposal_refused"
    elif isinstance(error, AuditNonceError):
        code = "audit_nonce_refused"
    elif isinstance(error, PromotionRecordVerificationError):
        code = "promotion_record_invalid"
    elif str(error).startswith("recomputation_required:"):
        code = "recomputation_required"
    elif isinstance(error, CascadePromotionError):
        code = "cascade_promotion_refused"
    else:  # CandidateIdentityError and FidelityMixingError name their own code
        code = getattr(error, "code", "candidate_set_invalid")
    return CascadeRefused(code, str(error), **details)


_LIBRARY_ERRORS = (
    CascadeAdmissionError,
    CascadePromotionError,
    CandidateSetVerificationError,
    FidelityMixingError,
)


def _checked(call: Callable[[], _T]) -> _T:
    try:
        return call()
    except _LIBRARY_ERRORS as error:
        raise refusal_of(error) from error


@dataclass
class _Admission:
    """One admitted cascade and what has happened to each of its rules, by ``to_level``."""

    payload: dict[str, Any]
    cascade: CascadeSpec
    submissions: dict[str, dict[str, Any]] = field(default_factory=dict)
    disputes: dict[str, dict[str, Any]] = field(default_factory=dict)
    promotions: dict[str, dict[str, Any]] = field(default_factory=dict)
    sampled_at: dict[str, str] = field(default_factory=dict)
    promoted_at: dict[str, str] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.payload["admission_id"]

    @property
    def campaign_id(self) -> str:
        return self.payload["campaign_id"]

    def rule(self, to_level: str) -> PromotionRule:
        for rule in self.cascade.rules:
            if rule.to_level == to_level:
                return rule
        raise CascadeRefused("unknown_level", "The admitted cascade has no rule to that level.")

    def commitment(self, to_level: str) -> str:
        return self.payload["audit_nonce_commitments"][to_level]

    def sent_set_digest(self, from_level: str) -> str | None:
        """The digest of the set the server built for a level, once it has built one."""
        if from_level == self.cascade.levels[0].level_id:
            return self.payload["server_sent_set_digest"]
        promotion = self.promotions.get(from_level)
        return None if promotion is None else promotion["record"]["output_set_digest"]

    def require_open(self, to_level: str) -> None:
        if to_level in self.promotions:
            raise CascadeRefused(
                "promotion_already_recorded", "This level pair already has its one promotion."
            )
        if to_level in self.disputes:
            raise CascadeRefused(
                "nonce_commitment_spent",
                "A dispute spent this nonce commitment. A new attempt needs a new campaign and "
                "admission.",
            )

    def require_submission(self, to_level: str, promotion_id: str) -> None:
        stored = self.submissions.get(to_level)
        if stored is not None and stored["promotion_id"] != promotion_id:
            raise CascadeRefused(
                "nonce_commitment_spent",
                "Another submission was already made under this nonce commitment.",
                promotion_id=stored["promotion_id"],
            )


def _budget(cascade: CascadeSpec, campaign: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "campaign_budget_cents": None if campaign is None else campaign["budget_cap_cents"],
        "levels_total_cents": sum(level.max_cents for level in cascade.levels),
        "levels": [
            {
                "level_id": level.level_id,
                "stage_key": level.stage_key,
                "unit_cost_cents": level.unit_cost_cents,
                "max_candidates": level.max_candidates,
                "max_cents": level.max_cents,
            }
            for level in cascade.levels
        ],
    }


def _rules(cascade: CascadeSpec) -> list[dict[str, Any]]:
    return [
        {
            "from_level": rule.from_level,
            "to_level": rule.to_level,
            "rule_digest": rule_digest(rule),
            "max_unevaluated_fraction": rule.max_unevaluated_fraction,
        }
        for rule in cascade.rules
    ]


def _first_sent_set(cascade: CascadeSpec, candidates: list[dict[str, Any]]) -> CandidateSet:
    """The set the server sends to the first level: every candidate, without any result.

    It depends on nothing else. A campaign has to pin these bytes before it is submitted, so
    neither the campaign nor the admission can be part of them."""
    level = cascade.levels[0]
    if len(candidates) > level.max_candidates:
        raise CascadeRefused(
            "level_cap_exceeded",
            f"{len(candidates)} candidates exceed the cap of {level.max_candidates} for level "
            f"{level.level_id!r}.",
        )
    try:
        return build_candidate_set(
            set_id=f"sent-{cascade_digest(cascade)}",
            level_id=level.level_id,
            stage_key=level.stage_key,
            rows=[CandidateRow(**item, outcome="not_evaluated") for item in candidates],
        )
    except ValidationError as error:
        raise CascadeRefused(
            "candidate_set_invalid", str(error.errors(include_url=False)[0]["msg"])
        ) from error


def _artifact(sent: CandidateSet) -> dict[str, Any]:
    """The exact bytes a stage input must hold, as text because they are ASCII."""
    raw = serialize_candidate_set(sent)
    return {
        "text": raw.decode("ascii"),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
    }


def _check_agent_limits(actor: Mapping[str, Any], cascade: CascadeSpec) -> None:
    if actor.get("role") == "human":
        return
    for rule in cascade.rules:
        if rule.max_unevaluated_fraction > MAX_AGENT_UNEVALUATED_FRACTION:
            raise CascadeRefused(
                "unevaluated_fraction_not_allowed",
                f"The rule to {rule.to_level!r} allows more than "
                f"{MAX_AGENT_UNEVALUATED_FRACTION} of its inputs to be unevaluated; only a "
                "person may admit that.",
            )


def _campaign_spec(campaign: Mapping[str, Any]) -> NormalSpec:
    try:
        return normalize(parse_spec_json(campaign["spec_json"]))
    except ValueError as error:
        raise CascadeRefused(
            "campaign_spec_unreadable", "The campaign's stored spec cannot be read."
        ) from error


def _provider_method(config: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a provider config that decides what runs, such as a workload's environment."""
    if config.get("adapted"):
        return {}  # submission checked this workload against the stage's own command and inputs
    method = {key: value for key, value in config.items() if key not in _CONFIG_NOT_METHOD}
    if isinstance(method.get("workload"), Mapping):
        method["workload"] = {
            key: value
            for key, value in method["workload"].items()
            if key not in _WORKLOAD_NOT_METHOD
        }
    return method


def _input_content(item: NormalInput) -> Any:
    """What an input mounts, or None if the spec does not pin it (another stage's output)."""
    if item.kind not in _PINNED_INPUTS:
        return None
    if item.kind == "snapshot":
        return item.kind, item.digest
    if item.kind == "artifact":
        return item.kind, item.output, item.sha256
    return item.kind, item.files, item.public_files


def _method_differences(
    original: tuple[NormalSpec, NormalStage], repeated: tuple[NormalSpec, NormalStage]
) -> tuple[list[str], list[str]]:
    """Compare two stages: the parts of the method that differ, and the one input that may.

    A recomputation evaluates only the sample, so the input with the candidates has to differ. The
    spec does not say which input that is. One may therefore differ, but only when ``code_input``
    names the stage's code, and never the code itself or a public file such as model weights."""
    (first_spec, first), (second_spec, second) = original, repeated
    differing = [
        name
        for name in ("module_id", "module_digest", "config_digest")
        if getattr(first_spec, name) != getattr(second_spec, name)
    ]
    differing += [
        item.name
        for item in fields(NormalStage)
        if item.name not in _NOT_METHOD and getattr(first, item.name) != getattr(second, item.name)
    ]
    if _provider_method(first.provider_config) != _provider_method(second.provider_config):
        differing.append("provider_config")
    ours = {item.name: item for item in first.inputs}
    theirs = {item.name: item for item in second.inputs}
    if set(ours) != set(theirs):
        return [*differing, "inputs"], []
    changed = [
        name
        for name in sorted(ours)
        if _input_content(ours[name]) is None
        or _input_content(ours[name]) != _input_content(theirs[name])
    ]
    fixed = [
        name
        for name in changed
        if name == first.code_input or "public_artifact" in (ours[name].kind, theirs[name].kind)
    ]
    if fixed or len(changed) > 1 or (changed and first.code_input is None):
        differing += [f"inputs.{name}" for name in changed]
    return differing, changed


def _inputs_holding(
    connection: sqlite3.Connection, project_id: str, stage: NormalStage, sent: CandidateSet
) -> list[str]:
    """The stage's pinned inputs that hold the canonical bytes of a sent set, by name."""
    sha256 = hashlib.sha256(serialize_candidate_set(sent)).hexdigest()
    names = []
    for item in stage.inputs:
        held = {pinned.sha256 for pinned in pinned_artifacts(item)}
        held.update(entry[2] for entry in item.public_files)
        if item.kind == "snapshot":
            row = connection.execute(
                "SELECT manifest_json FROM source_snapshots WHERE id=? AND project_id=? "
                "AND digest=?",
                (item.snapshot_id, project_id, item.digest),
            ).fetchone()
            if row is not None:
                held.update(
                    entry["sha256"] for entry in json.loads(row["manifest_json"])["entries"]
                )
        if sha256 in held:
            names.append(item.name)
    return names


def _check_structure(
    cascade: CascadeSpec,
    campaign: Mapping[str, Any] | None,
    nonces: Mapping[str, str],
    commitments: Mapping[str, str],
) -> None:
    """Check the cascade against the stages and budget of the stored campaign spec.

    Before there is a campaign, only the cascade's own structure can be checked."""
    if campaign is None:
        _checked(
            lambda: validate_cascade_admission(
                cascade,
                valid_stage_keys=sorted({level.stage_key for level in cascade.levels}),
                campaign_budget_cents=sum(level.max_cents for level in cascade.levels),
                final_stage_keys=[],
                audit_nonces=nonces,
                audit_nonce_commitments=commitments,
            )
        )
        return
    stages = _campaign_spec(campaign).stages
    _checked(
        lambda: validate_cascade_admission(
            cascade,
            valid_stage_keys=[stage.key for stage in stages],
            campaign_budget_cents=campaign["budget_cap_cents"],
            final_stage_keys=[
                stage.key for stage in stages if stage.evaluation and stage.evaluation.final
            ],
            audit_nonces=nonces,
            audit_nonce_commitments=commitments,
            stage_exposure_caps={stage.key: stage.max_exposure_cents for stage in stages},
        )
    )


def _commitments(cascade: CascadeSpec, nonces: Mapping[str, str]) -> dict[str, str]:
    digest = cascade_digest(cascade)
    return {
        rule.to_level: _checked(
            lambda rule=rule: commit_audit_nonce(
                nonces[rule.to_level],
                cascade_digest=digest,
                from_level=rule.from_level,
                to_level=rule.to_level,
            )
        )
        for rule in cascade.rules
    }


def _check_before_results(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], cascade: CascadeSpec
) -> None:
    """A commitment proves nothing unless it was fixed before the stages could answer."""
    if campaign["status"] in TERMINAL_CAMPAIGN:
        raise CascadeRefused("campaign_finished", "The campaign has already finished.")
    marks = ",".join("?" * len(cascade.levels))
    started = connection.execute(
        f"""SELECT stage_key FROM campaign_stage_attempts WHERE campaign_id=?
        AND stage_key IN ({marks}) ORDER BY stage_key LIMIT 1""",
        (campaign["id"], *(level.stage_key for level in cascade.levels)),
    ).fetchone()
    if started is not None:
        raise CascadeRefused(
            "stage_already_started",
            f"Stage {started['stage_key']!r} already has an attempt, so nothing can be fixed "
            "before its results.",
        )


class FidelityCascadeStore(CampaignStore):
    # -- the audit key --------------------------------------------------------------

    def _key_path(self) -> Path:
        return self.database_path.parent.resolve() / KEY_FILE

    def _create_key(self) -> None:
        """Create the key once. Call it only inside a write transaction, which serializes it."""
        path = self._key_path()
        if os.path.lexists(path):
            return
        temporary = path.with_name(f".{KEY_FILE}.{secrets.token_hex(8)}")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(secrets.token_hex(32).encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            fsync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    def _nonces(self, admission_id: str, cascade: CascadeSpec) -> dict[str, str]:
        try:
            key = bytes(read_private_file(self._key_path(), uids={os.geteuid()}, limit=64))
        except (OSError, ValueError) as error:
            raise CascadeRefused(
                "audit_nonce_unavailable", "The server's audit key cannot be read."
            ) from error
        if len(key) != 64:
            raise CascadeRefused("audit_nonce_unavailable", "The server's audit key is damaged.")
        return {
            rule.to_level: hmac.new(
                key,
                json.dumps(["tessera:cascade-nonce:v1", admission_id, rule.to_level]).encode(),
                hashlib.sha256,
            ).hexdigest()
            for rule in cascade.rules
        }

    def _nonce(self, admission: _Admission, to_level: str) -> str:
        """The nonce behind a stored commitment, or a refusal if the key has changed since."""
        nonces = self._nonces(admission.id, admission.cascade)
        if _commitments(admission.cascade, nonces)[to_level] != admission.commitment(to_level):
            raise CascadeRefused(
                "audit_nonce_unavailable",
                "The server's audit key is not the one this cascade was admitted with.",
            )
        return nonces[to_level]

    # -- reads ----------------------------------------------------------------------

    def _project_campaign(self, connection, actor, project_id: str, campaign_id: str):
        self._project(connection, actor, project_id)
        campaign = self._readable_campaign(connection, actor, campaign_id)
        if campaign["project_id"] != project_id:
            raise NotFound("Campaign was not found.")
        return campaign

    def _admission(self, connection, actor, project_id: str, admission_id: str) -> _Admission:
        self._project(connection, actor, project_id)
        marks = ",".join("?" * len(_EVENTS))
        rows = connection.execute(
            f"""SELECT event_type, created_at, payload_json FROM events
            WHERE org_id=? AND project_id=?
            AND event_type IN ({marks}) AND json_extract(payload_json,'$.admission_id')=?
            ORDER BY cursor""",
            (actor["org_id"], project_id, *_EVENTS, admission_id),
        ).fetchall()
        if not rows or rows[0]["event_type"] != ADMITTED:
            raise NotFound("Fidelity cascade was not found.")
        payload = json.loads(rows[0]["payload_json"])
        admission = _Admission(payload, CascadeSpec.model_validate(payload["cascade"]))
        if cascade_digest(admission.cascade) != payload["cascade_digest"]:
            raise CascadeRefused("cascade_digest_mismatch", "The stored cascade was altered.")
        targets = {
            SUBMITTED: admission.submissions,
            DISPUTED: admission.disputes,
            PROMOTED: admission.promotions,
        }
        for row in rows[1:]:
            item = json.loads(row["payload_json"])
            if row["event_type"] == SUBMITTED:
                admission.sampled_at[item["to_level"]] = row["created_at"]
            elif row["event_type"] == PROMOTED:
                admission.promoted_at[item["to_level"]] = row["created_at"]
            targets[row["event_type"]][item["to_level"]] = item
        # An agent reads only campaigns it submitted, and so only their cascades.
        self._project_campaign(connection, actor, project_id, admission.campaign_id)
        return admission

    def _read(self, principal, project_id: str, read: Callable[[Any, Any], _T]) -> _T:
        with closing(_connect(self.database_path)) as connection, _read_snapshot(connection):
            actor = self._read_actor(connection, principal)
            self._project(connection, actor, project_id)
            return read(connection, actor)

    def _recorded_output(
        self, connection, actor, project_id: str, attempt_id: str, produced: CandidateSet
    ) -> tuple[str, str]:
        """Check that a succeeded attempt recorded this exact set as an output.

        Returns the attempt's campaign and the output's SHA-256, both from stored rows."""
        attempt = connection.execute(
            "SELECT campaign_id, stage_key, status FROM campaign_stage_attempts WHERE id=?",
            (attempt_id,),
        ).fetchone()
        if attempt is None:
            raise NotFound("Stage attempt was not found.")
        self._project_campaign(connection, actor, project_id, attempt["campaign_id"])
        if attempt["stage_key"] != produced.stage_key:
            raise CascadeRefused(
                "stage_attempt_mismatch",
                f"The attempt ran stage {attempt['stage_key']!r}, not {produced.stage_key!r}.",
            )
        if attempt["status"] != "succeeded":
            raise CascadeRefused("stage_attempt_not_succeeded", "The attempt has not succeeded.")
        sha256 = hashlib.sha256(serialize_candidate_set(produced)).hexdigest()
        recorded = connection.execute(
            """SELECT 1 FROM campaign_stage_io WHERE org_id=? AND project_id=? AND campaign_id=?
            AND stage_key=? AND attempt_id=? AND direction='output' AND sha256=?""",
            (
                actor["org_id"],
                project_id,
                attempt["campaign_id"],
                attempt["stage_key"],
                attempt_id,
                sha256,
            ),
        ).fetchone()
        if recorded is None:
            raise CascadeRefused(
                "stage_output_not_recorded",
                "The attempt recorded no output with the canonical bytes of this candidate set.",
            )
        return attempt["campaign_id"], sha256

    def _attempted_stage(
        self, connection, actor, project_id: str, attempt_id: str
    ) -> tuple[NormalSpec, NormalStage]:
        """An attempt's stage as pinned in its campaign, on the provider that ran it."""
        attempt = connection.execute(
            "SELECT campaign_id, stage_key, provider_id FROM campaign_stage_attempts WHERE id=?",
            (attempt_id,),
        ).fetchone()
        spec = _campaign_spec(
            self._project_campaign(connection, actor, project_id, attempt["campaign_id"])
        )
        stage = spec.stage(attempt["stage_key"])
        try:
            return spec, stage_on_candidate(stage, attempt["provider_id"] or stage.provider)
        except KeyError as error:
            raise CascadeRefused(
                "campaign_spec_unreadable", "The attempt ran on a provider its spec does not name."
            ) from error

    def _level_campaign(
        self,
        connection,
        actor,
        project_id: str,
        admission: _Admission,
        rule: PromotionRule,
        sent: CandidateSet,
        attempt_id: str,
        campaign_id: str,
    ) -> list[str]:
        """Check that another campaign ran a later level as admitted; return its changed input."""
        if rule.from_level == admission.cascade.levels[0].level_id:
            raise CascadeRefused(
                "stage_attempt_mismatch",
                "The attempt belongs to another campaign. The first level runs in the campaign "
                "the cascade was admitted for.",
            )
        campaign = self._project_campaign(connection, actor, project_id, campaign_id)
        if _parse_utc(campaign["created_at"]) < _parse_utc(admission.promoted_at[rule.from_level]):
            raise CascadeRefused(
                "level_campaign_before_promotion",
                "The attempt's campaign was submitted before the promotion into its level.",
            )
        self._require_unused_campaign(connection, project_id, admission.id, campaign_id)
        spec, stage = self._attempted_stage(connection, actor, project_id, attempt_id)
        holding = _inputs_holding(connection, project_id, stage, sent)
        if not holding:
            raise CascadeRefused(
                "level_input_not_pinned",
                "No pinned input of the attempt's stage holds the canonical bytes of the promoted "
                "set.",
            )
        admitted = _campaign_spec(
            self._project_campaign(connection, actor, project_id, admission.campaign_id)
        )
        original = admitted.stage(stage.key)
        if stage.provider in original.candidate_ids:
            original = stage_on_candidate(original, stage.provider)
        differing, changed = _method_differences((admitted, original), (spec, stage))
        # Only the input that delivers the promoted set has a reason to differ.
        differing += [
            f"inputs.{name}"
            for name in changed
            if name not in holding and f"inputs.{name}" not in differing
        ]
        if differing:
            raise CascadeRefused(
                "level_method_mismatch",
                "The attempt's stage does not have the method of the same stage in the cascade's "
                f"campaign. Different: {', '.join(differing)}.",
                differing_fields=differing,
            )
        return changed

    @staticmethod
    def _require_unused_campaign(
        connection, project_id: str, admission_id: str, campaign_id: str
    ) -> None:
        """A campaign serves one cascade, so its results cannot be replayed for a second one."""
        if connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND (
            (event_type=? AND json_extract(payload_json,'$.campaign_id')=?)
            OR (event_type=? AND json_extract(payload_json,'$.promoting_campaign_id')=?))
            AND json_extract(payload_json,'$.admission_id')<>?""",
            (project_id, ADMITTED, campaign_id, SUBMITTED, campaign_id, admission_id),
        ).fetchone():
            raise CascadeRefused(
                "level_campaign_already_used", "The campaign already belongs to another cascade."
            )

    def _recomputation(
        self,
        connection,
        actor,
        project_id: str,
        admission: _Admission,
        submission: Mapping[str, Any],
        attempt_id: str,
        recomputed: CandidateSet,
    ) -> dict[str, Any]:
        """Check that an attempt repeated the sampled stage; return what the event records."""
        campaign_id, _ = self._recorded_output(
            connection, actor, project_id, attempt_id, recomputed
        )
        changed: list[str] = []
        if campaign_id != submission["promoting_campaign_id"]:
            differing, changed = _method_differences(
                self._attempted_stage(
                    connection, actor, project_id, submission["promoting_attempt_id"]
                ),
                self._attempted_stage(connection, actor, project_id, attempt_id),
            )
            if differing:
                raise CascadeRefused(
                    "recomputation_method_mismatch",
                    "The recomputation's stage does not have the pinned method of the stage it "
                    f"repeats. Different: {', '.join(differing)}.",
                    differing_fields=differing,
                )
        if attempt_id != submission["promoting_attempt_id"]:  # the library refuses that one
            created = connection.execute(
                "SELECT created_at FROM campaign_stage_attempts WHERE id=?", (attempt_id,)
            ).fetchone()["created_at"]
            # The runner stores whole seconds, so an attempt in the same second is accepted.
            sampled = _parse_utc(admission.sampled_at[submission["to_level"]])
            if _parse_utc(created) < sampled.replace(microsecond=0):
                raise CascadeRefused(
                    "recomputation_before_sample",
                    "The recomputation attempt was created before its sample was drawn.",
                )
        return {"recomputation_campaign_id": campaign_id, "recomputation_changed_inputs": changed}

    # -- commands -------------------------------------------------------------------

    def validate(self, principal, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Dry run of ``admit``: the same checks with throwaway nonces; stores nothing.

        Without a campaign it checks the cascade alone, so that the first sent set can be pinned
        in the campaign that is submitted next."""
        cascade = CascadeSpec.model_validate(body["cascade"])

        def read(connection, actor):
            campaign = None
            if body["campaign_id"] is not None:
                campaign = self._project_campaign(
                    connection, actor, project_id, body["campaign_id"]
                )
            nonces = {rule.to_level: secrets.token_hex(32) for rule in cascade.rules}
            refusals = []
            sent: list[CandidateSet] = []

            def structure() -> None:
                _check_structure(cascade, campaign, nonces, _commitments(cascade, nonces))

            checks: list[Callable[[], Any]] = [
                structure,
                lambda: _check_agent_limits(actor, cascade),
                lambda: sent.append(_first_sent_set(cascade, body["candidates"])),
            ]
            if campaign is not None:
                checks += [
                    lambda: _check_before_results(connection, campaign, cascade),
                    lambda: self._require_first_admission(connection, project_id, campaign["id"]),
                ]
            for check in checks:
                try:
                    check()
                except CascadeRefused as refused:
                    refusals.append(refused.body())
            return {
                "valid": not refusals,
                "refusals": refusals,
                "campaign_id": None if campaign is None else campaign["id"],
                "campaign_checked": campaign is not None,
                "cascade_digest": cascade_digest(cascade),
                "rules": _rules(cascade),
                "budget": _budget(cascade, campaign),
                "server_sent_set": sent[0].model_dump(mode="json") if sent else None,
                "server_sent_set_digest": sent[0].content_digest if sent else None,
                "server_sent_set_artifact": _artifact(sent[0]) if sent else None,
                "server_sent_set_inputs": (
                    self._first_inputs(connection, project_id, campaign, cascade, sent[0])
                    if sent and campaign is not None
                    else None
                ),
            }

        return self._read(principal, project_id, read)

    @staticmethod
    def _first_inputs(connection, project_id, campaign, cascade, sent) -> list[str]:
        """Which pinned inputs of the first level's stage hold the set. None may, legitimately."""
        key = cascade.levels[0].stage_key
        try:
            stages = _campaign_spec(campaign).stages
        except CascadeRefused:  # the structure check reports it
            return []
        stage = next((item for item in stages if item.key == key), None)
        return [] if stage is None else _inputs_holding(connection, project_id, stage, sent)

    @staticmethod
    def _require_first_admission(connection, project_id: str, campaign_id: str) -> None:
        # Several cascades on one campaign would be several nonces to choose between afterwards.
        if connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.campaign_id')=?""",
            (project_id, ADMITTED, campaign_id),
        ).fetchone():
            raise CascadeRefused(
                "cascade_already_admitted", "The campaign already has an admitted cascade."
            )

    def admit(self, principal, project_id: str, key: str, body: dict[str, Any]):
        cascade = CascadeSpec.model_validate(body["cascade"])

        def command(connection, live):
            self._require_action(connection, live, "campaign:submit")
            campaign = self._project_campaign(connection, live, project_id, body["campaign_id"])
            _check_agent_limits(live, cascade)
            self._require_first_admission(connection, project_id, campaign["id"])
            self._require_unused_campaign(connection, project_id, "", campaign["id"])
            _check_before_results(connection, campaign, cascade)
            admission_id = "cascade_" + uuid.uuid4().hex
            sent = _first_sent_set(cascade, body["candidates"])
            self._create_key()
            nonces = self._nonces(admission_id, cascade)
            commitments = _commitments(cascade, nonces)
            _check_structure(cascade, campaign, nonces, commitments)
            payload = {
                "admission_id": admission_id,
                "campaign_id": campaign["id"],
                "campaign_spec_digest": campaign["spec_digest"],
                "cascade": cascade.model_dump(mode="json"),
                "cascade_digest": cascade_digest(cascade),
                "audit_nonce_commitments": commitments,
                "server_sent_set_digest": sent.content_digest,
            }
            self._event(connection, live, project_id, None, ADMITTED, 1, payload)
            return 201, {
                **payload,
                "rules": _rules(cascade),
                "budget": _budget(cascade, campaign),
                "server_sent_set_inputs": self._first_inputs(
                    connection, project_id, campaign, cascade, sent
                ),
            }

        status, response = self._mutate(
            principal,
            key,
            "POST",
            f"/projects/{project_id}/fidelity-cascades",
            canonical_digest(body),
            command,
        )
        # Rebuilt from the request, so the idempotency row does not copy every candidate.
        sent = _first_sent_set(cascade, body["candidates"])
        return status, {
            **response,
            "server_sent_set": sent.model_dump(mode="json"),
            "server_sent_set_artifact": _artifact(sent),
        }

    def status(self, principal, project_id: str, admission_id: str) -> dict[str, Any]:
        admission = self._read(
            principal,
            project_id,
            lambda c, actor: self._admission(c, actor, project_id, admission_id),
        )
        rules = []
        for item in _rules(admission.cascade):
            to_level = item["to_level"]
            submission = admission.submissions.get(to_level)
            promotion = admission.promotions.get(to_level)
            state = "committed"
            if promotion is not None:
                state = "promoted"
            elif to_level in admission.disputes:
                state = "disputed"
            elif submission is not None:
                state = "submitted"
            rules.append(
                {
                    **item,
                    "state": state,
                    "audit_nonce_commitment": admission.commitment(to_level),
                    "server_sent_set_digest": admission.sent_set_digest(item["from_level"]),
                    "promotion_id": None if submission is None else submission["promotion_id"],
                    "promoting_campaign_id": (
                        None if submission is None else submission["promoting_campaign_id"]
                    ),
                    "record": None if promotion is None else promotion["record"],
                }
            )
        return {
            "admission_id": admission.id,
            "campaign_id": admission.campaign_id,
            "cascade_digest": admission.payload["cascade_digest"],
            "cascade": admission.payload["cascade"],
            "rules": rules,
        }

    @staticmethod
    def _check_sets(
        admission: _Admission, rule: PromotionRule, sent: CandidateSet, returned: CandidateSet
    ) -> None:
        """Pin the sent set to the server's own digest, then check what came back against it."""
        expected = admission.sent_set_digest(rule.from_level)
        if expected is None:
            raise CascadeRefused(
                "server_sent_set_unavailable",
                f"No promotion into level {rule.from_level!r} has been recorded, so nothing was "
                "sent to it.",
            )
        if sent.content_digest != expected:
            raise CascadeRefused(
                "server_sent_set_mismatch", "This is not the set the server sent to the stage."
            )
        _checked(lambda: verify_candidate_set(sent, expected_digest=expected))
        _checked(lambda: verify_candidate_set(returned))
        _checked(lambda: verify_candidate_identity(sent, returned))

    def submit(
        self, principal, project_id: str, admission_id: str, key: str, request: Any
    ) -> dict[str, Any]:
        """Store the one submission of a commitment, then draw its recomputation sample.

        The submission stays stored if the engine then refuses it, because it used the nonce."""
        sent, returned = request.server_sent_set, request.input_set
        proposed = request.external_proposed_ids

        def read(connection, actor):
            admission = self._admission(connection, actor, project_id, admission_id)
            rule = admission.rule(request.to_level)
            self._check_sets(admission, rule, sent, returned)
            campaign_id, output = self._recorded_output(
                connection, actor, project_id, request.promoting_attempt_id, returned
            )
            changed: list[str] = []
            if campaign_id != admission.campaign_id:
                changed = self._level_campaign(
                    connection,
                    actor,
                    project_id,
                    admission,
                    rule,
                    sent,
                    request.promoting_attempt_id,
                    campaign_id,
                )
            return admission, rule, output, campaign_id, changed

        admission, rule, output, campaign_id, changed = self._read(principal, project_id, read)
        nonce = self._nonce(admission, rule.to_level)
        commitment = admission.commitment(rule.to_level)
        promotion_id = _checked(
            lambda: compute_promotion_id(
                admission.cascade,
                rule,
                returned,
                server_sent_set=sent,
                expected_audit_nonce_commitment=commitment,
                external_proposed_ids=proposed,
            )
        )
        submission = {
            "admission_id": admission.id,
            "campaign_id": admission.campaign_id,
            "from_level": rule.from_level,
            "to_level": rule.to_level,
            "promotion_id": promotion_id,
            "audit_nonce_commitment": commitment,
            "server_sent_set_digest": sent.content_digest,
            "input_set_digest": returned.content_digest,
            "promoting_campaign_id": campaign_id,
            "promoting_changed_inputs": changed,
            "promoting_attempt_id": request.promoting_attempt_id,
            "promoting_stage_output_digest": output,
        }

        def command(connection, live):
            self._require_action(connection, live, "campaign:submit")
            current = self._admission(connection, live, project_id, admission_id)
            current.require_submission(rule.to_level, promotion_id)
            current.require_open(rule.to_level)
            stored = current.submissions.get(rule.to_level)
            if stored is None:
                self._require_unused_campaign(connection, project_id, admission_id, campaign_id)
                self._event(connection, live, project_id, None, SUBMITTED, 1, submission)
            elif stored != submission:
                raise CascadeRefused(
                    "nonce_commitment_spent", "This submission named another stage attempt."
                )
            return 200, submission

        path = f"/projects/{project_id}/fidelity-cascades/{admission_id}/recomputation-sample"
        digest = canonical_digest(request.model_dump(mode="json"))
        _, stored = self._mutate(principal, key, "POST", path, digest, command)
        # Outside the write lock: ranking a large set can take seconds, and is deterministic.
        sample = _checked(
            lambda: select_recomputation_sample(
                admission.cascade,
                rule,
                returned,
                server_sent_set=sent,
                audit_nonce=nonce,
                expected_audit_nonce_commitment=commitment,
                expected_promotion_id=stored["promotion_id"],
                external_proposed_ids=proposed,
            )
        )
        return {
            **stored,
            "sample": sample.model_dump(mode="json"),
            "recomputation_sample_digest": recomputation_sample_digest(sample),
            "candidate_ids": list(sample.candidate_ids),
            "recomputation_required": bool(sample.candidate_ids),
        }

    def promote(
        self, principal, project_id: str, admission_id: str, key: str, request: Any
    ) -> tuple[int, dict[str, Any]]:
        sent, returned = request.server_sent_set, request.input_set
        recomputed = request.recomputed_set

        def read(connection, actor):
            admission = self._admission(connection, actor, project_id, admission_id)
            rule = admission.rule(request.to_level)
            submission = admission.submissions.get(rule.to_level)
            if submission is None:
                raise CascadeRefused(
                    "submission_required",
                    "Request the recomputation sample first; that fixes the one submission.",
                )
            self._check_sets(admission, rule, sent, returned)
            source: dict[str, Any] = {}
            if recomputed is not None and request.recomputation_attempt_id is not None:
                _checked(lambda: verify_candidate_set(recomputed))
                source = self._recomputation(
                    connection,
                    actor,
                    project_id,
                    admission,
                    submission,
                    request.recomputation_attempt_id,
                    recomputed,
                )
            return admission, rule, submission, source

        admission, rule, submission, source = self._read(principal, project_id, read)
        base = {
            "admission_id": admission.id,
            "campaign_id": admission.campaign_id,
            "from_level": rule.from_level,
            "to_level": rule.to_level,
            "promotion_id": submission["promotion_id"],
        }
        result: PromotionResult | None = None
        try:
            result = execute_promotion(
                admission.cascade,
                rule,
                returned,
                server_sent_set=sent,
                promoting_stage_key=returned.stage_key,
                promoting_attempt_id=submission["promoting_attempt_id"],
                promoting_stage_output_digest=submission["promoting_stage_output_digest"],
                audit_nonce=self._nonce(admission, rule.to_level),
                expected_audit_nonce_commitment=admission.commitment(rule.to_level),
                recomputed_set=recomputed,
                recomputation_attempt_id=request.recomputation_attempt_id,
                expected_input_set_digest=submission["input_set_digest"],
                expected_promotion_id=submission["promotion_id"],
                external_proposed_ids=request.external_proposed_ids,
            )
        except CandidateSetDisputedError as error:
            dispute = refusal_of(error).body()
            event = {
                **base,
                **source,
                "disputed_candidate_ids": dispute["disputed_candidate_ids"],
                "recomputation_attempt_id": request.recomputation_attempt_id,
            }
        except _LIBRARY_ERRORS as error:
            raise refusal_of(error) from error

        def command(connection, live):
            self._require_action(connection, live, "campaign:submit")
            current = self._admission(connection, live, project_id, admission_id)
            current.require_open(rule.to_level)
            if result is None:
                # Committed, not rolled back: the dispute must outlive this request, or another
                # recomputation could be tried until one agreed.
                self._event(connection, live, project_id, None, DISPUTED, 1, event)
                return 409, dispute
            record = result.record.model_dump(mode="json")
            payload = {**base, **source, "record": record}
            self._event(connection, live, project_id, None, PROMOTED, 1, payload)
            return 201, {**base, "record_digest": result.record.record_digest}

        path = f"/projects/{project_id}/fidelity-cascades/{admission_id}/promotions"
        digest = canonical_digest(request.model_dump(mode="json"))
        status, stored = self._mutate(principal, key, "POST", path, digest, command)
        if result is None or status != 201:
            return status, stored
        return status, {
            **stored,
            **result.model_dump(mode="json"),
            "promoted_set_artifact": _artifact(result.promoted_set),
        }

    def verify(self, principal, project_id: str, admission_id: str, request: Any) -> dict[str, Any]:
        """Check a record against the stored commitment and digest, and optionally replay it."""
        record: PromotionRecord = request.record
        admission = self._read(
            principal,
            project_id,
            lambda c, actor: self._admission(c, actor, project_id, admission_id),
        )
        rule = admission.rule(record.to_level)
        commitment = admission.commitment(rule.to_level)
        stored = admission.promotions.get(rule.to_level)
        answer = {
            "admission_id": admission.id,
            "record_digest": record.record_digest,
            "audit_nonce_commitment": commitment,
            "replayed": False,
        }
        try:
            if stored is None:
                raise CascadeRefused(
                    "promotion_not_recorded", "No promotion into this level has been recorded."
                )
            _checked(
                lambda: verify_promotion_record(
                    record,
                    expected_audit_nonce_commitment=commitment,
                    expected_record_digest=stored["record"]["record_digest"],
                )
            )
            if request.replay is not None:
                self._replay(admission, rule, record, commitment, request.replay)
                answer["replayed"] = True
        except CascadeRefused as refused:
            return {**answer, "verified": False, "refusals": [refused.body()]}
        return {**answer, "verified": True, "refusals": []}

    @staticmethod
    def _replay(admission, rule, record: PromotionRecord, commitment: str, evidence: Any) -> None:
        result = _checked(
            lambda: execute_promotion(
                admission.cascade,
                rule,
                evidence.input_set,
                server_sent_set=evidence.server_sent_set,
                promoting_stage_key=record.promoting_stage_key,
                promoting_attempt_id=record.promoting_attempt_id,
                promoting_stage_output_digest=record.promoting_stage_output_digest,
                audit_nonce=record.audit_nonce,
                expected_audit_nonce_commitment=commitment,
                recomputed_set=evidence.recomputed_set,
                recomputation_attempt_id=record.recomputation_attempt_id,
                expected_input_set_digest=record.input_set_digest,
                expected_promotion_id=record.promotion_id,
                external_proposed_ids=evidence.external_proposed_ids,
            )
        )
        if result.record.record_digest != record.record_digest:
            raise CascadeRefused(
                "promotion_replay_mismatch", "Replaying the promotion gave another record."
            )
