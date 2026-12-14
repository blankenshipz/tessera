"""Operator provider config freshness: a launch never uses a config the files no longer match.

``tessera serve`` reads the operator's provider files once, at start. A change applies at
the next start (ADR 0081). Until then the process holds the old values, so a launch could
send work, and the data it carries, to a destination the file no longer names (ADR 0047).
At start the served files are fingerprinted; a launch is refused, fail closed, when any of
them changed, was removed or can no longer be read. The operator also keeps a second copy of
the Salad profiles for the executor (the file its config names). The two can diverge, so
when ``--salad-executor-config`` names it, a launch also compares the profile it is about to
use with the executor file's current entry of the same name and refuses on any difference.
Nothing is re-read or re-registered mid-process, so a run already started is untouched.

A stale config holds a launch rather than failing it (``launch_check``, ADR 0304): a recorded
file that was edited, removed or can no longer be read holds the stage under
``operator_config_stale`` until the files match the config the process read again (the edit is
undone or the file is readable again, or a restart reads the fresh config). Nothing is sent
while it holds, so it stays fail closed; a file its own loader now refuses is named ``invalid``
on the hold (a restart would refuse it too). Nothing is re-read or swapped in mid-process. An
executor profile that differs while control's own files are fresh stays refused
(``operator_profile_mismatch``). The first detection of each stale state is logged once with
the changed file paths (never contents).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

STALE_CODE = "operator_config_stale"
MISMATCH_CODE = "operator_profile_mismatch"
_UNREADABLE = "unreadable"
_RECORDED: dict[str, str] = {}
_EXECUTOR: dict[str, str] = {}
# Path -> a loader that raises when the file's current bytes are not a valid document.
_VALIDATORS: dict[str, Callable[[Path], object]] = {}
# Stale states already logged: (config read, the changed paths with their current digests).
_LOGGED: set[tuple[str, tuple[tuple[str, str], ...]]] = set()

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LaunchProblem:
    """Why a launch may not go on now. ``hold``: wait (nothing failed, nothing consumed) and
    check again next pass; otherwise the stage is refused with ``code``. ``files`` names the
    files involved (names only, never contents)."""

    code: str
    hold: bool
    files: tuple[str, ...] = ()
    invalid: tuple[str, ...] = ()


def _digest(path: str) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return _UNREADABLE


def record(
    paths: Iterable[Path | str | None],
    executor_config: Path | str | None = None,
    *,
    validators: Mapping[Path | str, Callable[[Path], object]] | None = None,
) -> None:
    """Fingerprint the operator files the process was started with (replaces any earlier set).

    ``executor_config`` is the executor's config file; the profiles file it names is the
    second copy of the Salad profiles that a launch is compared with. ``validators`` maps a
    recorded path to its loader: any changed file holds the launch, and one the loader refuses
    is also named in the hold's ``invalid`` list."""
    clear()
    for path in paths:
        if path is not None:
            _RECORDED[str(path)] = _digest(str(path))
    if executor_config is not None:
        _RECORDED[str(executor_config)] = _digest(str(executor_config))
        _EXECUTOR["config"] = str(executor_config)
    for path, validator in (validators or {}).items():
        if path is not None and str(path) in _RECORDED:
            _VALIDATORS[str(path)] = validator


def clear() -> None:
    _RECORDED.clear()
    _EXECUTOR.clear()
    _VALIDATORS.clear()
    _LOGGED.clear()


def generation() -> str:
    """A short fingerprint of the config this process read (stable across restarts on the
    same files; a restart on edited files gives a new one)."""
    joined = "\n".join(f"{path}={digest}" for path, digest in sorted(_RECORDED.items()))
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _stale_problem() -> LaunchProblem | None:
    """Hold for any recorded file that changed, was removed or cannot be read. A changed file
    its own loader refuses is also named in ``invalid`` (still a hold: nothing is sent)."""
    held: list[str] = []
    invalid: list[str] = []
    changed: list[tuple[str, str]] = []
    for path, digest in sorted(_RECORDED.items()):
        now = _digest(path)
        if now == digest:
            continue
        changed.append((path, now))
        name = Path(path).name
        held.append(name)
        validator = _VALIDATORS.get(path)
        if now == _UNREADABLE or validator is None:
            continue
        try:
            validator(Path(path))
        except Exception:  # noqa: BLE001 - present but refused by its loader: named invalid
            if _digest(path) != _UNREADABLE:
                invalid.append(name)
    if not held:
        return None
    _log_once(changed)
    return LaunchProblem(STALE_CODE, True, tuple(held), tuple(invalid))


def _log_once(changed: list[tuple[str, str]]) -> None:
    """One warning the first time each stale state is seen: the changed paths, no contents."""
    key = (generation(), tuple(changed))
    if key in _LOGGED:
        return
    _LOGGED.add(key)
    logger.warning(
        "operator config stale: %s changed since tessera serve started; Salad launches are "
        "held until the files match again or tessera serve restarts",
        ", ".join(path for path, _now in changed),
    )


def _unreadable(path: Path | str) -> bool:
    try:
        with open(path, "rb") as handle:
            handle.read(1)
    except OSError:
        return True
    return False


def stale_files() -> list[str]:
    """Recorded files whose bytes differ now (file names only, never contents)."""
    return sorted(Path(path).name for path, digest in _RECORDED.items() if _digest(path) != digest)


RESTART_REMEDY = (
    "restart control (tessera serve) to apply the changed file(s), or undo the change; "
    "held stages then go on by themselves"
)
FIX_FIRST_REMEDY = (
    "fix or restore the named file(s) first{reasons}. Then restart control "
    "(tessera serve) or undo the change; held stages then go on by themselves"
)


def fix_first_reasons(restart_files: Iterable[str], launch_files: Iterable[str]) -> str:
    """The "why" clauses of the fix-first remedy, from file names only. A file ``tessera serve``
    loads at start (trust, provider, profile) would stop a restart; the executor config is read
    by the executor, not at start, so only launches cannot proceed on it."""
    parts = []
    restart = ", ".join(restart_files)
    launch = ", ".join(launch_files)
    if restart:
        parts.append(f"a restart now would fail ({restart})")
    if launch:
        parts.append(f"launches cannot proceed on it ({launch})")
    return "; " + "; ".join(parts) if parts else ""


def _fix_first_files() -> list[str]:
    """Stale recorded files that cannot be used as they are: removed, unreadable, or refused by
    their own loader (file names only). Runs only while stale, calls the validators directly (no
    log line, unlike ``_stale_problem``) and keeps no error text, which could quote contents. A
    readable file with no recorded validator counts as loadable."""
    names: list[str] = []
    for path, digest in sorted(_RECORDED.items()):
        now = _digest(path)
        if now == digest:
            continue
        if now == _UNREADABLE:
            names.append(Path(path).name)
            continue
        validator = _VALIDATORS.get(path)
        if validator is None:
            continue
        try:
            validator(Path(path))
        except Exception:  # noqa: BLE001 - refused by its loader: a restart would refuse it too
            names.append(Path(path).name)
    return sorted(names)


def health() -> dict[str, object]:
    """ADR 0312: the operator-health view of this process's config freshness.

    ``not_recorded`` when this process recorded no operator files (not ``tessera serve``, or
    no provider files); ``stale`` while any recorded file differs, so every Salad launch is
    held (ADR 0304); otherwise ``fresh``. While stale, ``fix_first_files`` names the changed
    files that were removed, are unreadable or invalid; when any is named the remedy is to fix
    or restore them first, and only when none is named is it to restart control. For the files
    ``tessera serve`` loads at start a restart would fail; ``launch_only_files`` (a subset: the
    executor config, which serve does not load) only stops launches. File names only, never
    paths or contents."""
    if not _RECORDED:
        return {"status": "not_recorded", "stale_files": []}
    files = stale_files()
    if not files:
        return {"status": "fresh", "stale_files": []}
    fix_first = _fix_first_files()
    executor = _EXECUTOR.get("config")
    launch_only = [n for n in fix_first if executor is not None and n == Path(executor).name]
    restart = [n for n in fix_first if n not in launch_only]
    remedy = (
        FIX_FIRST_REMEDY.format(reasons=fix_first_reasons(restart, launch_only))
        if fix_first
        else RESTART_REMEDY
    )
    return {
        "status": "stale",
        "stale_files": files,
        "fix_first_files": fix_first,
        "launch_only_files": launch_only,
        "remedy": remedy,
    }


def refuse_if_stale() -> None:
    """Raise ValueError(STALE_CODE) when the running config no longer matches its files."""
    if stale_files():
        raise ValueError(STALE_CODE)


def executor_profile_problem(name: str, profile: object) -> str | None:
    found = _executor_problem(name, profile)
    return None if found is None else found.code


def _executor_problem(name: str, profile: object) -> LaunchProblem | None:
    """MISMATCH_CODE unless the executor's profiles file holds the identical profile.

    Only active when an executor config was recorded. An unreadable config or profiles file,
    a missing entry or any differing field (country, destinations, custody host, limits)
    is a mismatch: the executor would place a different selection than control derived."""
    config = _EXECUTOR.get("config")
    if config is None:
        return None
    profiles_file: str | None = None
    try:
        from .deploy_state import _config_names
        from .salad_campaign_profiles import load_profiles

        profiles_file, _names = _config_names(Path(config))
        theirs = load_profiles(profiles_file).get(name)
        same = theirs is not None and theirs.model_dump(mode="json") == profile.model_dump(  # type: ignore[attr-defined]
            mode="json"
        )
    except Exception:  # noqa: BLE001 - anything unreadable holds; anything invalid refuses
        for path in (config, profiles_file):
            if path is not None and _unreadable(path):
                # The executor's copy cannot be read now: held until it can, never failed.
                return LaunchProblem(STALE_CODE, True, (Path(path).name,))
        return LaunchProblem(MISMATCH_CODE, False)
    return None if same else LaunchProblem(MISMATCH_CODE, False)


def launch_check(name: str, profile: object | None) -> LaunchProblem | None:
    """Why a launch of profile ``name`` may not go on now (a hold or a refusal), or None
    when the config is fresh. A stale control config always holds (a restart may resolve an
    executor difference too); only a differing executor profile on fresh files refuses."""
    stale = _stale_problem()
    if stale is not None:
        return stale
    return None if profile is None else _executor_problem(name, profile)


def launch_problem(name: str, profile: object | None) -> str | None:
    """The code for a launch of profile ``name`` that may not go on, or None when fresh."""
    found = launch_check(name, profile)
    return None if found is None else found.code
