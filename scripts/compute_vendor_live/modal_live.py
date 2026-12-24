#!/usr/bin/env python3
"""Opt-in live verification of the Modal adapter. **Costs money with --run.**

A dry run unless ``--run`` and an exact ``--confirm spend-up-to-Nc`` are both given. Running it
needs the owner's separate go-ahead for Modal. See ``_common.py`` for what it does.
The optional ``modal`` package must be installed. None of the nine recorded assumptions is about
Modal; the receipt still lists them, as unverified.

    modal_live.py                                     # the plan; no network, no credential
    modal_live.py --run --confirm spend-up-to-40c --max-cents 40 --config /abs/vendors.json \\
        --state-directory /abs/private --image IMAGE@sha256:DIGEST --gpu-id T4
"""

from __future__ import annotations

import sys

from _common import Harness, main

HARNESS = Harness("modal", "Live verification of the Modal adapter (dry run by default).")

if __name__ == "__main__":
    sys.exit(main(HARNESS))
