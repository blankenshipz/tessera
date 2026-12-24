import sys
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[2]
for name in (
    "tessera-trading-marketmodel",
    "tessera-trading-panel",
    "tessera-trading-parity",
    "tessera-trading-forecast",
    "tessera-trading-historicaldata",
    "tessera-trading-book",
    "tessera-trading",
):
    sys.path.insert(0, str(PACKAGES / name / "src"))
sys.path.insert(0, str(PACKAGES.parent / "src"))  # tessera_stats ships with tessera-control
