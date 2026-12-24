#!/usr/bin/env python3
"""Opt-in live verification of the RunPod adapter. **Costs money with --run.**

A dry run unless ``--run`` and an exact ``--confirm spend-up-to-Nc`` are both given. Running it
needs the owner's separate go-ahead for RunPod. See ``_common.py`` for what it does.

    runpod_live.py                                    # the plan; no network, no credential
    runpod_live.py --run --confirm spend-up-to-10c --max-cents 10 --config /abs/vendors.json \\
        --state-directory /abs/private --image IMAGE@sha256:DIGEST --gpu-id "NVIDIA RTX A4000"

RunPod's bill lags. ``--billing-wait-seconds 14400`` keeps reading it after the pods are gone.
"""

from __future__ import annotations

import sys
from typing import Any

from _common import Evidence, Harness, main, verdict

COMPLETE_AFTER_SECONDS = 7200
COMPARED_AFTER_SECONDS = 3600


def assess(evidence: Evidence) -> dict[str, dict[str, Any]]:
    quote = evidence.quote
    found = {}
    if quote is not None:
        priced = quote.storage_cents is not None
        found["A1"] = verdict(priced, f"the quote's disk part is {quote.storage_cents} cents")
    states = [item.vendor_state for item in evidence.observations]
    found["A2"] = verdict(
        False,
        "needs a pod still provisioning at its deadline and its later bill; states seen: "
        + (", ".join(dict.fromkeys(states)) or "none"),
    )
    found["A3"] = _billing(evidence)
    return found


def _billing(evidence: Evidence) -> dict[str, Any]:
    """The amount read two hours after the end must still be the amount an hour later."""
    amounts = [(age, cost.billed_cents) for age, cost in evidence.billing if cost.billed_cents]
    early = [item for item in amounts if item[0] >= COMPLETE_AFTER_SECONDS]
    if not early or amounts[-1][0] - early[0][0] < COMPARED_AFTER_SECONDS:
        return verdict(False, f"{len(amounts)} billed readings; three hours of them are needed")
    same = early[0][1] == amounts[-1][1]
    return verdict(
        same,
        f"{early[0][1]} cents after {early[0][0]} s, {amounts[-1][1]} after {amounts[-1][0]} s",
        contradicted=not same,
    )


HARNESS = Harness("runpod", "Live verification of the RunPod adapter (dry run by default).", assess)

if __name__ == "__main__":
    sys.exit(main(HARNESS))
