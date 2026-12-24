"""The season gate card (change 21): what a season asks, fixed by digest before day 1.

A card that names no primary comparison describes a season that promotes nothing and spends no
alpha slice. A card whose calibration figures come from a toy example cannot be pre-registered,
nor can one that names a primary but gives no ``clip_scale``, since no monitor could evaluate it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from tessera_trading_tournament.records import (
    PROVENANCES,
    TournamentRefused,
    check_number,
    check_text,
    digest_of,
    omit_unset,
)

CARD_FORMAT = "tessera-trading-season-gate-card-v1"
# The planned tests this package can run, and the spending rule each one uses.
TESTS = {
    "one_sided_hac_pocock": "pocock",
    "one_sided_hac_obrien_fleming": "obrien_fleming",
}
_TEXT = (
    "question",
    "universe",
    "a_comparator",
    "daily_statistic",
    "mid_test_event_rules",
    "void_day_rule",
    "what_a_pass_would_not_show",
)


def require_replay_provenance(provenance: Any, where: str) -> None:
    """Refuse ``toy`` figures for pre-registration."""
    if provenance not in PROVENANCES:
        raise TournamentRefused(
            "provenance_invalid", f"{where}: provenance must be one of {list(PROVENANCES)}"
        )
    if provenance == "toy":
        raise TournamentRefused(
            "toy_provenance_refused", f"{where}: a toy figure cannot be pre-registered"
        )


@dataclass(frozen=True)
class GateCard:
    question: str
    universe: str
    a_comparator: str
    daily_statistic: str
    test: str
    look_sizes: tuple[int, ...]
    clip_level: float  # in standard deviations of the walk-forward replay
    minimum_detectable_edge: float
    alpha_slice: float
    mid_test_event_rules: str
    void_day_rule: str
    what_a_pass_would_not_show: str
    provenance: str  # of the power, clip and calibration figures: "toy" or "replay"
    primary_comparison: str | None = None
    clip_scale: float | None = None  # the replay standard deviation the clip level multiplies

    def __post_init__(self) -> None:
        for name in _TEXT:
            check_text(getattr(self, name), name)
        if self.test not in TESTS:
            raise TournamentRefused("invalid_field", f"test must be one of {sorted(TESTS)}")
        looks = self.look_sizes
        if (
            not isinstance(looks, list | tuple)
            or not looks
            or any(isinstance(n, bool) or not isinstance(n, int) or n < 2 for n in looks)
            or any(later <= earlier for earlier, later in zip(looks, looks[1:], strict=False))
        ):
            raise TournamentRefused("invalid_field", "look_sizes must be increasing day counts")
        object.__setattr__(self, "look_sizes", tuple(looks))
        for name in ("clip_level", "minimum_detectable_edge"):
            object.__setattr__(self, name, check_number(getattr(self, name), name, positive=True))
        if self.clip_scale is not None:
            scale = check_number(self.clip_scale, "clip_scale", positive=True)
            object.__setattr__(self, "clip_scale", scale)
        if self.provenance not in PROVENANCES:
            raise TournamentRefused(
                "provenance_invalid", f"provenance must be one of {list(PROVENANCES)}"
            )
        alpha = check_number(self.alpha_slice, "alpha_slice")
        object.__setattr__(self, "alpha_slice", alpha)
        if self.primary_comparison is None:
            if alpha != 0.0:
                raise TournamentRefused(
                    "alpha_without_primary",
                    "a card that names no primary comparison spends no alpha slice; set it to 0",
                )
            return
        check_text(self.primary_comparison, "primary_comparison")
        if self.primary_comparison == self.a_comparator:
            raise TournamentRefused("invalid_field", "the primary cannot be its own comparator")
        if not 0.0 < alpha < 1.0:
            raise TournamentRefused("invalid_field", "alpha_slice must be in (0, 1)")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> GateCard:
        """Strict: an unknown or missing field is refused. ``primary_comparison`` may be left
        out, which means the season has none."""
        if not isinstance(raw, Mapping):
            raise TournamentRefused("gate_card_invalid", "a gate card is a JSON object")
        body = dict(raw)
        if body.pop("format", CARD_FORMAT) != CARD_FORMAT:
            raise TournamentRefused("gate_card_invalid", f"format must be {CARD_FORMAT}")
        known = {item.name for item in fields(cls)}
        unknown = sorted(set(body) - known)
        missing = sorted(known - {"primary_comparison", "clip_scale"} - set(body))
        if unknown or missing:
            raise TournamentRefused(
                "gate_card_invalid", f"unknown fields {unknown}, missing fields {missing}"
            )
        return cls(**body)

    def to_dict(self) -> dict[str, Any]:
        body = {item.name: getattr(self, item.name) for item in fields(self)}
        body["look_sizes"] = list(self.look_sizes)
        return {"format": CARD_FORMAT, **omit_unset(body, "primary_comparison", "clip_scale")}

    @property
    def digest(self) -> str:
        return digest_of(self.to_dict())

    @property
    def promotable(self) -> bool:
        """Whether the card names a comparison at all. Never true without a primary."""
        return self.primary_comparison is not None

    @property
    def alpha_spent(self) -> float:
        return self.alpha_slice if self.promotable else 0.0

    @property
    def spending(self) -> str:
        return TESTS[self.test]

    def require_pre_registerable(self) -> None:
        require_replay_provenance(self.provenance, "gate card")
        if self.promotable and self.clip_scale is None:
            raise TournamentRefused(
                "clip_scale_missing", "a card that names a primary needs its replay clip_scale"
            )
