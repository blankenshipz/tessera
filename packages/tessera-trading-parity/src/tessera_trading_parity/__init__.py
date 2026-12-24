"""R1 training/serving parity check for the Tessera Trading module.

Checks that a model gives the same forecast in training mode (one batch over the whole history)
and in day-by-day serving mode. Synthetic panels only; places no orders. ``spec`` holds the
digest-pinned tolerances a check is judged against, ``record`` the parity record and the hook that
blocks without a passing one, and ``cli`` the ``tessera trading parity`` verbs.
"""

from __future__ import annotations

from .record import (
    ParityRecord,
    build_record,
    code_path_digest,
    create_history,
    require_parity_pass,
    run_and_record,
)
from .spec import (
    ParityRefused,
    ParitySpec,
    canonical_bytes,
    dump_pinned_spec,
    load_pinned_spec,
    load_spec,
    spec_digest,
    write_spec,
)

__all__ = [
    "ParityRecord",
    "ParityRefused",
    "ParitySpec",
    "build_record",
    "canonical_bytes",
    "code_path_digest",
    "create_history",
    "dump_pinned_spec",
    "load_pinned_spec",
    "load_spec",
    "require_parity_pass",
    "run_and_record",
    "spec_digest",
    "write_spec",
]
