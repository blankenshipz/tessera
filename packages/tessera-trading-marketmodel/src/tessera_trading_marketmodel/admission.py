"""The data gate: which panels the market model may read.

A synthetic panel is admitted. It must carry the generator's own marks: the ``synthetic`` label and
only synthetic sources. A label that its sources contradict is refused, not believed.

Every other panel counts as real data and is refused, in this order:

1. ``parity_required`` or the parity package's own code, until each forecast horizon has a logged,
   passing training/serving parity record for exactly this code, specification and weights;
2. ``parity_flips``, unless every comparison in those records has zero flips;
3. ``real_training_closed``, always. Real training stays closed until baseline qualification
   passes. No argument opens it; that takes a reviewed code change.

An admitted panel gives an :class:`Admission`, which its batches carry. Training and batch
forecasts refuse a batch without one.

The gate reads labels and records. It cannot tell a real panel whose label and sources were both
forged from a synthetic one. ``source_digest``, ``weights_digest``, ``expected_spec_digest`` and
``hardware`` in :class:`ParityEvidence` are the caller's inputs: the gate compares records with them
but does not work them out. Compute them from the code and weights about to run, never from a
cached value or from the record itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tessera_trading_panel import Panel, token_definition_digest
from tessera_trading_panel.synth import CONNECTOR_ID
from tessera_trading_parity import ParityRecord, require_parity_pass

from ._common import SYNTHETIC, MarketModelRefused, digest, peer_refusals, sha256_text
from .spec import HORIZONS, MarketModelSpec, spec_digest

PURPOSES = ("training", "evaluation")
REAL_TRAINING_CLOSED = "real_training_closed"


@dataclass(frozen=True)
class Admission:
    """An admitted panel, by digest. Only :func:`admit_panel` issues a valid one: one built by
    hand or changed with ``dataclasses.replace`` is refused. That stops mistakes, not code that
    sets private fields."""

    panel_digest: str
    data_label: str
    purpose: str
    mode: str = SYNTHETIC  # the only mode there is while real training is closed
    _issued: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class ParityEvidence:
    """One horizon's parity record, and what the caller is about to run. ``source_digest`` covers
    the source files (``contract.source_digest``) and ``weights_digest`` the weights checked.

    All but the record and its history are the caller's claims. Compute both digests from the
    actual files and weights each time; a cached value would vouch for a model that has changed."""

    record: ParityRecord | bytes | str | Path | Mapping[str, Any]
    history: str | Path
    source_digest: str
    weights_digest: str
    hardware: Mapping[str, Any]
    expected_spec_digest: str  # of the parity spec, whose tolerances the record was judged by


def model_code_digest(
    source_digest: str, spec: MarketModelSpec, horizon: int, weights_digest: str
) -> str:
    """The ``code_digest`` of a parity record for one head of one model.

    A digest of source files alone does not say which model ran, so a record for one
    specification, head or set of weights would also pass for another."""
    if horizon not in HORIZONS:
        raise MarketModelRefused("horizon_unsupported", f"{horizon!r} is not one of {HORIZONS}")
    return digest(
        {
            "source_digest": sha256_text(source_digest, "source_digest"),
            "spec_digest": spec_digest(spec),
            "horizon": horizon,
            "weights_digest": sha256_text(weights_digest, "weights_digest"),
        }
    )


def is_synthetic(panel: Panel) -> bool:
    """Whether the panel carries the synthetic generator's label and only its sources."""
    marked = [
        source.get("connector_id") == CONNECTOR_ID and source.get("licence_label") == SYNTHETIC
        for source in panel.sources
    ]
    if panel.label != SYNTHETIC:
        return False
    if not marked or not all(marked):
        raise MarketModelRefused(
            "synthetic_marker_contradicted",
            "the panel is labelled synthetic, but not all its sources are the synthetic generator",
        )
    return True


def recorded_flips(payload: Mapping[str, Any]) -> int:
    """Every flip in a parity record's payload: between the paths, in the rerun and under each
    perturbation. Figures that compared no decision are refused; they show nothing."""
    compared = payload["comparison"]
    perturbed = [
        item
        for result in payload["perturbations"]
        for item in (*result["comparisons"], *result["parity"])
    ]
    decisions = [
        payload["flips"]["compared"],
        *compared["rerun_decisions_compared"].values(),
        *(item["decisions_compared"] for item in perturbed),
    ]
    if not perturbed or not all(decisions):
        raise MarketModelRefused("parity_nothing_compared", "a parity check compared no decision")
    return (
        payload["flips"]["count"]
        + compared["rerun_flips"]["total"]
        + sum(item["flips"] for item in perturbed)
    )


def require_head_parity(
    spec: MarketModelSpec, horizon: int, evidence: ParityEvidence
) -> ParityRecord:
    """One head's checked record: logged, passing, for this very model, without a single flip."""
    if evidence.expected_spec_digest is None:
        raise MarketModelRefused("parity_required", "name the parity spec's digest")
    code = model_code_digest(evidence.source_digest, spec, horizon, evidence.weights_digest)
    with peer_refusals():
        record = require_parity_pass(
            evidence.record,
            code_digest=code,
            token_digest=token_definition_digest(),
            hardware=evidence.hardware,
            history=evidence.history,
            expected_spec_digest=evidence.expected_spec_digest,
        )
    flips = recorded_flips(record.payload)
    if flips:
        raise MarketModelRefused("parity_flips", f"horizon {horizon}: {flips} flips, not 0")
    return record


def require_zero_flip_parity(
    spec: MarketModelSpec, parity: Mapping[int, ParityEvidence] | None
) -> dict[int, ParityRecord]:
    """:func:`require_head_parity` for every head; one without evidence is refused.

    It trusts the digests and hardware in ``parity`` as given (see :class:`ParityEvidence`)."""
    given = dict(parity or {})
    if set(given) != set(HORIZONS):
        raise MarketModelRefused(
            "parity_required", f"needs a parity record for each of the horizons {list(HORIZONS)}"
        )
    if len({(item.source_digest, item.weights_digest) for item in given.values()}) != 1:
        raise MarketModelRefused("parity_required", "the records are for different models")
    return {horizon: require_head_parity(spec, horizon, given[horizon]) for horizon in HORIZONS}


def check_admission(admission: Any) -> Admission:
    """The admission, if :func:`admit_panel` issued it for synthetic data."""
    if (
        not isinstance(admission, Admission)
        or not admission._issued
        or (admission.mode, admission.data_label) != (SYNTHETIC, SYNTHETIC)
    ):
        raise MarketModelRefused(
            "admission_required", "needs the synthetic admission that admit_panel gives"
        )
    return admission


def admit_panel(
    panel: Panel,
    *,
    purpose: str,
    synthetic: bool | None = None,
    spec: MarketModelSpec | None = None,
    parity: Mapping[int, ParityEvidence] | None = None,
) -> Admission:
    """Admit a synthetic panel for ``training`` or ``evaluation``; refuse any other.

    ``synthetic`` is what the caller believes, and is checked against the panel. ``spec`` and
    ``parity`` matter for real data only, which is refused even with a complete set of records."""
    if purpose not in PURPOSES:
        raise MarketModelRefused("purpose_unknown", f"{purpose!r} is not one of {PURPOSES}")
    if not isinstance(panel, Panel):
        raise MarketModelRefused("panel_invalid", f"{type(panel).__name__} is not a Panel")
    actual = is_synthetic(panel)
    if synthetic is not None and synthetic is not actual:
        raise MarketModelRefused(
            "synthetic_marker_contradicted",
            f"called {'synthetic' if synthetic else 'real'}, but the panel says otherwise",
        )
    if actual:
        admission = Admission(panel.digest, SYNTHETIC, purpose)
        object.__setattr__(admission, "_issued", True)
        return admission
    require_zero_flip_parity(spec or MarketModelSpec(), parity)
    raise MarketModelRefused(
        REAL_TRAINING_CLOSED,
        f"{purpose} on real data stays closed until baseline qualification passes",
    )
