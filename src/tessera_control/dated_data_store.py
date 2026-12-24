"""Where the control API keeps dated rows, raw custody and cuts (ADR 0199).

A small internal interface so the platform storage layer (ADR 0245) can
replace the file layout later without touching the API, the kit or admission. Today's
implementation is garage-local files under the operator's ``data_root``: one hash-chained
``DatedRowLog`` and one ``RawCustody`` per connector, and one new directory per cut. Nothing
here writes to SQLite, a remote bucket or the deploy backups' state directory by itself.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

from .connector_kit import INGEST_JOURNAL, RawCustody
from .dated_rows import DatedRowLog
from .segment_store import SegmentStore

_ID = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_CUT_ID = re.compile(r"^dreq_[0-9a-f]{32}$")


class DatedDataStorage(Protocol):
    """The four things the data API needs from storage."""

    def log(self, connector_id: str) -> DatedRowLog: ...

    def custody(self, connector_id: str) -> RawCustody: ...

    def cut_directory(self, cut_id: str) -> Path: ...

    def has_log(self, connector_id: str) -> bool: ...


class LocalDatedDataStorage:
    """Files under ``root``: ``logs/<connector>/rows.jsonl``, ``custody/<connector>/``,
    ``cuts/<cut id>/``, ``segments/<sha256[:2]>/<sha256>``. Ids are checked so no path leaves
    the root."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    @staticmethod
    def _connector(connector_id: str) -> str:
        if not isinstance(connector_id, str) or not _ID.match(connector_id):
            raise ValueError("connector_id must be a dotted lowercase id")
        return connector_id

    def log(self, connector_id: str) -> DatedRowLog:
        return DatedRowLog(self.root / "logs" / self._connector(connector_id) / "rows.jsonl")

    def has_log(self, connector_id: str) -> bool:
        return (self.root / "logs" / self._connector(connector_id) / "rows.jsonl").exists()

    def custody(self, connector_id: str) -> RawCustody:
        return RawCustody(self.root / "custody" / self._connector(connector_id))

    def has_local_custody(self, connector_id: str) -> bool:
        """Whether this machine holds the connector's ingest journal (never asks a remote)."""
        custody = self.root / "custody" / self._connector(connector_id)
        return (custody / INGEST_JOURNAL).is_file()

    def cut_directory(self, cut_id: str) -> Path:
        if not isinstance(cut_id, str) or not _CUT_ID.match(cut_id):
            raise ValueError("cut id must be a data request id")
        return self.root / "cuts" / cut_id

    def segment_store(self) -> SegmentStore:
        """The content-addressed segments of this root's segmented cuts."""
        return SegmentStore(self.root)
