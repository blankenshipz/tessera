import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for name in (
    "tessera-trading-historicaldata",
    "tessera-connector-edgar",
    "tessera-trading-panel",
    "tessera-trading-descriptors",
):
    sys.path.insert(0, str(ROOT / "packages" / name / "src"))
sys.path.insert(0, str(ROOT / "src"))
