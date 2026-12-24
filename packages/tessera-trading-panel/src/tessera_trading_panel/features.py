"""Feature rows for a batch of sessions and for one session, with one contract.

``build_batch`` applies releases once, in ``known_at`` order, as it walks the calendar;
``build_single_date`` selects one session's view from all rows, as a serving path would. They
must agree exactly, and because they select rows differently that agreement is a real control:
a failure means the point-in-time selection is broken.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ._common import utc_text
from .panel import Panel, SessionView
from .tokens import TOKEN_FIELDS, TokenRule, check_token_fields, session_tokens
from .universe import UniverseRule, rule_for, universe_at

FeatureRow = dict[str, Any]


def _rows(
    view: SessionView,
    label: str | None,
    universe_rule: UniverseRule,
    token_rule: TokenRule | None,
    fields: tuple[str, ...],
) -> list[FeatureRow]:
    universe = universe_at(view, universe_rule)
    tokens = session_tokens(view, universe, token_rule)
    rows = []
    for entity in sorted(universe.names):
        found = tokens[entity]
        row: FeatureRow = {
            "session": view.session,
            "entity": entity,
            "decision_time": utc_text(view.decision_time),
            "weight": universe.weights[entity],
        }
        row.update({name: found[name] for name in fields if name in found})
        row.update(
            {name: found[name] for name in ("events_unsettled", "refusals") if name in found}
        )
        if label is not None:
            row["data_label"] = label
        rows.append(row)
    return rows


def build_batch(
    panel: Panel,
    sessions: Iterable[str] | None = None,
    *,
    universe_rule: UniverseRule | None = None,
    token_rule: TokenRule | None = None,
    fields: Iterable[str] = TOKEN_FIELDS,
) -> dict[str, list[FeatureRow]]:
    """``{session: rows}`` in calendar order (default: every session). A session's rows are its
    universe's members sorted by entity; a token that cannot be computed is left out."""
    chosen = check_token_fields(fields)
    rule = rule_for(panel, universe_rule)
    wanted = panel.sessions if sessions is None else sessions
    return {
        view.session: _rows(view, panel.label, rule, token_rule, chosen)
        for view in panel.sweep(wanted)
    }


def build_single_date(
    panel: Panel,
    session: str,
    *,
    universe_rule: UniverseRule | None = None,
    token_rule: TokenRule | None = None,
    fields: Iterable[str] = TOKEN_FIELDS,
) -> list[FeatureRow]:
    """``build_batch(panel, [session])[session]``, computed without the batch's sweep."""
    chosen = check_token_fields(fields)
    rule = rule_for(panel, universe_rule)
    return _rows(panel.view(session), panel.label, rule, token_rule, chosen)
