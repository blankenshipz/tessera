"""Whether a service venv really holds the release that was just installed into it.

The distribution version is a constant, so reading it back cannot tell a stale install from a
fresh one. This compares the sha256 of every installed ``tessera_*`` package file with the same
file in the install source, a checkout (``src/`` or flat layout) or a built wheel.

Rules:

* A source path that does not exist is not checked (``None``): there is nothing to compare with,
  and pip itself fails on a missing source before this runs.
* A source that exists but cannot be read as a checkout or a wheel is ``source_unreadable``: the
  install is not claimed to be verified.
* Anything else that is not proven equal is ``content_mismatch``: a changed, missing or extra
  file, a package that is not in the venv, a symlink, an unreadable installed file.
* From a checkout only the Python files of real packages must be installed, because the build
  decides which data files ship; a data file that is installed must still match. A wheel lists
  exactly what ships, so all of it must be installed.
* The core comparison covers only the top-level packages the source has. An optional workspace
  package (``packages/*``: a connector, a Trading package) is its own distribution and is compared
  by ``package_error`` with its own directory, under the same rules.

Bytecode and hidden files are ignored, symlinks inside a tree are never followed, and reads are
bounded. No subprocess is started.

``clean_source`` gives pip a private temporary copy of a checkout to build in. pip builds a
directory in place and leaves ``build/`` behind; it is not tracked, so it outlives a switch to the
next release, and setuptools would pack its modules (deleted since) into the install.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import tomllib
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

CONTENT_MISMATCH = "content_mismatch"
SOURCE_UNREADABLE = "source_unreadable"
SOURCE_COPY_FAILED = "source_copy_failed"

MAX_FILES = 20_000
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_CONFIG_BYTES = 65536
MAX_COPY_ENTRIES = 100_000
MAX_COPY_BYTES = 2 * 1024 * 1024 * 1024
_COPY_CHUNK_BYTES = 1024 * 1024
# Untracked output and local data, relative to the checkout. ``build`` is left out only here: a
# directory of that name deeper in the tree can be source.
_NOT_COPIED_PATHS = frozenset({"build", "dist", "experiments", "desktop/out", "desktop/release"})
_NOT_COPIED_NAMES = frozenset({"__pycache__", "node_modules"})
_CORE_PACKAGE = "tessera_control"
_PACKAGE = re.compile(r"^tessera_[A-Za-z0-9_]+$")
# A package directory, or pip's record of a distribution, in site-packages.
_INSTALLED = re.compile(r"^(?:__editable__\.)?tessera_[A-Za-z0-9_]+(?:-[^/]*)?(?:\.pth)?$")
_CONFIG_VERSION = re.compile(r"^version(?:_info)?\s*=\s*(\d+)\.(\d+)", re.MULTILINE)


class _Unreadable(Exception):
    """A tree or wheel that cannot be measured completely and within bounds."""


class SourceCopyError(Exception):
    """The checkout could not be copied completely and within bounds."""


@dataclass
class _Tree:
    """Relative posix path to sha256, and the paths an install must contain."""

    files: dict[str, str] = field(default_factory=dict)
    required: set[str] = field(default_factory=set)
    total: int = 0

    def add(self, name: str, handle: BinaryIO, *, required: bool) -> None:
        if name in self.files or len(self.files) >= MAX_FILES:
            raise _Unreadable("duplicate or too many files")
        data = handle.read(MAX_FILE_BYTES + 1)
        self.total += len(data)
        if len(data) > MAX_FILE_BYTES or self.total > MAX_TOTAL_BYTES:
            raise _Unreadable("too large")
        self.files[name] = hashlib.sha256(data).hexdigest()
        if required:
            self.required.add(name)

    def packages(self) -> set[str]:
        return {name.split("/", 1)[0] for name in self.files}


def _ignored(name: str) -> bool:
    return name.startswith(".") or name == "__pycache__" or name.endswith((".pyc", ".pyo"))


def _open_regular(path: str) -> BinaryIO:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _Unreadable("not a regular file")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        with suppress(OSError):  # a failed fdopen may have closed it already
            os.close(descriptor)
        raise


def _walk(directory: str, prefix: str, packaged: bool) -> Iterator[tuple[str, str, bool]]:
    """``(relative name, path, in a real package)`` for each file; a symlink is an error."""
    with os.scandir(directory) as found:
        entries = sorted(
            (entry for entry in found if not _ignored(entry.name)), key=lambda entry: entry.name
        )
    packaged = packaged and any(entry.name == "__init__.py" for entry in entries)
    for entry in entries:
        name = f"{prefix}/{entry.name}"
        if entry.is_symlink():
            raise _Unreadable("symlink")
        if entry.is_dir(follow_symlinks=False):
            yield from _walk(entry.path, name, packaged)
        else:
            yield name, entry.path, packaged


def _read_directory(root: Path, only: set[str] | None = None) -> _Tree:
    """The ``tessera_*`` packages directly under ``root`` (just those in ``only``, if given)."""
    tree = _Tree()
    with os.scandir(root) as found:
        entries = sorted(found, key=lambda entry: entry.name)
    for entry in entries:
        if not _PACKAGE.match(entry.name) or (only is not None and entry.name not in only):
            continue
        if entry.is_symlink():
            raise _Unreadable("symlink")
        if not entry.is_dir(follow_symlinks=False):
            continue
        for name, path, packaged in _walk(entry.path, entry.name, True):
            with _open_regular(path) as handle:
                tree.add(name, handle, required=packaged and name.endswith(".py"))
    return tree


def _read_wheel(path: Path) -> _Tree:
    tree = _Tree()
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            parts = item.filename.split("/")
            if item.is_dir() or len(parts) < 2 or not _PACKAGE.match(parts[0]):
                continue
            if any(_ignored(part) for part in parts):
                continue
            with archive.open(item) as handle:
                tree.add(item.filename, handle, required=True)
    return tree


def _read_source(source: Path) -> _Tree:
    try:
        if source.is_dir():
            nested = source / "src"
            root = nested if (nested / _CORE_PACKAGE).is_dir() else source
            tree = _read_directory(root)
        else:
            tree = _read_wheel(source)
    except (
        OSError,
        ValueError,
        EOFError,
        RuntimeError,  # an encrypted member, or NotImplementedError for its compression
        zipfile.BadZipFile,
        zlib.error,
    ) as error:
        raise _Unreadable(type(error).__name__) from None
    if _CORE_PACKAGE not in tree.packages():
        raise _Unreadable("no tessera_control package")
    return tree


def _site_packages(venv: Path) -> Path:
    """The venv's site-packages; ``pyvenv.cfg`` picks one when an old Python left another."""
    found = sorted(venv.glob("lib/python*/site-packages"))
    if len(found) == 1:
        return found[0]
    with _open_regular(str(venv / "pyvenv.cfg")) as handle:
        config = handle.read(MAX_CONFIG_BYTES).decode("utf-8", "replace")
    version = _CONFIG_VERSION.search(config)
    if version is not None:
        named = venv / "lib" / f"python{version[1]}.{version[2]}" / "site-packages"
        if named in found:
            return named
    raise _Unreadable("no single site-packages")


def content_error(venv: str, source: str) -> str | None:
    """None when the venv holds the source's content (or the source does not exist)."""
    try:
        os.stat(source)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return SOURCE_UNREADABLE
    try:
        expected = _read_source(Path(source))
    except _Unreadable:
        return SOURCE_UNREADABLE
    try:
        return _difference(expected, _site_packages(Path(venv)))
    except (_Unreadable, OSError):
        return CONTENT_MISMATCH


def _difference(expected: _Tree, site: Path) -> str | None:
    installed = _read_directory(site, expected.packages())
    if not expected.required <= installed.files.keys():
        return CONTENT_MISMATCH
    if any(expected.files.get(name) != digest for name, digest in installed.files.items()):
        return CONTENT_MISMATCH
    return None


def holds_core(venv: str) -> bool:
    """Whether the venv's own site-packages hold ``tessera_control`` (not an editable install)."""
    try:
        return (_site_packages(Path(venv)) / _CORE_PACKAGE).is_dir()
    except (_Unreadable, OSError):
        return False


def installed_at(venv: str) -> float | None:
    """When the newest ``tessera_*`` file of the venv was written: a package file, or the metadata
    pip writes at every install. None when that cannot be read completely. Bytecode does not count:
    a running service writes it."""
    newest, seen = 0.0, 0
    try:
        with os.scandir(_site_packages(Path(venv))) as found:
            entries = [e for e in found if _INSTALLED.match(e.name)]
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                continue
            for _name, path, _packaged in _walk(entry.path, entry.name, True):
                seen += 1
                if seen > MAX_FILES:
                    return None
                newest = max(newest, os.lstat(path).st_mtime)
    except (_Unreadable, OSError):
        return None
    return newest or None


# -- optional workspace packages (``packages/*`` of a checkout) ---------------------------------


@dataclass(frozen=True)
class WorkspacePackage:
    """One optional distribution of the release source."""

    name: str  # normalized distribution name
    version: str
    path: str  # its directory in the source


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def workspace_packages(source: str) -> dict[str, WorkspacePackage]:
    """The optional packages of a checkout by normalized name, in name order. Raises
    ``SourceCopyError`` when one of its project files cannot be read; a source without
    ``packages/`` (a wheel) has none."""
    found: dict[str, WorkspacePackage] = {}
    for project in sorted(Path(source).glob("packages/*/pyproject.toml")):
        try:
            with _open_regular(str(project)) as handle:
                table = tomllib.loads(handle.read(MAX_CONFIG_BYTES).decode())["project"]
            name, version = normalized(table["name"]), str(table["version"])
        except (_Unreadable, OSError, ValueError, KeyError, TypeError) as error:
            raise SourceCopyError(type(error).__name__) from None
        found[name] = WorkspacePackage(name, version, str(project.parent))
    return dict(sorted(found.items()))


def installed_distributions(venv: str) -> dict[str, bool]:
    """The ``tessera-*`` distributions in the venv besides core, by normalized name, in name
    order; the value says whether it is an editable install."""
    found: dict[str, bool] = {}
    try:
        for info in Path(_site_packages(Path(venv))).glob("tessera_*.dist-info"):
            name = normalized(info.name.partition("-")[0])
            if name == normalized(_CORE_PACKAGE):
                continue
            try:
                with _open_regular(str(info / "direct_url.json")) as handle:
                    url = json.loads(handle.read(MAX_CONFIG_BYTES))
                editable = bool(url.get("dir_info", {}).get("editable"))
            except (_Unreadable, OSError, ValueError, AttributeError):
                editable = False
            found[name] = found.get(name, False) or editable
    except (_Unreadable, OSError):
        return {}
    return dict(sorted(found.items()))


def package_error(venv: str, package: WorkspacePackage) -> str | None:
    """None when the venv holds exactly this package's files, under the same rules as core."""
    try:
        source = Path(package.path)
        nested = source / "src"
        expected = _read_directory(nested if nested.is_dir() else source)
        if not expected.files:
            raise _Unreadable("no tessera_* package")
    except (_Unreadable, OSError):
        return SOURCE_UNREADABLE
    try:
        return _difference(expected, _site_packages(Path(venv)))
    except (_Unreadable, OSError):
        return CONTENT_MISMATCH


def stale_packages(venv: str, source: str) -> list[str]:
    """Installed optional packages whose files are not the release's, by name."""
    packages = workspace_packages(source)
    return [
        name
        for name in installed_distributions(venv)
        if name in packages and package_error(venv, packages[name]) is not None
    ]


@dataclass
class _Copy:
    """One bounded copy; ``holder`` is the temporary directory it is written into."""

    holder: os.stat_result
    entries: int = 0
    copied: int = 0

    def directory(self, source: str, target: str, relative: str) -> None:
        with os.scandir(source) as found:
            entries = list(found)
        self.entries += len(entries)
        if self.entries > MAX_COPY_ENTRIES:
            raise _Unreadable("too many files")
        if relative and any(entry.name == "pyvenv.cfg" for entry in entries):
            return  # a virtualenv kept in the checkout
        os.mkdir(target, 0o700)
        for entry in entries:
            name = f"{relative}{entry.name}"
            if (
                name in _NOT_COPIED_PATHS
                or entry.name in _NOT_COPIED_NAMES
                or entry.name.endswith(".egg-info")
                or (not relative and entry.name.startswith("."))
            ):
                continue
            # Symlinks and special files match neither test and are left out.
            if entry.is_dir(follow_symlinks=False):
                # The temporary directory itself may lie inside the checkout.
                if not os.path.samestat(entry.stat(follow_symlinks=False), self.holder):
                    self.directory(entry.path, os.path.join(target, entry.name), f"{name}/")
            elif entry.is_file(follow_symlinks=False):
                self.file(entry.path, os.path.join(target, entry.name))

    def file(self, source: str, target: str) -> None:
        with _open_regular(source) as reader, open(target, "xb") as writer:
            while chunk := reader.read(_COPY_CHUNK_BYTES):
                self.copied += len(chunk)
                if self.copied > MAX_COPY_BYTES:
                    raise _Unreadable("too large")
                writer.write(chunk)
            os.fchmod(writer.fileno(), os.fstat(reader.fileno()).st_mode & 0o777)


@contextmanager
def clean_source(source: str) -> Iterator[str]:
    """The path pip should install ``source`` from; a temporary copy is removed on exit.

    A checkout (any existing directory) is copied without build output, virtualenvs, top-level
    hidden entries, symlinks and special files. Anything else, a wheel or a path that does not
    exist, is returned as it is. Raises ``SourceCopyError`` when the copy cannot be completed."""
    if not os.path.isdir(source):
        yield source
        return
    try:
        holder = tempfile.mkdtemp(prefix="tessera-install-")
    except OSError as error:
        raise SourceCopyError(type(error).__name__) from None
    try:
        target = os.path.join(holder, "source")
        try:
            _Copy(os.lstat(holder)).directory(source, target, "")
        except (_Unreadable, OSError, ValueError, RecursionError) as error:
            raise SourceCopyError(type(error).__name__) from None
        yield target
    finally:
        shutil.rmtree(holder, ignore_errors=True)


__all__ = [
    "CONTENT_MISMATCH",
    "SOURCE_COPY_FAILED",
    "SOURCE_UNREADABLE",
    "SourceCopyError",
    "WorkspacePackage",
    "clean_source",
    "content_error",
    "holds_core",
    "installed_at",
    "installed_distributions",
    "normalized",
    "package_error",
    "stale_packages",
    "workspace_packages",
]
