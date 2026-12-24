import sys
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[2]
for name in (
    "tessera-trading-marketstate",
    "tessera-trading-shiftbench",
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
):
    sys.path.insert(0, str(PACKAGES / name / "src"))
sys.path.insert(0, str(PACKAGES.parent / "src"))  # tessera_stats ships with tessera-control
