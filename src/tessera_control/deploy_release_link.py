"""The release symlink ``tessera deploy-upgrade`` switches before it restarts a service.

A service that imports or reads static files through the link does so once, at its start. The
link must therefore point at the new release before the restart, or the service keeps serving
the previous release until it is restarted again.
"""

from __future__ import annotations

import contextlib
import os
import secrets
from pathlib import Path
from typing import Any

from .backup_staging import _fsync_directory


class ReleaseLinkError(ValueError):
    """The link cannot be used; the message names no path."""


def check(release_link: Any) -> None:
    """Raise :class:`ReleaseLinkError` unless the link can be switched. Changes nothing."""
    link, target = Path(release_link.link), Path(release_link.target)
    if target.is_symlink() or not target.is_dir():
        raise ReleaseLinkError("the release link's target is not an existing directory")
    if not link.parent.is_dir():
        raise ReleaseLinkError("the release link's parent directory does not exist")
    if os.path.lexists(link) and not link.is_symlink():
        raise ReleaseLinkError("the release link is a file or directory, not a symlink")
    if not points_at_target(release_link) and not os.access(link.parent, os.W_OK | os.X_OK):
        raise ReleaseLinkError("the release link's parent directory is not writable")


def current_target(release_link: Any) -> str | None:
    """What the link holds now, as stored; None when it is absent or not a symlink."""
    try:
        return os.readlink(release_link.link)
    except OSError:
        return None


def points_at_target(release_link: Any) -> bool:
    return current_target(release_link) is not None and os.path.realpath(
        release_link.link
    ) == os.path.realpath(release_link.target)


def switch(release_link: Any) -> bool:
    """Atomically point the link at the target; False when it already pointed there."""
    check(release_link)
    link = Path(release_link.link)
    changed = not points_at_target(release_link)
    if changed:
        temporary = link.with_name(f".{link.name}.{secrets.token_hex(8)}.tmp")
        try:
            os.symlink(release_link.target, temporary, target_is_directory=True)
            os.replace(temporary, link)
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
    # Also when unchanged: an earlier run may have failed between the rename and this sync.
    _fsync_directory(link.parent)
    if not points_at_target(release_link):
        raise ReleaseLinkError("the release link does not point at the target after the switch")
    return changed


__all__ = ["ReleaseLinkError", "check", "current_target", "points_at_target", "switch"]
