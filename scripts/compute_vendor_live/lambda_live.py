#!/usr/bin/env python3
"""Opt-in live verification of the Lambda Cloud adapter. **Costs money with --run.**

A dry run unless ``--run`` and an exact ``--confirm spend-up-to-Nc`` are both given. Running it
needs the owner's separate go-ahead for Lambda Cloud. See ``_common.py`` for what it does.
The entry in the operator file must allow a caller watchdog and name an SSH key. Lambda Cloud
reports no exit code and no bill, so those two checks are ``unsupported``. None of the nine
recorded assumptions is about it; the receipt still lists them, as unverified.

    lambda_live.py                                     # the plan; no network, no credential
    lambda_live.py --run --confirm spend-up-to-50c --max-cents 50 --config /abs/vendors.json \\
        --state-directory /abs/private --image IMAGE@sha256:DIGEST --gpu-id gpu_1x_a10
"""

from __future__ import annotations

import sys

from _common import Harness, main

HARNESS = Harness("lambda", "Live verification of the Lambda Cloud adapter (dry run by default).")

if __name__ == "__main__":
    sys.exit(main(HARNESS))
