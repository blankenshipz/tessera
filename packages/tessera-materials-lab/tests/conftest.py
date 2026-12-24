"""Test against this checkout's sources, whether or not the packages are installed."""

import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
for source in (
    PACKAGE.parents[1] / "src",
    PACKAGE.parent / "tessera-materials" / "src",
    PACKAGE.parent / "tessera-materials-structures" / "src",
    PACKAGE / "src",
):
    if source.is_dir():
        sys.path.insert(0, str(source))
