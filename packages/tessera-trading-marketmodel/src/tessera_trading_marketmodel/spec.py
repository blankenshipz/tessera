"""The model specification: its shape, its exact parameter count and its digest.

The model is a pre-norm transformer over a grid of sessions by stocks. Each layer has

* **date attention**: a stock attends to its own past, itself included, over the last
  ``context_sessions`` sessions, with one learned bias per head and lag;
* **stock attention**: within one session, a stock attends to the stocks present that day;
* a two-layer feed-forward block.

One linear head per horizon reads the last layer. Each horizon is one direct output: nothing is
rolled forward, so a rollout setting or a horizon without its own head is refused.

:meth:`MarketModelSpec.parameter_count` is arithmetic on the specification. The PyTorch workload
must have exactly that many parameters, and its tests check it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any

from tessera_trading_panel import TOKEN_FIELDS

from ._common import MarketModelRefused, canonical_bytes, digest, finite, whole

SPEC_VERSION = "tessera-trading-marketmodel-spec-v1"
HORIZONS = (1, 5)
_ROLLOUT = re.compile(r"auto_?regress|roll_?out|recursive|multi_?step|steps_ahead", re.IGNORECASE)


@dataclass(frozen=True)
class MarketModelSpec:
    """The defaults give 995,970 parameters. ``dropout`` is 0 so that a training step is a plain
    function of the weights and the batch; the forecast paths never apply it."""

    d_model: int = 128
    n_heads: int = 8
    n_layers: int = 4
    ffn_dim: int = 448
    context_sessions: int = 60
    input_dim: int = len(TOKEN_FIELDS)
    dropout: float = 0.0
    horizons: tuple[int, ...] = HORIZONS

    def __post_init__(self) -> None:
        for name in ("d_model", "n_heads", "n_layers", "ffn_dim", "context_sessions", "input_dim"):
            whole(getattr(self, name), name)
        if self.d_model % self.n_heads:
            raise MarketModelRefused("parameter_invalid", "d_model must be a multiple of n_heads")
        if self.input_dim != len(TOKEN_FIELDS):
            raise MarketModelRefused(
                "parameter_invalid", f"input_dim must be {len(TOKEN_FIELDS)}, one per token field"
            )
        try:
            dropout = finite(self.dropout, "dropout") + 0.0  # -0.0 becomes 0.0
        except ValueError as error:
            raise MarketModelRefused("parameter_invalid", str(error)) from None
        if not 0 <= dropout < 1:
            raise MarketModelRefused("parameter_invalid", "dropout must be in [0, 1)")
        object.__setattr__(self, "dropout", dropout)
        given = self.horizons
        if (
            not isinstance(given, list | tuple)
            or any(type(horizon) is not int for horizon in given)
            or tuple(given) != HORIZONS
        ):
            raise MarketModelRefused(
                "horizon_unsupported",
                f"{given!r}: the model has one direct head for each of {list(HORIZONS)} sessions",
            )
        object.__setattr__(self, "horizons", HORIZONS)

    # -- parameters ------------------------------------------------------------------------

    def parameter_breakdown(self) -> dict[str, int]:
        """Parameters by part, over all layers. They sum to :meth:`parameter_count`."""
        d, layers = self.d_model, self.n_layers
        attention = 4 * (d * d + d)  # query, key, value and output projections with bias
        out = {
            "input_projection": self.input_dim * d + d,
            "date_attention": layers * attention,
            "date_lag_bias": layers * self.n_heads * self.context_sessions,
            "stock_attention": layers * attention,
            "feed_forward": layers * (2 * d * self.ffn_dim + self.ffn_dim + d),
            "layer_norms": layers * 3 * 2 * d,
            "final_norm": 2 * d,
        }
        out.update({f"head_{horizon}": d + 1 for horizon in self.horizons})
        return out

    def parameter_count(self) -> int:
        return sum(self.parameter_breakdown().values())

    # -- bytes -----------------------------------------------------------------------------

    def to_json(self) -> dict[str, Any]:
        return {"version": SPEC_VERSION, **asdict(self), "horizons": list(self.horizons)}

    def canonical_bytes(self) -> bytes:
        """Sorted keys, compact separators, ASCII."""
        return canonical_bytes(self.to_json())

    @classmethod
    def from_json(cls, payload: Any) -> MarketModelSpec:
        """A specification from a mapping. Fields left out take their defaults; an unknown field
        is refused, and one that asks for a rollout is refused as such."""
        if not isinstance(payload, Mapping):
            raise MarketModelRefused("spec_invalid", "a specification is an object")
        known = {field.name for field in fields(cls)}
        for name in sorted(str(key) for key in payload if key not in known | {"version"}):
            if _ROLLOUT.search(name):
                raise MarketModelRefused(
                    "rollout_refused",
                    f"{name}: each horizon is one direct output, never a rollout",
                )
            raise MarketModelRefused("spec_field_unknown", name)
        if payload.get("version", SPEC_VERSION) != SPEC_VERSION:
            raise MarketModelRefused("spec_invalid", f"not a {SPEC_VERSION}")
        return cls(**{name: payload[name] for name in known if name in payload})


def spec_digest(spec: MarketModelSpec) -> str:
    """sha256 hex of the specification's canonical JSON."""
    return digest(spec.to_json())
