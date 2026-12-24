"""Eligibility (change 22): cover 95% of the universe on 90% of the season's non-void days.

The days counted are the season's, up to the last cutoff that has passed, whenever the
contestant joined. So a missed cutoff, an absent file and a late start all count against the
90%, and re-registering cannot shed a bad record.
"""

from __future__ import annotations

from typing import Any

from tessera_trading_tournament.records import labelled, share
from tessera_trading_tournament.season_ledger import SeasonLedger

MIN_COVERAGE = 0.95
MIN_DAYS = 0.90


def assess_eligibility(
    ledger: SeasonLedger,
    contestant_id: str,
    *,
    min_coverage: float = MIN_COVERAGE,
    min_days: float = MIN_DAYS,
) -> dict[str, Any]:
    coverage, needed = share(min_coverage, "min_coverage"), share(min_days, "min_days")
    contestant = ledger.contestant(contestant_id)
    now, universe_count = ledger.now(), len(ledger.universe)
    void = {row["trading_date"] for row in ledger.rows("void_days")}
    entries = {
        row["trading_date"]: row for row in ledger.rows("commitments", contestant_id=contestant_id)
    }
    counts = dict.fromkeys(("covered", "under_covered", "missed_cutoff", "no_entry", "void"), 0)
    days = []
    for day in ledger.schedule:
        if now < day["cutoff"]:
            break
        date = day["trading_date"]
        entry = entries.get(date)
        if date in void:
            state = "void"
        elif entry is None:
            state = "no_entry"
        elif entry["status"] == "missed_cutoff":
            state = "missed_cutoff"
        elif entry.get("covered_count", 0) >= coverage * universe_count:
            state = "covered"
        else:
            state = "under_covered"
        counts[state] += 1
        days.append({"trading_date": date, "state": state})
    counted = len(days) - counts["void"]
    return labelled(
        {
            "contestant_id": contestant_id,
            "label": contestant["label"],
            "eligible": counted > 0 and counts["covered"] >= needed * counted,
            "min_coverage": min_coverage,
            "min_days": min_days,
            "non_void_days": counted,
            "covered_share": counts["covered"] / counted if counted else 0.0,
            "counts": counts,
            "days": days,
        }
    )
