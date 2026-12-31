"""Before a deploy stops anything: can the release be installed into each service virtualenv, and
will the comparison after the install (``deploy_venv_identity``) pass?

Everything here reads. A finding names what the install step would fail on with the services
already stopped:

* the release source is missing, or cannot be read or copied completely;
* the virtualenv's Python or pip does not run, or pip could not write to its directories;
* a file in an installed ``tessera_*`` package that pip did not record. pip removes only the files
  in the distribution's ``RECORD``, so such a file outlives the reinstall, and one the release does
  not have is then an ``extra`` file. The rules are the comparison's own: bytecode and hidden files
  are ignored, and a file the release has is not a finding, because the install writes it;
* a symlink or an unreadable entry in one of those packages;
* a distribution without a ``RECORD``, which pip cannot uninstall.
"""

from __future__ import annotations

import csv
import os
import posixpath
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import deploy_services
from . import deploy_venv_identity as identity

PIP_TIMEOUT_SECONDS = 60


def problems(
    plan: Any, workspace: str, query: Callable[[list[str], int], tuple[int, str]]
) -> list[str]:
    """What would make the plan's install step fail, as preflight blockers. ``workspace`` is the
    checkout of the optional packages; ``query`` runs one read-only command."""
    if not plan.venvs:
        return []
    source = plan.release_source
    if not os.path.exists(source):
        return ["install_source (it does not exist or cannot be reached)"]
    try:
        core = identity._read_source(Path(source))
    except identity._Unreadable as error:
        return [f"install_source ({identity.SOURCE_UNREADABLE}: {error})"]
    try:
        packages = identity.workspace_packages(workspace)
    except identity.SourceCopyError as error:
        return [f"install_source (a project file under packages/ is unreadable: {error})"]
    found = [
        f"install_source ({identity.SOURCE_COPY_FAILED}: {why})"
        for path in dict.fromkeys([source, *([workspace] if packages else [])])
        if (why := identity.copy_error(path)) is not None
    ]
    for index, venv in enumerate(plan.venvs):
        if not os.access(deploy_services.venv_python(venv), os.X_OK):
            continue  # refused by the upgrade's own check
        found.extend(
            f"service_venv.{index}.{check} ({venv}: {why})"
            for check, why in _venv_problems(plan, venv, core, packages, query)
        )
    return found


def _venv_problems(
    plan: Any,
    venv: str,
    core: identity._Tree,
    packages: dict[str, identity.WorkspacePackage],
    query: Callable[[list[str], int], tuple[int, str]],
) -> list[tuple[str, str]]:
    found = []
    # -I and -B: nothing outside the venv answers, and no bytecode is written into it.
    argv = [deploy_services.venv_python(venv), "-I", "-B", "-m", "pip", "--version"]
    code, _output = query(argv, PIP_TIMEOUT_SECONDS)
    if code != 0:
        why = "timed out" if code == 124 else f"exit {code}"
        found.append(("pip", f"its python cannot run pip, {why}"))
    try:
        site = identity._site_packages(Path(venv))
        trees = {identity.normalized(identity._CORE_PACKAGE): core}
        for name in {*identity.installed_distributions(venv), *plan.install_optional_packages}:
            if name in packages:
                trees[name] = identity._package_tree(packages[name])
    except identity._Unreadable as error:
        return [*found, ("content", str(error))]
    except OSError as error:
        return [*found, ("content", type(error).__name__)]
    differing: list[tuple[str, str]] = []
    unwritable = set() if _writable(site) else {"site-packages"}
    without_record = []
    for name, tree in sorted(trees.items()):
        try:
            recorded = _recorded(site, name)
        except (identity._Unreadable, OSError, ValueError, csv.Error):
            without_record.append(name)
            continue
        differing += _leftovers(site, tree, recorded, unwritable)
    if unwritable:
        named = ", ".join(sorted(unwritable)[:5])
        found.append(("writable", f"this user cannot replace files in {named}"))
    if without_record:
        why = f"no readable RECORD, so pip cannot uninstall {', '.join(without_record)}"
        found.append(("record", why))
    mismatch = identity.Mismatch.of(differing)
    if mismatch is not None:
        why = (
            f"the install would end in {identity.CONTENT_MISMATCH}: pip does not reliably replace "
            f"or remove {mismatch.text(identity.MAX_NAMED_FILES)}. Remove them, or "
            "recreate the virtualenv"
        )
        found.append(("content", why))
    return found


def _writable(directory: Path | str) -> bool:
    return os.access(directory, os.W_OK | os.X_OK)


def _recorded(site: Path, name: str) -> set[str]:
    """The paths, relative to site-packages, that pip removes when it reinstalls ``name``. With
    more than one record only the common paths count: pip uninstalls one of them."""
    records = []
    for info in sorted(site.glob("tessera_*.dist-info")):
        if identity.normalized(info.name.partition("-")[0]) != name:
            continue
        with identity._open_regular(str(info / "RECORD")) as handle:
            raw = handle.read(identity.MAX_FILE_BYTES + 1)
        if len(raw) > identity.MAX_FILE_BYTES:
            raise identity._TooLarge("RECORD")
        rows = csv.reader(raw.decode("utf-8").splitlines())
        records.append({posixpath.normpath(row[0]) for row in rows if row})
    return set.intersection(*records) if records else set()


def _leftovers(
    site: Path, release: identity._Tree, recorded: set[str], unwritable: set[str]
) -> list[tuple[str, str]]:
    """The entries of the release's packages in ``site`` that would still differ after a
    reinstall. Directories this user cannot write to are added to ``unwritable``."""
    found: list[tuple[str, str]] = []
    checked: set[str] = set()
    for package in identity._packages_in(site, release.packages(), found):
        for name, path, _packaged in identity._walk(package.path, package.name, True, found):
            parent = posixpath.dirname(name)
            if parent not in checked:
                checked.add(parent)
                if not _writable(os.path.dirname(path)):
                    unwritable.add(parent)
            try:
                identity._open_regular(path).close()
            except (identity._Unreadable, OSError):
                found.append((name, "unreadable"))
                continue
            if name not in recorded and name not in release.files:
                found.append((name, "extra"))
    return found


__all__ = ["problems"]
