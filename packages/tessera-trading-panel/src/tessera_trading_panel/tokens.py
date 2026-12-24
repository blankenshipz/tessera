"""Tokens for session *t*: ratios and ranks from data through *t* only (register 36).

==================== ==========================================================================
Token                Value
==================== ==========================================================================
``total_return``     return into *t*, its own ex-date's split and dividend included
``volume_ratio``     *t*'s volume over the mean of the trailing volumes, each restated to *t*'s
                     share basis by the splits after its day and up to *t*
``range``            ``(high - low) / close``, all from *t*
``rank_*``           average-rank percentile in (0, 1) across *t*'s universe, for the three
                     above and for trailing dollar volume
==================== ==========================================================================

No later split, dividend or restatement can change any of these. A price level can be changed,
since an as-of adjusted price is rescaled by every later action, so a level is refused as a token
(``token_not_invariant``). ``invariance.py`` checks the property on a panel.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ._common import PanelRefused, digest, positive_int
from .panel import SessionView
from .returns_view import events_on, replay_fields, session_return, split_multiplier
from .universe import Universe

TOKENS_VERSION = "tessera-trading-tokens-v1"
RATIO_TOKENS = ("total_return", "volume_ratio", "range")
RANK_TOKENS = ("rank_total_return", "rank_volume_ratio", "rank_range", "rank_dollar_volume")
TOKEN_FIELDS = (*RATIO_TOKENS, *RANK_TOKENS)


@dataclass(frozen=True)
class TokenRule:
    """``volume_window`` sessions before *t*, of which ``min_volumes`` must have a volume."""

    volume_window: int = 20
    min_volumes: int = 5

    def __post_init__(self) -> None:
        positive_int(self.volume_window, "volume_window")
        positive_int(self.min_volumes, "min_volumes")
        if self.min_volumes > self.volume_window:
            raise PanelRefused("parameter_invalid", "needs min_volumes <= volume_window")


def check_token_fields(names: Iterable[str]) -> tuple[str, ...]:
    """``names`` in the canonical order. Only the declared ratios and ranks are tokens; a price
    level, adjusted or raw, or any other field is refused."""
    asked = set(names)
    levels = sorted(str(name) for name in asked - set(TOKEN_FIELDS))
    if levels:
        raise PanelRefused(
            "token_not_invariant",
            f"{', '.join(levels)}: a token is one of the ratios and ranks "
            f"{', '.join(TOKEN_FIELDS)}, never a price level",
        )
    return tuple(name for name in TOKEN_FIELDS if name in asked)


def token_definition_digest(rule: TokenRule | None = None) -> str:
    """Identifies what the tokens mean; it changes with the version, fields or windows."""
    chosen = rule or TokenRule()
    return digest(
        {
            "version": TOKENS_VERSION,
            "fields": list(TOKEN_FIELDS),
            "volume_window": chosen.volume_window,
            "min_volumes": chosen.min_volumes,
        }
    )


def volume_ratio(view: SessionView, entity: str, rule: TokenRule) -> float | None:
    """Volume over its trailing mean on the view session's share basis."""
    field = replay_fields(view.replay_policy).volume
    volume = view.number(entity, field, view.session)
    if volume is None:
        return None
    basis = split_multiplier(events_on(view, entity, view.session).split)
    prior: list[float] = []
    for stamp in reversed(view.stamps[-rule.volume_window - 1 : -1]):
        held = view.number(entity, field, stamp.session)
        if held is not None:
            prior.append(held * basis)
        basis *= split_multiplier(events_on(view, entity, stamp.session).split)
    if len(prior) < rule.min_volumes:
        return None
    level = math.fsum(prior) / len(prior)
    return volume / level if level > 0 else None


def day_range(view: SessionView, entity: str) -> float | None:
    high, low, close = (
        view.number(entity, name, view.session) for name in ("high", "low", "close")
    )
    if high is None or low is None or close is None:
        return None
    if not 0 < low <= close <= high:
        raise PanelRefused(
            "price_invalid", f"{entity} {view.session}: not 0 < low <= close <= high"
        )
    return (high - low) / close


def percentile_ranks(values: Mapping[str, float]) -> dict[str, float]:
    """``(average rank - 0.5) / n``: in (0, 1), and equal for equal values."""
    ordered = sorted(values, key=lambda name: (values[name], name))
    ranks: dict[str, float] = {}
    start = 0
    while start < len(ordered):
        end = start
        while end < len(ordered) and values[ordered[end]] == values[ordered[start]]:
            end += 1
        for name in ordered[start:end]:
            ranks[name] = (start + end) / 2 / len(ordered)  # mean of ranks start+1..end, less 0.5
        start = end
    return ranks


def session_tokens(
    view: SessionView, universe: Universe, rule: TokenRule | None = None
) -> dict[str, dict[str, Any]]:
    """``{entity: {token: value}}`` for the universe's members. A token that cannot be computed
    is left out; ``refusals`` then gives the code when the data itself was refused.
    ``events_unsettled`` marks a return whose ex-date events may still be missing."""
    if universe.session != view.session:
        raise PanelRefused("session_mismatch", f"{universe.session} is not {view.session}")
    chosen = rule or TokenRule()
    out: dict[str, dict[str, Any]] = {}
    for entity in universe.names:
        row: dict[str, Any] = {}
        refusals: dict[str, str] = {}
        try:
            found = session_return(view, entity)
            if found is not None:
                row["total_return"] = found.value
                if not found.events_settled:
                    row["events_unsettled"] = True
        except PanelRefused as error:
            if error.code == "returns_package_absent":
                raise
            refusals["total_return"] = error.code
        for name, compute in (
            ("volume_ratio", lambda entity=entity: volume_ratio(view, entity, chosen)),
            ("range", lambda entity=entity: day_range(view, entity)),
        ):
            try:
                value = compute()
            except PanelRefused as error:
                refusals[name] = error.code
            else:
                if value is not None:
                    row[name] = value
        if refusals:
            row["refusals"] = refusals
        out[entity] = row
    for name in RATIO_TOKENS:
        ranks = percentile_ranks({e: row[name] for e, row in out.items() if name in row})
        for entity, rank in ranks.items():
            out[entity][f"rank_{name}"] = rank
    levels = {member.entity: member.dollar_volume for member in universe.members}
    for entity, rank in percentile_ranks(levels).items():
        out[entity]["rank_dollar_volume"] = rank
    return out
