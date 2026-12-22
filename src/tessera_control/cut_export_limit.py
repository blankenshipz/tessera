"""Apply the operator's cut export limit (``TESSERA_MAX_CUT_EXPORT_BYTES``) to the data store.

``ResearchDataStore.cut_files`` compares a cut's size with its module's ``MAX_EXPORT_BYTES`` when
it is called. The limit is one value per process, so the control service sets that attribute once,
when it builds the store and before it serves a request; nothing changes it afterwards, so no lock
or per-call swap is needed. Overriding ``cut_files`` with a copy instead would duplicate the
sealed-window and row checks an export must pass (ADR 0345). At the default nothing is set.
"""

from __future__ import annotations

from typing import Any

from . import research_data_commands
from .input_limits import (
    DEFAULT_MAX_CUT_EXPORT_BYTES,
    ENV_MAX_CUT_EXPORT,
    operator_input_limits,
)
from .research_data_commands import ResearchDataStore
from .store import Conflict

_TOO_LARGE = "cut_too_large"


def install_cut_export_limit(limit: int) -> None:
    """Set the export bound of this process. Fails if the bound it sets no longer exists."""
    if not isinstance(getattr(research_data_commands, "MAX_EXPORT_BYTES", None), int):
        raise RuntimeError("research_data_commands.MAX_EXPORT_BYTES is gone; wire the limit anew.")
    if limit != DEFAULT_MAX_CUT_EXPORT_BYTES:
        research_data_commands.MAX_EXPORT_BYTES = limit


class ConfiguredResearchDataStore(ResearchDataStore):
    """The data store with the operator's export limit, which its refusal then names."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._export_limit = operator_input_limits().max_cut_export_bytes
        install_cut_export_limit(self._export_limit)

    def cut_files(self, principal, request_id: str) -> dict[str, Any]:
        try:
            return super().cut_files(principal, request_id)
        except Conflict as error:
            if self._export_limit == DEFAULT_MAX_CUT_EXPORT_BYTES or not str(error).startswith(
                _TOO_LARGE
            ):
                raise
            raise Conflict(
                f"{_TOO_LARGE}: the cut's files exceed {self._export_limit} bytes "
                f"({ENV_MAX_CUT_EXPORT})"
            ) from None
