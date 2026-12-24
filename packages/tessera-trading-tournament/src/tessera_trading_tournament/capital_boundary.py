"""The action boundary: what must hold before a model version may act, on paper.

Paper is the only mode. ``live`` refuses with ``live_mode_not_available``: there is no broker
connection here to enable. An action is allowed only when the kill switch file is absent from a
directory that exists, the amount is within the operator's cap, and core's own records show that
the model version passed its research gates.

The records are read through core's public stores (:class:`CoreRecords`) or any object with the
same three methods. Nothing is taken from the caller but the ids to look up.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import Path, PurePath
from typing import Any, Protocol

from tessera_trading_tournament.paper import execute_plan, read_field
from tessera_trading_tournament.records import (
    TournamentRefused,
    check_digest,
    check_number,
    check_text,
    labelled,
)

# A plan or request that names any of these is trying to set its own limit.
_CAP_WORDS = ("capital_cap", "max_capital", "capital_limit", "cap_override", "operator_cap")
_REQUEST_FIELDS = {"mode", "notional", "model_version"}
# Plain values, which hold no named fields. A datetime is a date, and a bool is an int.
_TEXT = (str, bytes, bytearray, Enum, PurePath)
_NUMBERS = (int, float, complex, Decimal, Fraction)
_LEAVES = (type(None), *_TEXT, *_NUMBERS, date, time, timedelta)


@dataclass(frozen=True)
class OperatorConfig:
    """Limits only the operator sets, read from the operator's own file."""

    capital_cap: float
    kill_switch_file: Path

    def __post_init__(self) -> None:
        cap = check_number(self.capital_cap, "capital_cap", positive=True)
        object.__setattr__(self, "capital_cap", cap)
        path = Path(self.kill_switch_file)
        if not path.is_absolute():
            raise TournamentRefused("operator_config_invalid", "kill_switch_file must be absolute")
        object.__setattr__(self, "kill_switch_file", path)

    @classmethod
    def load(cls, path: str | Path) -> OperatorConfig:
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise TournamentRefused(
                "operator_config_invalid", "the operator config cannot be read"
            ) from None
        if not isinstance(raw, dict) or set(raw) != {"capital_cap", "kill_switch_file"}:
            raise TournamentRefused(
                "operator_config_invalid", "it holds exactly capital_cap and kill_switch_file"
            )
        check_text(raw["kill_switch_file"], "kill_switch_file")
        return cls(**raw)


@dataclass(frozen=True)
class ModelVersion:
    """A model file and the core records said to show that it passed."""

    artifact_sha256: str
    project_id: str
    gate_campaign_id: str
    program_id: str
    score_id: str
    holdout_campaign_id: str
    claim_id: str

    def __post_init__(self) -> None:
        check_digest(self.artifact_sha256, "artifact_sha256")
        for name in list(self.__dataclass_fields__)[1:]:
            check_text(getattr(self, name), name)


class GateRecords(Protocol):
    def receipt(self, campaign_id: str) -> Mapping[str, Any]: ...

    def score(self, program_id: str, score_id: str) -> Mapping[str, Any]: ...

    def claims(self, project_id: str, partition_digest: str) -> list[Mapping[str, Any]]: ...


class CoreRecords:
    """The control plane's records, read with one principal's credential."""

    def __init__(self, state_dir: str | Path, token: str) -> None:
        from tessera_control.agent_campaign_reads import AgentCampaignReads
        from tessera_control.attempt_ledger_commands import AttemptLedgerStore

        self._campaigns = AgentCampaignReads(Path(state_dir))
        self._ledger = AttemptLedgerStore(Path(state_dir))
        self._principal = self._campaigns.authenticate(token)

    def receipt(self, campaign_id: str) -> Mapping[str, Any]:
        return self._campaigns.get_campaign_receipt(self._principal, campaign_id)

    def score(self, program_id: str, score_id: str) -> Mapping[str, Any]:
        return self._ledger.get_score(self._principal, program_id, score_id)

    def claims(self, project_id: str, partition_digest: str) -> list[Mapping[str, Any]]:
        found = self._campaigns.holdout_claims(self._principal, project_id, partition_digest)
        return found["claims"]


def _refuse(code: str, detail: str) -> TournamentRefused:
    return TournamentRefused(code, detail)


def _read(what: str, call: Any, *arguments: str) -> Any:
    """A core read. Whatever core refuses or cannot find is a refusal here."""
    from tessera_control.store import StoreError

    try:
        return call(*arguments)
    except (StoreError, LookupError) as error:
        raise _refuse(f"{what}_unavailable", f"{type(error).__name__}: {error}") from error


class GateVerifier:
    """Checks a model version's research gates against recorded evidence."""

    def __init__(self, records: GateRecords) -> None:
        self._records = records

    def receipt(self, campaign_id: str, project_id: str) -> Any:
        """A succeeded campaign's receipt, its digest recomputed here."""
        from tessera_control.campaign_receipt_reader import ReceiptContractError, load_receipt

        stored = _read("receipt", self._records.receipt, campaign_id)
        try:
            receipt = load_receipt(stored)
        except ReceiptContractError as error:
            raise _refuse("receipt_not_verified", str(error)) from None
        if not receipt.digest_verified:
            raise _refuse("receipt_not_verified", "the receipt's digest cannot be recomputed")
        if receipt.campaign_id != campaign_id or receipt.project_id != project_id:
            raise _refuse("receipt_mismatch", "the receipt is for another campaign or project")
        if not receipt.succeeded:
            raise _refuse("receipt_not_succeeded", f"campaign {campaign_id} is {receipt.status}")
        return receipt

    def verify_score(self, version: ModelVersion) -> dict[str, Any]:
        """The recorded walk-forward gate score passed and is bound to its verified receipt."""
        receipt = self.receipt(version.gate_campaign_id, version.project_id)
        score = _read("score", self._records.score, version.program_id, version.score_id)
        if score.get("role") != "gate":
            raise _refuse("score_not_a_gate", "a diagnostic score opens nothing")
        if (
            score.get("campaign_id") != receipt.campaign_id
            or score.get("receipt_digest") != receipt.receipt_digest
        ):
            raise _refuse("score_receipt_mismatch", "the score is not bound to this receipt")
        plan_digest = (score.get("binding") or {}).get("plan_digest")
        if not isinstance(plan_digest, str):
            raise _refuse("score_unbound", "the score names no locked plan")
        result = score.get("result") or {}
        if (
            (result.get("kill") or {}).get("fired") is not False
            or result.get("killed", False) is not False
            or result.get("detects_edge") is not True
        ):
            raise _refuse("research_gate_not_passed", "the recorded gate score did not pass")
        return {
            "receipt_digest": receipt.receipt_digest,
            "plan_digest": plan_digest,
            "score_id": version.score_id,
            # More than one means earlier gate scores exist under this plan.
            "plan_ordinal": score.get("plan_ordinal"),
        }

    def verify_claim(self, version: ModelVersion) -> dict[str, Any]:
        """The holdout claim closed with a recorded ``pass`` on this exact model file."""
        receipt = self.receipt(version.holdout_campaign_id, version.project_id)
        claims = receipt.raw.get("holdout_claims") or []
        claim = next((c for c in claims if c.get("claim_id") == version.claim_id), None)
        if claim is None:
            raise _refuse("claim_missing", "the verified receipt has no such holdout claim")
        live = _read(
            "claim", self._records.claims, version.project_id, str(claim.get("partition_digest"))
        )
        current = next((c for c in live if c.get("claim_id") == version.claim_id), {})
        if any(current.get(key) != claim.get(key) for key in ("status", "verdict")):
            raise _refuse("claim_mismatch", "the claim differs from the one on the receipt")
        if claim.get("status") != "scored":
            raise _refuse("claim_not_scored", f"the claim is {claim.get('status')}")
        verdict = claim.get("verdict")
        if verdict is None:
            raise _refuse("claim_verdict_missing", "core recorded no verdict on this claim")
        if verdict != "pass":
            raise _refuse("research_gate_not_passed", f"the claim's verdict is {verdict}")
        stage = next((s for s in receipt.stages() if s.stage_key == claim.get("stage_key")), None)
        attempts = () if stage is None else stage.attempts
        scored = next((a for a in attempts if a.attempt == claim.get("scored_attempt")), None)
        inputs = () if scored is None else scored.io or ()
        if not any(
            item.direction == "input" and item.sha256 == version.artifact_sha256 for item in inputs
        ):
            raise _refuse("model_not_scored", "the claim's stage did not read this model file")
        plans = [
            item.get("content_digest")
            for item in receipt.raw.get("experiments") or []
            if item.get("role") == "plan"
        ]
        return {
            "receipt_digest": receipt.receipt_digest,
            "claim_id": version.claim_id,
            "verdict": verdict,
            "plan_digests": plans,
        }

    def verify(self, version: ModelVersion) -> dict[str, Any]:
        """Both records pass and were made under one locked plan."""
        score, claim = self.verify_score(version), self.verify_claim(version)
        if score["plan_digest"] not in claim["plan_digests"]:
            raise _refuse("plan_mismatch", "the score and the claim are under different plans")
        return {"gate_score": score, "holdout_claim": claim}


def _refuse_own_cap(record: Any, where: str) -> None:
    """Refuse a cap named by a mapping key or an attribute anywhere inside a plan or a request.

    Each object is visited once, so shared and circular references end."""
    pending = [record]
    seen: dict[int, Any] = {}  # keeps each object alive, so that no id is used twice
    while pending:
        item = pending.pop()
        if isinstance(item, _LEAVES) or id(item) in seen:
            continue
        seen[id(item)] = item
        if isinstance(item, list | tuple | set | frozenset):
            pending.extend(item)
            continue
        if isinstance(item, Mapping):
            named = list(item.items())
        else:
            slots = getattr(type(item), "__dataclass_fields__", ())
            named = [(name, getattr(item, name, None)) for name in slots]
            named += getattr(item, "__dict__", {}).items()
        for key, value in named:
            name = str(key.value if isinstance(key, Enum) else key)
            if any(word in name.lower() for word in _CAP_WORDS):
                raise _refuse(
                    "capital_cap_not_operator",
                    f"the {where} sets {name}; only the operator sets a cap",
                )
            pending.append(value)


class ActionBoundary:
    def __init__(self, config: OperatorConfig, verifier: GateVerifier) -> None:
        self._config = config
        self._verifier = verifier

    def _check_kill_switch(self) -> None:
        try:
            os.lstat(self._config.kill_switch_file)
        except FileNotFoundError:
            if self._config.kill_switch_file.parent.is_dir():
                return
            # An unmounted or mistyped directory could be hiding a thrown switch.
            raise _refuse("kill_switch_engaged", "its directory does not exist") from None
        except OSError as error:  # an unreadable switch counts as thrown
            raise _refuse("kill_switch_engaged", f"cannot check it: {error.strerror}") from None
        raise _refuse("kill_switch_engaged", "the operator's kill switch file exists")

    def _check_amount(self, amount: float) -> None:
        if amount > self._config.capital_cap:
            raise _refuse("capital_cap_exceeded", f"the cap is {self._config.capital_cap}")

    def authorize(self, request: Mapping[str, Any], plan: Any = None) -> dict[str, Any]:
        """Allow one paper action of ``request["notional"]``, or raise the first refusal."""
        self._check_kill_switch()
        if not isinstance(request, Mapping):
            raise _refuse("request_invalid", "a request is a JSON object")
        mode = request.get("mode")
        if mode == "live":
            raise _refuse("live_mode_not_available", "paper is the only mode")
        if mode != "paper":
            raise _refuse("mode_invalid", "mode must be paper")
        _refuse_own_cap(request, "request")
        if plan is not None:
            _refuse_own_cap(plan, "plan")
        if set(request) != _REQUEST_FIELDS:
            raise _refuse("request_invalid", f"a request has exactly {sorted(_REQUEST_FIELDS)}")
        if not isinstance(request["model_version"], ModelVersion):
            raise _refuse("request_invalid", "model_version must be a ModelVersion")
        notional = check_number(request["notional"], "notional", positive=True)
        self._check_amount(notional)
        evidence = self._verifier.verify(request["model_version"])
        self._check_kill_switch()  # it may have been thrown while the records were read
        return labelled(
            {
                "allowed": True,
                "mode": "paper",
                "notional": notional,
                "capital_cap": self._config.capital_cap,
                "model_artifact_sha256": request["model_version"].artifact_sha256,
                "evidence": evidence,
            }
        )

    def execute_paper(self, request: Mapping[str, Any], plan: Any, **market: Any) -> dict[str, Any]:
        """Authorize, then simulate ``plan`` with :func:`~.paper.execute_plan`.

        The cap applies to what the plan would really hold, not only to the stated amount."""
        authorization = self.authorize(request, plan)
        execution = execute_plan(plan, **market)
        invested = execution["reconciliation"]["nav"] - execution["cash"]
        weights = read_field(plan, "target_weights")
        planned = math.fsum(weights.values()) * execution["nav_before"]
        for amount in (invested, planned):
            self._check_amount(amount)
            if amount > authorization["notional"] * (1 + 1e-9):
                raise _refuse("notional_understated", "the plan holds more than was requested")
        self._check_kill_switch()
        return labelled({"authorization": authorization, "execution": execution})
