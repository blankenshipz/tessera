"""Whether a host-side reader that trusts only certain owners accepts a file.

The agent host reads its manifest, profiles and policies only from regular files that a trusted
operator (root by default) owns, in a directory such an operator owns, and that nobody else can
write. ``deploy-upgrade`` writes one of those files, so both ask here."""

from __future__ import annotations

import os
import stat
from collections.abc import Collection
from pathlib import Path

UNREADABLE = "unreadable"
NOT_REGULAR = "not_a_regular_file"
OWNER = "owner_untrusted"
WRITABLE = "writable_by_others"
DIRECTORY_OWNER = "directory_owner_untrusted"
DIRECTORY_WRITABLE = "directory_writable_by_others"
# What the agent host prints for its platform manifest, spelled out so that a search finds it.
PLATFORM_MANIFEST_CODES = {
    UNREADABLE: "platform_manifest_unreadable",
    NOT_REGULAR: "platform_manifest_not_a_regular_file",
    OWNER: "platform_manifest_owner_untrusted",
    WRITABLE: "platform_manifest_writable_by_others",
    DIRECTORY_OWNER: "platform_manifest_directory_owner_untrusted",
    DIRECTORY_WRITABLE: "platform_manifest_directory_writable_by_others",
}
# What group and others may not have.
OTHERS_WRITE = 0o022


def refusal_code(what: str, problem: str) -> str:
    """The code to print for ``problem`` with a file such as the ``agent profile``."""
    if what == "platform manifest":
        return PLATFORM_MANIFEST_CODES[problem]
    return f"{what.replace(' ', '_')}_{problem}"


def trust_problem(path: Path, trusted: Collection[int]) -> str | None:
    """Why the file is not accepted, as a code that names no path; None when it is."""
    try:
        parent, info = os.stat(path.parent), os.lstat(path)
    except OSError:
        return UNREADABLE
    if not stat.S_ISREG(info.st_mode):
        return NOT_REGULAR
    if parent.st_uid not in trusted:
        return DIRECTORY_OWNER
    if parent.st_mode & OTHERS_WRITE:
        return DIRECTORY_WRITABLE
    if info.st_uid not in trusted:
        return OWNER
    return WRITABLE if info.st_mode & OTHERS_WRITE else None
