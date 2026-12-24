#!/usr/bin/env python3
"""Opt-in live verification of the Vast.ai adapter. **Costs money with --run.**

A dry run unless ``--run`` and an exact ``--confirm spend-up-to-Nc`` are both given. Running it
needs the owner's separate go-ahead for Vast.ai. See ``_common.py`` for what it does. The entry in
the operator file must allow a caller watchdog and set a small ``reserve_cents``, which counts
towards ``--max-cents``.

    vast_live.py                                      # the plan; no network, no credential
    vast_live.py --run --confirm spend-up-to-20c --max-cents 20 --config /abs/vendors.json \\
        --state-directory /abs/private --image IMAGE@sha256:DIGEST --gpu-id RTX_3060
"""

from __future__ import annotations

import sys
from decimal import Decimal
from typing import Any

from _common import LIST_WAIT_SECONDS, Evidence, Harness, main, verdict

from tessera_control.compute_vendor_money import HOURS_PER_MONTH, parse_amount_usd

FIXED_RATE_SECONDS = 3600  # a shorter life says little about "for the life of the instance"
STORAGE_TOLERANCE = Decimal("0.1")


def assess(evidence: Evidence) -> dict[str, dict[str, Any]]:
    created = evidence.created
    listed = evidence.listed_after_seconds
    found = {
        "A4": verdict(created, f"a create sent as PUT made an instance: {created}"),
        "A5": _storage(evidence),
        "A6": verdict(
            evidence.both_lists_read and listed is not None and listed <= LIST_WAIT_SECONDS,
            f"listed by label after {'no' if listed is None else round(listed, 1)} s; lists by "
            f"id and label both matched exactly: {evidence.both_lists_read}",
            contradicted=created and listed is None,
        ),
        "A8": verdict(False, f"the string form was accepted: {created}; no other form was tried"),
        "A9": _rate(evidence),
    }
    unknown = "unrecognized" in evidence.states
    found["A7"] = verdict(
        False,
        "one run cannot show every status; seen: " + (", ".join(evidence.states) or "none"),
        contradicted=unknown,
    )
    return found


def _storage(evidence: Evidence) -> dict[str, Any]:
    """The quoted total is the instance's total, which is its base price plus its disk."""
    if evidence.quote is None or not evidence.observations:
        return verdict(False, "no quote or no reading")
    raw = evidence.observations[0].raw_status
    base, total, storage = (
        parse_amount_usd(raw.get(name)) for name in ("dph_base", "dph_total", "storage_cost")
    )
    quoted = parse_amount_usd(evidence.quote.hourly_rate_usd)
    if base is None or total is None or not storage or quoted is None:
        return verdict(False, "the instance does not report its base, storage and total price")
    disk = storage * evidence.disk_gb / HOURS_PER_MONTH
    detail = f"quoted {quoted}, total {total}, base {base}, disk about {disk:.6f} USD per hour"
    included = abs(total - base - disk) <= disk * STORAGE_TOLERANCE
    return verdict(included and abs(quoted - total) <= disk * STORAGE_TOLERANCE, detail)


def _rate(evidence: Evidence) -> dict[str, Any]:
    rates = {item.cost.hourly_rate_usd for item in evidence.observations}
    if not rates or None in rates:
        return verdict(False, "the rate could not be read each time")
    seconds = max(item.cost.runtime_seconds or 0 for item in evidence.observations)
    detail = f"{len(evidence.observations)} readings over {seconds} s: {', '.join(sorted(rates))}"
    constant = len(rates) == 1
    return verdict(constant and seconds >= FIXED_RATE_SECONDS, detail, contradicted=not constant)


HARNESS = Harness("vast", "Live verification of the Vast.ai adapter (dry run by default).", assess)

if __name__ == "__main__":
    sys.exit(main(HARNESS))
