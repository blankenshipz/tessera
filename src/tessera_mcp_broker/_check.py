"""The child process of ``validation.run_check``: one check, JSON on stdin and stdout."""

from __future__ import annotations

import sys
from typing import Any

from ._json import canonical_json, strict_loads
from .errors import ArgumentValidationFailed, BrokerError
from .snapshot import ConnectorSnapshot, build_snapshot
from .validation import validate_arguments


def _arguments(request: Any) -> dict[str, Any]:
    schema, arguments = request
    try:
        return {"arguments": validate_arguments(schema, arguments)}
    except ArgumentValidationFailed as error:
        return {"message": error.message, "details": error.details}


def _snapshot(request: Any) -> dict[str, Any]:
    try:
        pinned = request.pop("pinned")
        if pinned is not None:
            pinned = ConnectorSnapshot.from_dict(pinned)
        return {"snapshot": build_snapshot(**request, pinned=pinned).as_dict()}
    except BrokerError as error:
        return {"error": error.as_dict()}


_CHECKS = {"arguments": _arguments, "snapshot": _snapshot}


def main() -> int:
    answer = _CHECKS[sys.argv[1]](strict_loads(sys.stdin.buffer.read()))
    sys.stdout.buffer.write(canonical_json(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
