import sys
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[2]
for name in (
    "tessera-robotics-surfaces",
    "tessera-robotics-rl",
    "tessera-robotics-eval",
    "tessera-robotics-datasets",
    "tessera-robotics",
):
    sys.path.insert(0, str(PACKAGES / name / "src"))
