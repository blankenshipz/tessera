"""Stage entrypoint of one strategy run: a data cut and a spec in, the returns files out.

It calls :func:`tessera_trading_strategy.runner.run_strategy` on ``/inputs`` and ``/outputs`` and
prints the digest of every returns file. A refusal prints ``code: detail`` on stderr and exits 2.
See README.md for both directories.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

# In the image the packages sit beside this file, and ``python3 -I`` ignores PYTHONPATH.
_LIB = Path(__file__).resolve().parent
if (_LIB / "tessera_trading_strategy").is_dir():
    sys.path.insert(0, str(_LIB))

from tessera_trading_strategy.runner import SPEC_FILE, run_strategy  # noqa: E402


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trading-strategy", description=__doc__.split("\n")[0])
    parser.add_argument("--inputs", type=Path, default=Path("/inputs"), help="default: /inputs")
    parser.add_argument("--outputs", type=Path, default=Path("/outputs"), help="default: /outputs")
    parser.add_argument("--spec", type=Path, help=f"default: {SPEC_FILE} in the inputs")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        done = run_strategy(
            arguments.spec or arguments.inputs / SPEC_FILE, arguments.inputs, arguments.outputs
        )
    except Exception as error:
        # The joined packages have their own refusal types; each has a code and a detail.
        code = "io_error" if isinstance(error, OSError) else getattr(error, "code", None)
        if not isinstance(code, str):
            raise  # a defect, not a refusal: keep the traceback
        print(f"{code}: {getattr(error, 'detail', error)}", file=sys.stderr)
        return 2
    summary = {
        "decision_sessions": [done.decisions[0], done.decisions[-1]],
        "periods": len(done.book.periods),
        "outputs": done.digests,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
