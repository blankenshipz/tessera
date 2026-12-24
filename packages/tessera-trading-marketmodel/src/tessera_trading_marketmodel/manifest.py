"""The run manifest: what one synthetic run of the market model was made of, by digest.

It holds no time and no path, so the same run on the same machine has the same digest. It says
what ran, not that the result is any good.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from tessera_trading_panel import token_definition_digest

from ._common import SYNTHETIC, MarketModelRefused, canonical_bytes, digest, sha256_text, whole
from .spec import MarketModelSpec, spec_digest

MANIFEST_VERSION = "tessera-trading-marketmodel-run-v1"
KINDS = ("smoke_training", "parity")
_DIGESTS = ("panel_digest", "source_digest", "initial_weights_digest", "weights_digest")


@dataclass(frozen=True)
class RunManifest:
    """``initial_weights_digest`` is of the seeded weights and ``weights_digest`` of those after
    ``steps`` training steps. ``hardware`` is the caller's claim, as in a parity record."""

    kind: str
    spec: MarketModelSpec
    seed: int
    steps: int
    panel_digest: str
    source_digest: str
    initial_weights_digest: str
    weights_digest: str
    hardware: Mapping[str, Any]
    data_label: str = SYNTHETIC

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise MarketModelRefused("manifest_invalid", f"{self.kind!r} is not one of {KINDS}")
        if self.data_label != SYNTHETIC:
            raise MarketModelRefused("manifest_invalid", "only synthetic runs have a manifest")
        whole(self.seed, "seed", 0)
        whole(self.steps, "steps", 0)
        for name in _DIGESTS:
            sha256_text(getattr(self, name), name)
        if not isinstance(self.hardware, Mapping) or not self.hardware:
            raise MarketModelRefused("manifest_invalid", "hardware must be a non-empty object")
        if self.steps == 0 and self.weights_digest != self.initial_weights_digest:
            raise MarketModelRefused("manifest_invalid", "the weights changed without a step")

    def to_json(self) -> dict[str, Any]:
        return {
            "version": MANIFEST_VERSION,
            "kind": self.kind,
            "data_label": self.data_label,
            "spec": self.spec.to_json(),
            "spec_digest": spec_digest(self.spec),
            "parameter_count": self.spec.parameter_count(),
            "token_digest": token_definition_digest(),
            "seed": self.seed,
            "steps": self.steps,
            **{name: getattr(self, name) for name in _DIGESTS},
            "hardware": dict(self.hardware),
        }

    def canonical_bytes(self) -> bytes:
        return canonical_bytes(self.to_json())

    @classmethod
    def from_json(cls, payload: Any) -> RunManifest:
        """Read a manifest back. One whose derived fields are not its own is refused."""
        try:
            names = {field.name for field in fields(cls)}
            given = {name: payload[name] for name in names}
            manifest = cls(**{**given, "spec": MarketModelSpec.from_json(given["spec"])})
        except (KeyError, TypeError) as error:
            raise MarketModelRefused("manifest_invalid", f"malformed: {error}") from None
        if canonical_bytes(manifest.to_json()) != canonical_bytes(payload):
            raise MarketModelRefused("manifest_invalid", "the manifest does not describe itself")
        return manifest


def manifest_digest(manifest: RunManifest) -> str:
    """sha256 hex of the manifest's canonical JSON."""
    return digest(manifest.to_json())
