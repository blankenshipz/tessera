"""What the latest recorded paper season on this instance did last.

Read-only. Everything comes from that season's ledger, whose hash chain is verified first. The
ledger records forecasts committed before a cutoff, outcomes, scores, void sessions and
interventions. It has no orders or fills, so none are reported: the simulated ones of a paper day
are in separate ``paper-days`` files, which are not read here. What was not recorded is null.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_trading.risk_regime import latest_season
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import _utc

MAX_ACTIVITY = 10
MAX_SESSIONS = 5

Kind = Literal[
    "season_registered",
    "season_started",
    "contestant_added",
    "entry_committed",
    "entry_missed_cutoff",
    "outcomes_recorded",
    "contestant_scored",
    "session_voided",
    "monitor_result",
    "daily_update",
    "other_record",
]

_DETAILS: dict[Kind, str] = {
    "season_registered": "The season was registered.",
    "season_started": "The season started.",
    "contestant_added": "A contestant joined the season.",
    "entry_committed": "A paper entry was recorded before the cutoff.",
    "entry_missed_cutoff": "An entry arrived after the cutoff, so it does not count.",
    "outcomes_recorded": "The outcomes of the session were recorded.",
    "contestant_scored": "The contestant's entry for the session was scored.",
    "session_voided": "The session was voided on its data checks, so it is not scored.",
    "monitor_result": "A monitor result was recorded.",
    "daily_update": "The contestant's daily model update was recorded.",
    "other_record": "Another intervention was recorded.",
}
_MONITORS = {
    "fast_triggers": "A drawdown and forecast check was recorded.",
    "stop_monitor": "A stop monitor result was recorded.",
    "rollback_detector": "A rollback check was recorded.",
    "planned_test": "A planned test result was recorded.",
    "display_band": "An uncertainty band for display was recorded.",
}
# What each table's rows are. A row that fits none of these makes the ledger unreadable.
_SEASON_EVENTS: dict[str, Kind] = {"registered": "season_registered", "started": "season_started"}
_ENTRIES: dict[str, Kind] = {
    "committed": "entry_committed",
    "missed_cutoff": "entry_missed_cutoff",
}
_INTERVENTIONS: dict[str, Kind] = {"monitor": "monitor_result", "daily_update": "daily_update"}


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ActivityOut(_Out):
    """One ledger row. ``trading_date`` and ``contestant_id`` are null when the row has none, and
    ``contestant`` (the label) also when the id is not a registered contestant's."""

    seq: int
    kind: Kind
    detail: str
    trading_date: str | None = None
    contestant_id: str | None = None
    contestant: str | None = None
    recorded_at: str


class SessionOut(_Out):
    """One session with a record, counted from its ledger rows. A contestant that sent nothing has
    no row, so it is in neither ``entries_committed`` nor ``missed_cutoffs``. ``missed_cutoffs``
    counts only what the ledger recorded: a late forecast that ``paper day`` refused leaves no row,
    so more cutoffs may have been missed."""

    trading_date: str
    state: Literal["scored", "void", "not_scored"]
    entries_committed: int
    missed_cutoffs: int
    contestants_scored: int


class ActivitySeasonOut(_Out):
    state: Literal[
        "ok", "no_paper_runs", "data_not_configured", "config_invalid", "not_installed", "refused"
    ]
    problem: str | None = None  # the ledger's refusal code, or the missing package
    season_id: str | None = None
    last_recorded_at: str | None = None
    unreadable_seasons: int = 0  # any of them could be later than the one shown
    truncated: bool = False
    contestants_total: int | None = None
    scheduled_days: int | None = None
    scored_days: int | None = None
    void_days: int | None = None
    entries_committed: int | None = None
    missed_cutoffs: int | None = None
    sessions_total: int | None = None  # sessions with a record; ``sessions`` has the latest
    sessions: list[SessionOut] = []
    activity_total: int | None = None  # rows in the ledger; ``activity`` has the newest
    activity: list[ActivityOut] = []


class PaperActivityOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    latest_paper_season: ActivitySeasonOut


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _kind(table: str, row: Mapping[str, Any]) -> Kind:
    if table == "seasons":
        return _SEASON_EVENTS[row["event"]]
    if table == "commitments":
        return _ENTRIES[row["status"]]
    if table == "interventions":
        return _INTERVENTIONS.get(row["kind"], "other_record")
    fixed: dict[str, Kind] = {
        "contestants": "contestant_added",
        "outcomes": "outcomes_recorded",
        "daily_scores": "contestant_scored",
        "void_days": "session_voided",
    }
    return fixed[table]


def _activity(table: str, row: Mapping[str, Any], labels: Mapping[str, str]) -> ActivityOut:
    kind, contestant = _kind(table, row), _text(row.get("contestant_id"))
    detail = _DETAILS[kind]
    if kind == "monitor_result":
        detail = _MONITORS.get(_text(row.get("monitor")) or "", detail)
    return ActivityOut(
        seq=row["seq"],
        kind=kind,
        detail=detail,
        trading_date=_text(row.get("trading_date")),
        contestant_id=contestant,
        contestant=labels.get(contestant or ""),
        recorded_at=row["recorded_at"],
    )


def _season(ledger: Any) -> dict[str, Any]:
    from tessera_trading_tournament.season_ledger import TABLES

    ledger.verify_chain()
    rows = {table: ledger.rows(table) for table in TABLES}
    newest = sorted(
        ((table, row) for table, found in rows.items() for row in found),
        key=lambda item: item[1]["seq"],
        reverse=True,
    )
    labels = {row["contestant_id"]: row["label"] for row in rows["contestants"]}
    entries = {
        status: Counter(r["trading_date"] for r in rows["commitments"] if r["status"] == status)
        for status in _ENTRIES
    }
    committed, missed = entries["committed"], entries["missed_cutoff"]
    scored = Counter(row["trading_date"] for row in rows["daily_scores"])
    void = {row["trading_date"] for row in rows["void_days"]}
    outcomes = {row["trading_date"] for row in rows["outcomes"]}
    sessions = sorted({*committed, *missed, *scored, *void, *outcomes}, reverse=True)
    return {
        "contestants_total": len(rows["contestants"]),
        "scheduled_days": len(ledger.schedule),
        "scored_days": len(scored),
        "void_days": len(void),
        "entries_committed": committed.total(),
        "missed_cutoffs": missed.total(),
        "sessions_total": len(sessions),
        "sessions": [
            SessionOut(
                trading_date=day,
                state="scored" if day in scored else "void" if day in void else "not_scored",
                entries_committed=committed[day],
                missed_cutoffs=missed[day],
                contestants_scored=scored[day],
            )
            for day in sessions[:MAX_SESSIONS]
        ],
        "activity_total": len(newest),
        "activity": [_activity(table, row, labels) for table, row in newest[:MAX_ACTIVITY]],
    }


def paper_activity(
    store: Any, *, mode: Mode = "paper", now: datetime | None = None
) -> PaperActivityOut:
    """The whole answer. Without a usable season it has no counts and no rows."""
    state, about, season = latest_season(store, _season)
    return PaperActivityOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        latest_paper_season=ActivitySeasonOut(state=state, **about, **season),
    )
