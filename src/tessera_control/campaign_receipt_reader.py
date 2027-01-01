"""Typed, read-only access to a campaign receipt: the published receipt contract.

Use this instead of indexing receipt JSON by hand::

    receipt = load_receipt("receipt.json")
    stage = receipt.stage("train")
    stage.final_attempt.exit_code
    stage.metrics["score"]
    stage.outputs["result"].sha256

The module uses the standard library only and imports nothing from Tessera, so the file can be
copied into another repository unchanged. It reads what a receipt records; it never fills in a
missing value, contacts a service or judges a result. The contract is described in
``docs/campaigns.md`` ("Receipt contract and reader").
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The version of this contract (the accessors and their meaning). The receipt's own ``version``
# field is the schema version of the JSON, and is one of SUPPORTED_RECEIPT_VERSIONS.
RECEIPT_CONTRACT_VERSION = "1.0"
SUPPORTED_RECEIPT_VERSIONS = (1, 2)

AGENT_VIEW = "agent_redacted"
# True in a receipt whose holdout claim's private plan was withheld from the reader.
PLAN_WITHHELD = "plan_ref_withheld"
FAILED_STAGE_STATUSES = frozenset({"failed", "refused_budget", "blocked_unknown"})

# Attempt blocks that carry a recorded plain reason, in the order they are consulted.
_REASON_BLOCKS = ("exit_resolved", "not_started", "class_fallback", "infrastructure_retry")


class ReceiptContractError(ValueError):
    """The document is not a receipt this contract describes, or lacks what was asked for."""


# -- field checks ---------------------------------------------------------------------------


def _get(node: Mapping[str, Any], key: str, kind: type, where: str, *, null: bool = False) -> Any:
    """A required field of the given type; ``null`` also allows a recorded null."""
    if key not in node:
        raise ReceiptContractError(f"{where}: required field {key!r} is missing")
    return _typed(node[key], kind, f"{where}.{key}", null=null)


def _opt(node: Mapping[str, Any], key: str, kind: type, where: str) -> Any:
    """An optional field: None when absent or null, refused when it has another type."""
    return _typed(node.get(key), kind, f"{where}.{key}", null=True)


def _typed(value: Any, kind: type, where: str, *, null: bool = False) -> Any:
    if value is None and null:
        return None
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ReceiptContractError(
            f"{where}: expected {kind.__name__}, found {type(value).__name__}"
        )
    return value


def _objects(node: Mapping[str, Any], key: str, where: str) -> list[tuple[dict[str, Any], str]]:
    """Each object of an optional list field, with its path for error messages."""
    items = _opt(node, key, list, where) or []
    return [
        (_typed(item, dict, f"{where}.{key}[{index}]"), f"{where}.{key}[{index}]")
        for index, item in enumerate(items)
    ]


# -- typed views ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Budget:
    """The campaign's ledger, in cents of ``currency``."""

    cap_cents: int
    held_cents: int
    settled_cents: int
    currency: str


@dataclass(frozen=True)
class IoItem:
    """One recorded input or output of an attempt (``stages[].attempts[].io[]``)."""

    direction: str
    name: str
    kind: str | None
    media_type: str | None
    sha256: str | None
    size_bytes: int | None
    data_class: str | None
    path: str | None
    snapshot_id: str | None
    manifest_id: str | None
    lineage_node_id: str | None


@dataclass(frozen=True)
class Measurement:
    """One recorded measurement. ``value`` is None when the metric was not recorded."""

    name: str
    value: Any
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class StopResult:
    """One evaluated stop rule. ``result`` is True, False or ``"not_recorded"``."""

    metric: str
    op: str | None
    value: Any
    observed: Any
    result: Any

    @property
    def fired(self) -> bool:
        return self.result is True


@dataclass(frozen=True)
class AttemptView:
    """One attempt of a stage. ``raw`` is the attempt object for fields not modelled here."""

    stage_key: str
    attempt: int
    status: str
    failure_class: str | None
    exit_code: int | None
    provider_id: str | None
    hold_cents: int | None
    settled_cents: int | None
    evidence_kind: str | None
    evidence_digest: str | None
    run_receipt_digest: str | None
    manifest_id: str | None
    measurements: tuple[Measurement, ...]
    io: tuple[IoItem, ...] | None
    raw: dict[str, Any] = field(repr=False)

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    @property
    def metrics(self) -> dict[str, int | float]:
        """Metric name to value for every finite number this attempt recorded.

        A metric that was declared but not recorded is left out here; it is in
        ``measurements`` with a None value."""
        return {
            m.name: m.value
            for m in self.measurements
            if isinstance(m.value, int | float)
            and not isinstance(m.value, bool)
            and math.isfinite(m.value)
        }

    @property
    def inputs(self) -> dict[str, IoItem]:
        return self._by_name("input")

    @property
    def outputs(self) -> dict[str, IoItem]:
        """Output name to its recorded entry, as this attempt recorded it."""
        return self._by_name("output")

    @property
    def failure_reason(self) -> str | None:
        """The recorded reason text or code, when the receipt carries one for this attempt."""
        blocks = [self.raw.get(name) for name in _REASON_BLOCKS]
        public_fetch = self.raw.get("public_fetch")
        if isinstance(public_fetch, dict):
            blocks.append(public_fetch.get("refused"))
        for block in blocks:
            if isinstance(block, dict) and isinstance(block.get("reason"), str):
                return block["reason"]
        return None

    @property
    def resumed_from_attempt(self) -> int | None:
        """The earlier attempt whose checkpoint this one resumed from, if any."""
        block = self.raw.get("resumed_from_checkpoint")
        return block.get("from_attempt") if isinstance(block, dict) else None

    def _by_name(self, direction: str) -> dict[str, IoItem]:
        if self.io is None:
            raise ReceiptContractError(
                f"stage {self.stage_key!r} attempt {self.attempt}: a version 1 receipt does not "
                "record inputs and outputs per attempt"
            )
        return {item.name: item for item in self.io if item.direction == direction}


@dataclass(frozen=True)
class StageView:
    """One stage. ``raw`` is the stage object for fields not modelled here."""

    campaign_id: str
    stage_key: str
    status: str
    provider_id: str | None
    output_data_class: str | None
    attempts: tuple[AttemptView, ...]
    stop_results: tuple[StopResult, ...]
    raw: dict[str, Any] = field(repr=False)

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    @property
    def latest_attempt(self) -> AttemptView | None:
        """The highest-numbered attempt, or None for a stage that never had one."""
        return self.attempts[-1] if self.attempts else None

    @property
    def final_attempt(self) -> AttemptView | None:
        """The attempt that stands for the stage: the last succeeded one, else the latest.

        None for a stage that never had an attempt (skipped, or refused before placement)."""
        return next((a for a in reversed(self.attempts) if a.succeeded), self.latest_attempt)

    @property
    def metrics(self) -> dict[str, int | float]:
        """The final attempt's metrics; empty unless that attempt succeeded.

        A failed attempt is never a result. What it recorded is on the attempt itself."""
        final = self.final_attempt
        return final.metrics if final is not None and final.succeeded else {}

    @property
    def outputs(self) -> dict[str, IoItem]:
        """The final attempt's outputs by name; empty unless that attempt succeeded."""
        final = self.final_attempt
        return final.outputs if final is not None and final.succeeded else {}

    @property
    def late_bound_inputs(self) -> tuple[dict[str, Any], ...]:
        """Inputs bound when the stage started, refused bindings and salvaged checkpoints.

        A refused binding has ``status: "input_not_pinned"`` and a ``code``."""
        source = self.raw["input"]
        where = f"stage {self.stage_key!r}.input"
        return tuple(item for item, _ in _objects(source, "late_bound_inputs", where))

    @property
    def placement_refused(self) -> dict[str, Any] | None:
        """Why no provider could serve the stage, when it failed before any attempt."""
        return self.raw.get("placement_refused")


@dataclass(frozen=True)
class StageFailure:
    """A stage that ended in a failed status, with what its final attempt recorded."""

    stage_key: str
    status: str
    attempt: int | None
    failure_class: str | None
    exit_code: int | None
    reason: str | None


@dataclass(frozen=True)
class ChainedInput:
    """An input resolved from an earlier campaign's receipt (``chained_inputs[]``).

    ``campaign_id``, ``source_stage`` and ``output`` name the producer; ``stage_key`` and
    ``input`` name the consumer in this receipt."""

    stage_key: str
    input: str
    campaign_id: str
    source_stage: str
    output: str
    sha256: str
    predecessor: str | None
    source_receipt_sha256: str


@dataclass(frozen=True)
class ReusedOutput:
    """An output a re-run took from the campaign it re-runs (``rerun.reused_outputs[]``).

    ``input`` and ``path`` are set only when one input pins several outputs as a folder."""

    campaign_id: str
    source_stage: str
    output: str
    sha256: str
    input: str | None
    path: str | None


@dataclass(frozen=True)
class RerunInfo:
    """The campaign this one re-runs (``rerun``)."""

    rerun_of: str
    mode: str
    source_spec_digest: str | None
    retried_stages: tuple[str, ...]
    reused_outputs: tuple[ReusedOutput, ...]
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class CampaignReceipt:
    """One campaign's terminal receipt. ``raw`` is the whole receipt object."""

    version: int
    campaign_id: str
    project_id: str
    spec_digest: str
    status: str
    stop_reason: str | None
    budget: Budget
    operational_verdict: str | None
    scientific_verdict: str | None
    chained_inputs: tuple[ChainedInput, ...]
    rerun: RerunInfo | None
    receipt_digest: str | None
    digest_verified: bool
    raw: dict[str, Any] = field(repr=False)
    _stages: tuple[StageView, ...] = field(repr=False)

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    @property
    def is_chained(self) -> bool:
        return bool(self.chained_inputs)

    @property
    def is_rerun(self) -> bool:
        return self.rerun is not None

    @property
    def is_redacted(self) -> bool:
        """True for the agent view, whose approver identifiers were removed, and for a receipt
        whose private plan reference was withheld."""
        return _is_redacted(self.raw)

    @property
    def predecessor_ids(self) -> tuple[str, ...]:
        """Campaigns this receipt links to (re-run source, then chained inputs), once each."""
        found = [] if self.rerun is None else [self.rerun.rerun_of]
        found += [item.campaign_id for item in self.chained_inputs]
        return tuple(dict.fromkeys(found))

    @property
    def failures(self) -> tuple[StageFailure, ...]:
        """Stages that ended failed, refused on budget or blocked. Cancelled and skipped
        stages are not failures; ``stop_reason`` says why a campaign ended early."""
        found = []
        for stage in self._stages:
            if stage.status not in FAILED_STAGE_STATUSES:
                continue
            final = stage.final_attempt
            found.append(
                StageFailure(
                    stage_key=stage.stage_key,
                    status=stage.status,
                    attempt=None if final is None else final.attempt,
                    failure_class=None if final is None else final.failure_class,
                    exit_code=None if final is None else final.exit_code,
                    reason=None if final is None else final.failure_reason,
                )
            )
        return tuple(found)

    def stages(self) -> tuple[StageView, ...]:
        """Every stage, in the campaign's topological order."""
        return self._stages

    def stage_keys(self) -> tuple[str, ...]:
        return tuple(stage.stage_key for stage in self._stages)

    def stage(self, key: str) -> StageView:
        for stage in self._stages:
            if stage.stage_key == key:
                return stage
        raise ReceiptContractError(
            f"receipt {self.campaign_id} has no stage {key!r}; its stages are "
            f"{list(self.stage_keys())}"
        )


@dataclass(frozen=True)
class SourceLinkCheck:
    """Whether a chained input cites the digest of its producer's receipt, as given.

    ``status`` is one of:

    - ``"match"``: the cited digest is the given receipt's digest.
    - ``"superseded"``: it is the digest of another given receipt of the same campaign, which
      an owner re-measure has since revised (ADR 0253).
    - ``"mismatch"``: no given receipt of that campaign has the cited digest.
    - ``"missing"``: the producer's receipt was not given.
    - ``"unverifiable"``: the given receipt is a redacted view that states no digest.
    """

    campaign_id: str
    item: ChainedInput
    status: str
    cited_digest: str
    source_digest: str | None


@dataclass(frozen=True)
class ReceiptChain:
    """Receipts of linked campaigns, oldest first: chained segments, re-runs or both."""

    receipts: tuple[CampaignReceipt, ...]

    def __iter__(self) -> Iterator[CampaignReceipt]:
        return iter(self.receipts)

    def __len__(self) -> int:
        return len(self.receipts)

    @property
    def settled_cents(self) -> int:
        """What the campaigns in this chain settled together."""
        return sum(receipt.budget.settled_cents for receipt in self.receipts)

    @property
    def missing_campaign_ids(self) -> tuple[str, ...]:
        """Campaigns a receipt here links to whose own receipt was not given."""
        known = {receipt.campaign_id for receipt in self.receipts}
        linked = [i for receipt in self.receipts for i in receipt.predecessor_ids]
        return tuple(i for i in dict.fromkeys(linked) if i not in known)

    def receipt(self, campaign_id: str) -> CampaignReceipt:
        for receipt in self.receipts:
            if receipt.campaign_id == campaign_id:
                return receipt
        raise ReceiptContractError(f"the chain has no receipt for campaign {campaign_id!r}")

    def stage_history(self, key: str) -> tuple[StageView, ...]:
        """The stage with this key in every receipt that has it, oldest first."""
        found = tuple(s for r in self.receipts for s in r.stages() if s.stage_key == key)
        if not found:
            raise ReceiptContractError(f"no receipt in the chain has a stage {key!r}")
        return found

    def stage(self, key: str) -> StageView:
        """The stage from the newest receipt that has it, whether or not it succeeded there."""
        return self.stage_history(key)[-1]

    def source_output(self, item: ChainedInput | ReusedOutput) -> IoItem:
        """The producer's own output entry behind a chained input or a reused output."""
        stage = self.receipt(item.campaign_id).stage(item.source_stage)
        for attempt in reversed(stage.attempts):
            output = attempt.outputs.get(item.output) if attempt.succeeded else None
            if output is not None and output.sha256 == item.sha256:
                return output
        raise ReceiptContractError(
            f"campaign {item.campaign_id} stage {item.source_stage!r} records no succeeded "
            f"output {item.output!r} with sha256 {item.sha256}"
        )

    def source_link_checks(
        self, superseded: Iterable[Mapping[str, Any] | str | Path | CampaignReceipt] = ()
    ) -> tuple[SourceLinkCheck, ...]:
        """Compare every chained input's ``source_receipt_sha256`` with its producer's receipt.

        A receipt does not say that it is a revision, so a link that cites the digest from
        before a re-measure reads as ``"mismatch"`` unless the earlier receipt is given in
        ``superseded``. A redacted receipt's digest is taken as its response stated it."""
        older = [r for r in _load_all(superseded) if not r.is_redacted]
        return tuple(
            self._link_check(receipt, item, older)
            for receipt in self.receipts
            for item in receipt.chained_inputs
        )

    def _link_check(
        self, receipt: CampaignReceipt, item: ChainedInput, older: list[CampaignReceipt]
    ) -> SourceLinkCheck:
        cited = item.source_receipt_sha256
        source = next((r for r in self.receipts if r.campaign_id == item.campaign_id), None)
        if source is None:
            status = "missing"
        elif source.receipt_digest == cited:
            status = "match"
        elif any(r.campaign_id == item.campaign_id and r.receipt_digest == cited for r in older):
            status = "superseded"
        else:
            status = "unverifiable" if source.receipt_digest is None else "mismatch"
        return SourceLinkCheck(
            campaign_id=receipt.campaign_id,
            item=item,
            status=status,
            cited_digest=cited,
            source_digest=None if source is None else source.receipt_digest,
        )


# -- loading --------------------------------------------------------------------------------


def load_receipt(source: Mapping[str, Any] | str | Path) -> CampaignReceipt:
    """Read a receipt from a mapping, a JSON string, or a file path (``str`` or ``Path``).

    Accepts the bare receipt, the ``GET /campaigns/{id}/receipt`` response around it, and one
    entry of the wave-receipts tool. When the response carries ``receipt_digest`` and the
    receipt is not a redacted view, the digest is recomputed and a mismatch is refused.
    """
    document = _document(source)
    recorded: str | None = None
    named: str | None = None
    while "stages" not in document and "receipt" in document:
        if document["receipt"] is None:
            why = document.get("receipt_absent_reason") or "no reason given"
            raise ReceiptContractError(f"the document carries no receipt ({why})")
        recorded = _opt(document, "receipt_digest", str, "response") or recorded
        named = _opt(document, "campaign_id", str, "response") or named
        document = _typed(document["receipt"], dict, "response.receipt")
    return _receipt(document, recorded, named)


def load_receipt_chain(
    sources: Iterable[Mapping[str, Any] | str | Path | CampaignReceipt],
) -> ReceiptChain:
    """Read the receipts of linked campaigns, given oldest first.

    Refuses a repeated campaign, a receipt placed before one it links to, and a link whose
    output digest the producer's receipt does not record. A linked campaign whose receipt was
    not given is not an error; see ``ReceiptChain.missing_campaign_ids``. Nor is a link that
    cites another digest than the producer's receipt has, because a re-measure legitimately
    revises that receipt; see ``ReceiptChain.source_link_checks``."""
    chain = ReceiptChain(_load_all(sources))
    ids = [receipt.campaign_id for receipt in chain]
    if len(set(ids)) != len(ids):
        raise ReceiptContractError("the chain names a campaign more than once")
    for index, receipt in enumerate(chain):
        late = [i for i in receipt.predecessor_ids if i in ids[index:]]
        if late:
            raise ReceiptContractError(
                f"receipt {receipt.campaign_id} is placed before {late[0]}, which it links to; "
                "give the receipts oldest first"
            )
        reused = () if receipt.rerun is None else receipt.rerun.reused_outputs
        for item in (*receipt.chained_inputs, *reused):
            if item.campaign_id in ids:
                chain.source_output(item)
    return chain


def _load_all(
    sources: Iterable[Mapping[str, Any] | str | Path | CampaignReceipt],
) -> tuple[CampaignReceipt, ...]:
    if isinstance(sources, str | Path | Mapping):
        raise ReceiptContractError("give a list of receipts, oldest first")
    return tuple(s if isinstance(s, CampaignReceipt) else load_receipt(s) for s in sources)


def _document(source: Any) -> dict[str, Any]:
    try:
        if isinstance(source, Mapping):
            # A JSON round trip: an independent copy that holds only JSON values.
            value = json.loads(json.dumps(dict(source)))
        elif isinstance(source, Path):
            value = json.loads(source.read_text(encoding="utf-8"))
        elif isinstance(source, str):
            text = source if source.lstrip()[:1] in ("{", "[") else None
            value = json.loads(Path(source).read_text(encoding="utf-8") if text is None else text)
        else:
            raise ReceiptContractError(
                f"cannot read a receipt from {type(source).__name__}; give a mapping, "
                "a JSON string or a path"
            )
    except ReceiptContractError:
        raise
    except OSError as error:
        raise ReceiptContractError(f"cannot read the receipt file: {error.strerror}") from error
    except (TypeError, ValueError, RecursionError) as error:
        raise ReceiptContractError(f"the receipt is not valid JSON: {error}") from error
    return _typed(value, dict, "receipt")


def _is_redacted(raw: Mapping[str, Any]) -> bool:
    return raw.get("view") == AGENT_VIEW or raw.get(PLAN_WITHHELD) is True


def _digest(receipt: dict[str, Any]) -> str:
    """The platform's canonical receipt digest."""
    text = json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _receipt(raw: dict[str, Any], recorded: str | None, named: str | None) -> CampaignReceipt:
    where = "receipt"
    version = _get(raw, "version", int, where)
    if version not in SUPPORTED_RECEIPT_VERSIONS:
        raise ReceiptContractError(
            f"receipt version {version} is not supported by contract "
            f"{RECEIPT_CONTRACT_VERSION} (supported: {list(SUPPORTED_RECEIPT_VERSIONS)})"
        )
    campaign_id = _get(raw, "campaign_id", str, where)
    if named is not None and named != campaign_id:
        raise ReceiptContractError(
            f"the response names campaign {named} but its receipt is for {campaign_id}"
        )
    redacted = _is_redacted(raw)
    if not redacted:
        computed = _digest(raw)
        if recorded is not None and recorded != computed:
            raise ReceiptContractError(
                f"receipt {campaign_id} does not match its receipt_digest; the JSON was changed"
            )
    budget = _get(raw, "budget", dict, where)
    verdict = _opt(raw, "verdict", dict, where) or {}
    stages = tuple(
        _stage(item, path, campaign_id, version)
        for item, path in _objects({"stages": _get(raw, "stages", list, where)}, "stages", where)
    )
    keys = [stage.stage_key for stage in stages]
    if len(set(keys)) != len(keys):
        raise ReceiptContractError(f"{where}.stages: a stage_key appears more than once")
    return CampaignReceipt(
        version=version,
        campaign_id=campaign_id,
        project_id=_get(raw, "project_id", str, where),
        spec_digest=_get(raw, "spec_digest", str, where),
        status=_get(raw, "status", str, where),
        stop_reason=_opt(raw, "stop_reason", str, where),
        budget=Budget(
            cap_cents=_get(budget, "cap", int, "receipt.budget"),
            held_cents=_get(budget, "held", int, "receipt.budget"),
            settled_cents=_get(budget, "settled", int, "receipt.budget"),
            currency=_get(budget, "currency", str, "receipt.budget"),
        ),
        operational_verdict=_opt(verdict, "operational", str, "receipt.verdict"),
        scientific_verdict=_opt(verdict, "scientific_verdict", str, "receipt.verdict"),
        chained_inputs=tuple(
            _chained(item, path) for item, path in _objects(raw, "chained_inputs", where)
        ),
        rerun=_rerun(raw),
        receipt_digest=recorded if redacted else computed,
        digest_verified=recorded is not None and not redacted,
        raw=raw,
        _stages=stages,
    )


def _stage(raw: dict[str, Any], where: str, campaign_id: str, version: int) -> StageView:
    key = _get(raw, "stage_key", str, where)
    _get(raw, "input", dict, where)
    _get(raw, "attempts", list, where)
    attempts = sorted(
        (_attempt(item, path, key, version) for item, path in _objects(raw, "attempts", where)),
        key=lambda attempt: attempt.attempt,
    )
    if len({attempt.attempt for attempt in attempts}) != len(attempts):
        raise ReceiptContractError(f"{where}.attempts: an attempt number appears more than once")
    return StageView(
        campaign_id=campaign_id,
        stage_key=key,
        status=_get(raw, "status", str, where),
        provider_id=_opt(raw, "provider_id", str, where),
        output_data_class=_opt(raw, "output_data_class", str, where),
        attempts=tuple(attempts),
        stop_results=tuple(
            StopResult(
                metric=_get(item, "metric", str, path),
                op=_opt(item, "op", str, path),
                value=item.get("value"),
                observed=item.get("observed"),
                result=item.get("result"),
            )
            for item, path in _objects(raw, "stop_results", where)
        ),
        raw=raw,
    )


def _attempt(raw: dict[str, Any], where: str, stage_key: str, version: int) -> AttemptView:
    if version >= 2:
        _get(raw, "io", list, where)
    measurements = tuple(
        Measurement(_get(item, "name", str, path), item.get("value"), item)
        for item, path in _objects(raw, "measurements", where)
    )
    io = tuple(_io(item, path) for item, path in _objects(raw, "io", where))
    for label, names in (
        ("measurements", [m.name for m in measurements]),
        ("io", [(item.direction, item.name) for item in io]),
    ):
        if len(set(names)) != len(names):
            raise ReceiptContractError(f"{where}.{label}: a name appears more than once")
    return AttemptView(
        stage_key=stage_key,
        attempt=_get(raw, "attempt", int, where),
        status=_get(raw, "status", str, where),
        failure_class=_opt(raw, "failure_class", str, where),
        exit_code=_opt(raw, "exit_code", int, where),
        provider_id=_opt(raw, "provider_id", str, where),
        hold_cents=_opt(raw, "hold_cents", int, where),
        settled_cents=_opt(raw, "settled_cents", int, where),
        evidence_kind=_opt(raw, "evidence_kind", str, where),
        evidence_digest=_opt(raw, "evidence_digest", str, where),
        run_receipt_digest=_opt(raw, "run_receipt_digest", str, where),
        manifest_id=_opt(raw, "manifest_id", str, where),
        measurements=measurements,
        io=io if version >= 2 else None,
        raw=raw,
    )


def _io(raw: dict[str, Any], where: str) -> IoItem:
    direction = _get(raw, "direction", str, where)
    if direction not in ("input", "output"):
        raise ReceiptContractError(f"{where}.direction: unknown value {direction!r}")
    return IoItem(
        direction=direction,
        name=_get(raw, "name", str, where),
        size_bytes=_opt(raw, "size_bytes", int, where),
        **{
            key: _opt(raw, key, str, where)
            for key in (
                "kind",
                "media_type",
                "sha256",
                "data_class",
                "path",
                "snapshot_id",
                "manifest_id",
                "lineage_node_id",
            )
        },
    )


def _chained(raw: dict[str, Any], where: str) -> ChainedInput:
    return ChainedInput(
        stage_key=_get(raw, "stage_key", str, where),
        input=_get(raw, "input", str, where),
        campaign_id=_get(raw, "campaign_id", str, where),
        source_stage=_get(raw, "stage", str, where),
        output=_get(raw, "output", str, where),
        sha256=_get(raw, "sha256", str, where),
        predecessor=_opt(raw, "predecessor", str, where),
        source_receipt_sha256=_get(raw, "source_receipt_sha256", str, where),
    )


def _rerun(receipt: dict[str, Any]) -> RerunInfo | None:
    raw = _opt(receipt, "rerun", dict, "receipt")
    if raw is None:
        return None
    where = "receipt.rerun"
    source = _get(raw, "rerun_of", str, where)
    return RerunInfo(
        rerun_of=source,
        mode=_get(raw, "mode", str, where),
        source_spec_digest=_opt(raw, "source_spec_digest", str, where),
        retried_stages=tuple(
            _typed(key, str, f"{where}.retried_stages[{index}]")
            for index, key in enumerate(_get(raw, "retried_stages", list, where))
        ),
        reused_outputs=tuple(
            ReusedOutput(
                campaign_id=source,
                source_stage=_get(item, "stage", str, path),
                output=_get(item, "output", str, path),
                sha256=_get(item, "sha256", str, path),
                input=_opt(item, "input", str, path),
                path=_opt(item, "path", str, path),
            )
            for item, path in _objects(raw, "reused_outputs", where)
        ),
        raw=raw,
    )
