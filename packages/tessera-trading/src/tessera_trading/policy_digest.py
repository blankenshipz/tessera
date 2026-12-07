"""Print a delisting policy file's canonical digest, for pasting into a plan (change 4).

    python -m tessera_trading.policy_digest POLICY.json
    python -m tessera_trading.policy_digest --example > example-policy.json

The file must be a canonical ``PriceOnlyDelistingPolicy`` (see ``tessera_trading.delisting``);
non-canonical bytes are refused because the gate stage's input digest must equal the pin.
``--example`` writes an obviously fake EXAMPLE policy; never pin it in a real plan.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tessera_trading.delisting import (
    PriceOnlyDelistingPolicy,
    delisting_pin_problem,
    load_price_only_policy,
)

EXAMPLE_POLICY = PriceOnlyDelistingPolicy(
    policy_id="example-policy",
    description="EXAMPLE only: placeholder values, not a research choice.",
    disappearance_return=-0.5,
    missing_sessions=10,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tessera_trading.policy_digest")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("path", nargs="?", type=Path, help="canonical policy JSON file")
    group.add_argument("--example", action="store_true", help="print an EXAMPLE policy file")
    args = parser.parse_args(argv)
    if args.example:
        sys.stdout.buffer.write(EXAMPLE_POLICY.canonical_bytes())
        return 0
    try:
        policy = load_price_only_policy(args.path.read_bytes())
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 2
    problem = delisting_pin_problem({"delisting_policy_ref": {"policy_digest": policy.digest}})
    if problem is not None:
        print(problem, file=sys.stderr)
        return 2
    if policy.policy_id == EXAMPLE_POLICY.policy_id:
        print("warning: this is the EXAMPLE policy id; do not pin it", file=sys.stderr)
    print(policy.digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
