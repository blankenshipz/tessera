"""Trading market model: runs the tests of ``packages/tessera-trading-marketmodel``.

The tests live with the package and are only collected here, so the default run includes them.
None needs PyTorch; the model's own tests are in ``test_trading_marketmodel_workload.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in (
    "tessera-trading-marketmodel",
    "tessera-trading-panel",
    "tessera-trading-parity",
    "tessera-trading-forecast",
    "tessera-trading-historicaldata",
    "tessera-trading-book",
    "tessera-trading",
):
    _src = str(PACKAGES / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)
# Last on the path: that directory also has a ``conftest``, which must not hide the one here.
_tests = str(PACKAGES / "tessera-trading-marketmodel" / "tests")
if _tests not in sys.path:
    sys.path.append(_tests)

from test_marketmodel_data import *  # noqa: E402, F403
from test_marketmodel_spec import *  # noqa: E402, F403
