"""Test against this checkout's sources, whether or not the packages are installed."""

import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
FAMILY = [PACKAGE.parent / f"tessera-materials{part}" for part in ("", "-structures")]
SAMPLES = [PACKAGE.parent / f"tessera-materials-{part}" for part in ("cascades", "lab")]
for source in (
    PACKAGE.parents[1] / "src",
    *(package / "src" for package in (*FAMILY, *SAMPLES, PACKAGE)),
    # The sibling packages' synthetic samples, so records here come from the code that makes them.
    *(package / "tests" for package in SAMPLES),
):
    if source.is_dir():
        sys.path.insert(0, str(source))


@pytest.fixture
def instance(tmp_path, monkeypatch):
    from surface_samples import Instance

    return Instance(tmp_path, monkeypatch)
