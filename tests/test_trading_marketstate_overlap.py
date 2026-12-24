"""Trading market state: runs the overlap tests of ``packages/tessera-trading-marketstate``.

The tests live with the package and are only collected here, so the default run includes them.
"""

from __future__ import annotations

import sys
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in (
    "tessera-trading-marketstate",
    "tessera-trading-shiftbench",
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
):
    _src = str(PACKAGES / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)
# Last on the path: that directory also has a ``conftest``, which must not hide the one here.
_tests = str(PACKAGES / "tessera-trading-marketstate" / "tests")
if _tests not in sys.path:
    sys.path.append(_tests)

from test_marketstate_overlap import *  # noqa: E402, F403
