"""Tessera's local, authenticated control-plane foundation."""

import sys

if sys.version_info < (3, 11):  # noqa: UP036 - run from source, nothing enforces it
    # Before any import that needs 3.11, so that every entry point says this, not a traceback.
    raise SystemExit("Tessera needs Python 3.11 or newer; install it with a newer Python")

from .api import create_app  # noqa: E402

__all__ = ["create_app"]
