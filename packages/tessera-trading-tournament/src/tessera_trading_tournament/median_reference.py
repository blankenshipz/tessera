"""The quantile-wise median of the frozen contestants: a reference line, never a contestant."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from statistics import median
from typing import Any

from tessera_trading_tournament.records import TournamentRefused, check_number, labelled

QuantileForecast = Mapping[str, Sequence[float]]  # name -> one value per level


def median_reference(
    levels: Sequence[float],
    members: Mapping[str, QuantileForecast],
    *,
    kinds: Mapping[str, str],
) -> dict[str, Any]:
    """The median across ``members`` at each level of each name.

    One member is returned as it is and two are averaged; both are marked ``degenerate``,
    because neither is robust to a bad member. ``kinds`` gives each member's contestant kind,
    and only ``frozen`` members are allowed. Names not forecast by every member are dropped and
    listed, so the reference never changes its membership from name to name."""
    grid = [check_number(level, "level") for level in levels]
    if not grid or any(not 0 < x < 1 for x in grid) or sorted(set(grid)) != grid:
        raise TournamentRefused("invalid_field", "levels must increase strictly inside (0, 1)")
    if not members:
        raise TournamentRefused("no_members", "a median reference needs at least one member")
    checked: dict[str, dict[str, list[float]]] = {}
    for ident, forecast in members.items():
        if kinds.get(ident) != "frozen":
            raise TournamentRefused("member_not_frozen", f"{ident} is not a frozen contestant")
        checked[ident] = {}
        for name, values in forecast.items():
            row = [check_number(value, f"{ident} {name}") for value in values]
            if len(row) != len(grid) or sorted(row) != row:
                raise TournamentRefused(
                    "quantiles_invalid", f"{ident} {name}: one non-decreasing value per level"
                )
            checked[ident][name] = row
    names = [set(forecast) for forecast in checked.values()]
    common = sorted(set.intersection(*names))
    if not common:
        raise TournamentRefused("no_common_names", "the members share no name")
    return labelled(
        {
            "kind": "median_reference",
            "promotable": False,
            "members": sorted(checked),
            "degenerate": len(checked) < 3,
            "levels": grid,
            "quantiles": {
                name: [
                    median(column)
                    for column in zip(*(f[name] for f in checked.values()), strict=True)
                ]
                for name in common
            },
            "dropped_names": sorted(set.union(*names) - set(common)),
        }
    )
