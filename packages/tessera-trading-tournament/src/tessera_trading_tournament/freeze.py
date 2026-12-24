"""Contestants are their settings: any change is a new contestant at day zero.

A ``frozen`` contestant (A) never changes. An ``adaptive`` one (B) changes only through the
daily update its settings describe, and every update is fingerprinted in the ledger. Neither
can be retrained mid-season.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NoReturn

from tessera_trading_tournament.records import (
    TournamentRefused,
    check_digest,
    check_text,
    digest_of,
    omit_unset,
)
from tessera_trading_tournament.season_ledger import SeasonLedger

KINDS = ("frozen", "adaptive")


def settings_digest(settings: Mapping[str, Any]) -> str:
    """The contestant's identity: SHA-256 of its settings as canonical JSON."""
    if not isinstance(settings, Mapping) or not settings:
        raise TournamentRefused("settings_invalid", "settings are a non-empty JSON object")
    return digest_of(dict(settings))


def register_contestant(
    ledger: SeasonLedger,
    label: str,
    settings: Mapping[str, Any],
    *,
    kind: str = "frozen",
    initial_state_digest: str | None = None,
) -> dict[str, Any]:
    """Add a contestant. The same label with other settings is another contestant, which has no
    entries, scores or updates: it starts at day zero."""
    check_text(label, "label")
    if kind not in KINDS:
        raise TournamentRefused("invalid_field", f"kind must be one of {list(KINDS)}")
    if (kind == "adaptive") != (initial_state_digest is not None):
        raise TournamentRefused(
            "initial_state_invalid", "an adaptive contestant, and only that, has an initial state"
        )
    if initial_state_digest is not None:
        check_digest(initial_state_digest, "initial_state_digest")
    digest = settings_digest(settings)
    payload = {
        "contestant_id": digest,
        "label": label,
        "kind": kind,
        "settings": dict(settings),
        "initial_state_digest": initial_state_digest,
        "days_at_registration": 0,
    }
    return ledger.add_contestant(omit_unset(payload, "initial_state_digest"))


def check_settings(ledger: SeasonLedger, contestant_id: str, settings: Mapping[str, Any]) -> None:
    """Refuse settings that are not the contestant's own."""
    ledger.contestant(contestant_id)
    if settings_digest(settings) != contestant_id:
        raise TournamentRefused(
            "settings_changed", "changed settings are a new contestant, which starts at day zero"
        )


def refuse_retrain(ledger: SeasonLedger, contestant_id: str) -> NoReturn:
    """There is no retrain during a season."""
    ledger.contestant(contestant_id)
    raise TournamentRefused(
        "mid_season_retrain_refused",
        "register the retrained model as a new contestant; it starts at day zero",
    )


def record_daily_update(
    ledger: SeasonLedger,
    contestant_id: str,
    trading_date: str,
    *,
    state_before: str,
    state_after: str,
    update_input_digest: str,
) -> dict[str, Any]:
    """Fingerprint an adaptive contestant's one update for a day.

    Each update starts from the state the last one left, so a swapped model breaks the chain."""
    contestant = ledger.contestant(contestant_id)
    if contestant["kind"] != "adaptive":
        refuse_retrain(ledger, contestant_id)
    body = {
        "contestant_id": contestant_id,
        "trading_date": trading_date,
        "state_before": check_digest(state_before, "state_before"),
        "state_after": check_digest(state_after, "state_after"),
        "update_input_digest": check_digest(update_input_digest, "update_input_digest"),
    }
    if trading_date not in {day["trading_date"] for day in ledger.schedule}:
        raise TournamentRefused("not_a_season_day", f"{trading_date} is not in the schedule")

    def check() -> None:
        updates = ledger.rows("interventions", contestant_id=contestant_id, kind="daily_update")
        if updates and trading_date <= updates[-1]["trading_date"]:
            raise TournamentRefused(
                "update_out_of_order", f"updates are recorded through {updates[-1]['trading_date']}"
            )
        expected = updates[-1]["state_after"] if updates else contestant["initial_state_digest"]
        if state_before != expected:
            raise TournamentRefused(
                "update_chain_broken", "the update does not start from the last recorded state"
            )

    return ledger.add_intervention("daily_update", body, check=check)
