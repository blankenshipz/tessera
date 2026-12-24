"""The run log: a hash-chained, append-only file of every scored run of the screen.

One canonical JSON entry per line, each holding the digest of the one before. It is a sidecar file
owned by this package, not a control-plane table. Reading checks the chain and folds every entry
through the same rules that applied when it was written.

* No scored run is accepted before the pre-registration's digest is recorded, nor one made under
  a different pre-registration.
* Until the first scored run, a new pre-registration replaces the recorded one, and both entries
  stay in the log. After it, a different one is refused.
* Recording the digest that is already in force changes nothing and writes no entry.
* The first scored run fixes the panel and the settings fixed in code. A later run on another
  panel or with other settings is refused.
* Entries hold no wall-clock time.

The chain shows edits, not a missing tail, a file rewritten from the start or a run nobody logged.
To catch the first two, keep the head digest elsewhere and pass it as ``expected_head``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO, Any

from .prereg import Prereg, ShiftBenchRefused, canonical_bytes

RUNLOG_FORMAT = "tessera-trading-shiftbench-runlog-v1"
GENESIS = "0" * 64
DATA_LABEL = "synthetic"
PREREG_RECORDED = "prereg_recorded"
SCORED_RUN = "scored_run"

_ENTRY = {"format", "seq", "prev", "kind", "body", "digest"}
_BODY = {
    PREREG_RECORDED: {"data_label", "prereg_digest"},
    SCORED_RUN: {
        "data_label",
        "run_id",
        "prereg_digest",
        "panel_digest",
        "settings_digest",
        "result_digest",
    },
}
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _entry_digest(entry: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(entry)).hexdigest()


class _State:
    """The entries read so far and what the rules make of them."""

    def __init__(self) -> None:
        self.digests: list[str] = []
        self.prereg_digest: str | None = None
        self.panel_digest: str | None = None
        self.settings_digest: str | None = None
        self.runs: list[dict[str, str]] = []

    @property
    def head(self) -> str:
        return self.digests[-1] if self.digests else GENESIS

    def load(self, raw: bytes) -> None:
        """Check one stored line against the chain, then against the rules."""
        number = len(self.digests)
        try:
            entry = json.loads(raw)
            canonical = canonical_bytes(entry) == raw
        except (ValueError, RecursionError):
            canonical = False
        if not canonical:
            raise ShiftBenchRefused("runlog_chain_broken", f"entry {number} is not canonical JSON")
        if not isinstance(entry, dict) or set(entry) != _ENTRY or entry["format"] != RUNLOG_FORMAT:
            raise ShiftBenchRefused("runlog_invalid", f"entry {number} is not a {RUNLOG_FORMAT}")
        claimed = entry.pop("digest")
        if _entry_digest(entry) != claimed:
            raise ShiftBenchRefused("runlog_chain_broken", f"entry {number} was changed")
        if type(entry["seq"]) is not int or entry["seq"] != number or entry["prev"] != self.head:
            raise ShiftBenchRefused(
                "runlog_chain_broken", f"entry {number} does not follow the last"
            )
        self.fold(entry["kind"], entry["body"])
        self.digests.append(claimed)

    def append(self, kind: str, body: dict[str, str]) -> bytes:
        """Apply a new entry and return its line."""
        self.fold(kind, body)
        entry = {
            "format": RUNLOG_FORMAT,
            "seq": len(self.digests),
            "prev": self.head,
            "kind": kind,
            "body": body,
        }
        entry["digest"] = _entry_digest(entry)
        self.digests.append(entry["digest"])
        return canonical_bytes(entry) + b"\n"

    def fold(self, kind: Any, body: Any) -> None:
        """The rules every entry obeys, on write and on read."""
        if not isinstance(kind, str) or kind not in _BODY:
            raise ShiftBenchRefused("runlog_invalid", f"unknown entry kind {kind!r}")
        if not isinstance(body, dict) or set(body) != _BODY[kind]:
            raise ShiftBenchRefused("runlog_invalid", f"{kind} has the wrong fields")
        if body["data_label"] != DATA_LABEL:
            raise ShiftBenchRefused("runlog_invalid", f"data_label must be {DATA_LABEL}")
        for name, value in body.items():
            if name.endswith("_digest") and not (
                isinstance(value, str) and _HEX64.fullmatch(value)
            ):
                raise ShiftBenchRefused("runlog_invalid", f"{name} must be a SHA-256 hex digest")
        if kind == PREREG_RECORDED:
            if self.runs and body["prereg_digest"] != self.prereg_digest:
                raise ShiftBenchRefused(
                    "runlog_prereg_mismatch",
                    "the pre-registration cannot change after the first scored run",
                )
            self.prereg_digest = body["prereg_digest"]
            return
        self.check_run(body["prereg_digest"], body["panel_digest"], body["settings_digest"])
        if body["run_id"] != self.next_run_id:
            raise ShiftBenchRefused("runlog_invalid", "run ids must count up")
        self.panel_digest = body["panel_digest"]
        self.settings_digest = body["settings_digest"]
        self.runs.append(dict(body))

    @property
    def next_run_id(self) -> str:
        return f"run-{len(self.runs) + 1}"

    def check_run(self, prereg_digest: str, panel_digest: str, settings_digest: str) -> None:
        if self.prereg_digest is None:
            raise ShiftBenchRefused(
                "runlog_prereg_not_recorded", "record the pre-registration before any scored run"
            )
        if prereg_digest != self.prereg_digest:
            raise ShiftBenchRefused(
                "runlog_prereg_mismatch", "the run's pre-registration is not the recorded one"
            )
        if self.panel_digest is not None and panel_digest != self.panel_digest:
            raise ShiftBenchRefused(
                "runlog_panel_changed", "the first scored run fixed a different panel"
            )
        if self.settings_digest is not None and settings_digest != self.settings_digest:
            raise ShiftBenchRefused(
                "runlog_settings_changed", "the first scored run fixed different settings"
            )


_MakeEntry = Callable[[_State], tuple[str, dict[str, str]] | None]


class RunLog:
    """Use :meth:`create` or :meth:`open`. Every append re-reads and verifies the file under an
    exclusive lock, and is on disk before the call returns."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._state = _State()

    @classmethod
    def create(cls, path: str | os.PathLike[str]) -> RunLog:
        """A new, empty log. An existing file is never replaced."""
        try:
            with open(path, "xb"):
                pass
        except FileExistsError:
            raise ShiftBenchRefused("runlog_exists", "a run log is never overwritten") from None
        return cls(Path(path))

    @classmethod
    def open(cls, path: str | os.PathLike[str], *, expected_head: str | None = None) -> RunLog:
        """Read and verify an existing log."""
        log = cls(Path(path))
        log.verify(expected_head)
        return log

    def verify(self, expected_head: str | None = None) -> dict[str, Any]:
        """Re-read the file, check the chain and the rules, and return :meth:`summary`."""
        try:
            with self.path.open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_SH)
                state = self._read(handle)
        except OSError as error:
            raise ShiftBenchRefused("runlog_unreadable", type(error).__name__) from None
        if expected_head is not None and state.head != expected_head:
            raise ShiftBenchRefused("runlog_head_mismatch", "the head is not the expected one")
        self._state = state
        return self.summary()

    def _read(self, handle: IO[bytes]) -> _State:
        state = _State()
        *lines, tail = handle.read().split(b"\n")
        for raw in lines:
            state.load(raw)
        if tail:
            raise ShiftBenchRefused("runlog_torn", f"entry {len(lines)}, the last, is cut off")
        known = self._state.digests
        if state.digests[: len(known)] != known:
            raise ShiftBenchRefused("runlog_changed", "entries already read are gone or replaced")
        return state

    # -- reading: the log as of the last read or append ----------------------------------------

    @property
    def head(self) -> str:
        return self._state.head

    @property
    def entry_digests(self) -> tuple[str, ...]:
        """Every head the log has had, oldest first."""
        return tuple(self._state.digests)

    @property
    def prereg_digest(self) -> str | None:
        return self._state.prereg_digest

    @property
    def panel_digest(self) -> str | None:
        """None until the first scored run fixes it."""
        return self._state.panel_digest

    @property
    def settings_digest(self) -> str | None:
        """None until the first scored run fixes it."""
        return self._state.settings_digest

    @property
    def runs(self) -> tuple[dict[str, str], ...]:
        return tuple(dict(run) for run in self._state.runs)

    def summary(self) -> dict[str, Any]:
        return {
            "data_label": DATA_LABEL,
            "head": self.head,
            "entries": len(self._state.digests),
            "prereg_digest": self.prereg_digest,
            "panel_digest": self.panel_digest,
            "settings_digest": self.settings_digest,
            "scored_runs": len(self._state.runs),
        }

    def check_run(self, prereg: Prereg, *, panel_digest: str, settings_digest: str) -> None:
        """Refuse now what :meth:`record_run` would refuse later. Call it before scoring."""
        self.verify()
        self._state.check_run(prereg.digest, panel_digest, settings_digest)

    # -- writing -------------------------------------------------------------------------------

    def record_prereg(self, prereg: Prereg) -> str:
        """Record the pre-registration's digest and return it."""
        digest = prereg.digest

        def entry(state: _State) -> tuple[str, dict[str, str]] | None:
            if state.prereg_digest == digest:
                return None
            return PREREG_RECORDED, {"data_label": DATA_LABEL, "prereg_digest": digest}

        self._append(entry)
        return digest

    def record_run(
        self, prereg: Prereg, *, panel_digest: str, settings_digest: str, result_digest: str
    ) -> str:
        """Record a scored run and return its id. ``panel_digest`` must cover everything the
        screen is scored on, all arms and shifts, and ``settings_digest`` every constant fixed in
        code, because neither can change afterwards."""

        def entry(state: _State) -> tuple[str, dict[str, str]]:
            return SCORED_RUN, {
                "data_label": DATA_LABEL,
                "run_id": state.next_run_id,
                "prereg_digest": prereg.digest,
                "panel_digest": panel_digest,
                "settings_digest": settings_digest,
                "result_digest": result_digest,
            }

        self._append(entry)
        return self._state.runs[-1]["run_id"]

    def _append(self, make_entry: _MakeEntry) -> None:
        try:
            with self.path.open("r+b") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                state = self._read(handle)
                entry = make_entry(state)
                if entry is not None:
                    line = state.append(*entry)
                    handle.seek(0, os.SEEK_END)
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
        except OSError as error:
            raise ShiftBenchRefused("runlog_write_failed", type(error).__name__) from None
        self._state = state
