"""Build, install and load every distribution under packages/, offline.

Distributions are found by glob, so a new one is checked without editing this file. Each
wheel is built from a private copy of its project, unpacked into its own clean virtual
environment, and must carry the declared metadata, every source file and loadable entry
points. Packaging evidence only: no connector, provider or service is run.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import venv
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
GENERATED = ("__pycache__", "*.egg-info", "build", "dist", ".venv", "node_modules", ".env*")
BUILD = (
    "from setuptools.build_meta import build_wheel; import sys; "
    "print(build_wheel(sys.argv[1]), file=sys.stderr)"
)
# Runs inside the clean environment. argv: distribution name, JSON list of extra import roots.
# The extra roots go after site-packages, so the installed wheel always wins; adding them to
# sys.path (not site) leaves the referenced environment's editable .pth files unprocessed.
INSPECT = """
import importlib.metadata as m, json, sys
d = m.distribution(sys.argv[1])
sys.path.extend(json.loads(sys.argv[2]))
points, errors = [], []
for e in d.entry_points:
    points.append([e.group, e.name, e.value])
    try:
        e.load()
        origin = sys.modules[e.module].__file__
        if not str(origin).startswith(sys.prefix + "/"):
            errors.append(f"{e.group}:{e.name} loaded from outside the installed wheel")
    except BaseException as error:
        errors.append(f"{e.group}:{e.name} does not load: {type(error).__name__}: {error}")
print("\\n" + json.dumps({"name": d.metadata["Name"], "version": d.version,
                         "entry_points": points, "errors": errors}))
"""


class DistributionError(ValueError):
    """One distribution failed a check; the others are still checked."""


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def discover(root: Path) -> list[Path]:
    return sorted(path.parent for path in (root / "packages").glob("*/pyproject.toml"))


def declared_entry_points(project: dict) -> list[list[str]]:
    groups = {
        "console_scripts": project.get("scripts", {}),
        "gui_scripts": project.get("gui-scripts", {}),
        **project.get("entry-points", {}),
    }
    return sorted(
        [group, name, value] for group, rows in groups.items() for name, value in rows.items()
    )


def run(arguments: list[str], cwd: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "TMPDIR": str(home),
        "SOURCE_DATE_EPOCH": "1767225600",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        arguments, cwd=cwd, env=env, capture_output=True, text=True, timeout=180, check=False
    )
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise DistributionError(lines[-1][:500] if lines else f"exit code {result.returncode}")
    return result


def build_wheel(project: Path, work: Path) -> Path:
    """Build in a copy, so the checkout never gains build/ or egg-info directories."""
    stage, output = work / "stage", work / "wheel"
    shutil.copytree(project, stage, ignore=shutil.ignore_patterns(*GENERATED))
    output.mkdir()
    run([sys.executable, "-c", BUILD, str(output)], stage, work)
    wheels = list(output.glob("*.whl"))
    if len(wheels) != 1:
        raise DistributionError(f"expected one wheel, found {len(wheels)}")
    with zipfile.ZipFile(wheels[0]) as archive:
        packaged = set(archive.namelist())
    source = stage / "src"
    missing = sorted(
        name
        for path in source.rglob("*")
        if path.is_file()
        and not any(part.endswith(".egg-info") for part in path.relative_to(source).parts)
        and (name := path.relative_to(source).as_posix()) not in packaged
    )
    if missing:
        raise DistributionError(f"wheel omits files under src/: {', '.join(missing[:20])}")
    return wheels[0]


def install_wheel(wheel: Path, environment: Path) -> Path:
    """Unpack a pure-Python wheel without pip, checking every member against RECORD."""
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    python = environment / "bin/python"
    query = "import sysconfig; print(sysconfig.get_path('purelib'))"
    site = Path(run([str(python), "-I", "-c", query], environment, environment).stdout.strip())
    schemes = {"purelib": site, "platlib": site, "data": environment, "scripts": python.parent}
    with zipfile.ZipFile(wheel) as archive:
        names = [name for name in archive.namelist() if not name.endswith("/")]
        records = [name for name in names if re.fullmatch(r"[^/]+\.dist-info/RECORD", name)]
        if len(records) != 1:
            raise DistributionError("wheel does not have exactly one RECORD")
        rows = csv.reader(io.StringIO(archive.read(records[0]).decode("utf-8")))
        recorded = {row[0]: row[1] for row in rows if row}
        if set(recorded) != set(names) or len(names) != len(set(names)):
            raise DistributionError("wheel members differ from RECORD")
        for name in names:
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts:
                raise DistributionError("wheel member escapes the environment")
            data = archive.read(name)
            encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()
            if name != records[0] and recorded[name] != "sha256=" + encoded.rstrip("="):
                raise DistributionError(f"wheel member differs from RECORD: {name}")
            target = site / path
            if path.parts[0].endswith(".data"):
                if len(path.parts) < 3 or path.parts[1] not in schemes:
                    raise DistributionError(f"unsupported wheel member: {name}")
                target = schemes[path.parts[1]].joinpath(*path.parts[2:])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return python


def peer_sources(name: str, projects: dict[str, tuple[Path, dict]]) -> list[Path]:
    """Source roots of the packages/ peers this distribution declares, directly or through one."""
    found, pending = {name}, [name]
    while pending:
        for requirement in projects[pending.pop()][1].get("dependencies", []):
            peer = canonical(re.match(r"[A-Za-z0-9._-]*", requirement.strip()).group())
            if peer in projects and peer not in found:
                found.add(peer)
                pending.append(peer)
    return [projects[peer][0] / "src" for peer in sorted(found - {name})]


def check(project: Path, metadata: dict, imports: list[Path], work: Path) -> dict:
    wheel = build_wheel(project, work)
    python = install_wheel(wheel, work / "env")
    roots = json.dumps([str(path) for path in imports])
    result = run([str(python), "-I", "-B", "-c", INSPECT, metadata["name"], roots], work, work)
    installed = json.loads(result.stdout.splitlines()[-1])
    errors = installed["errors"]
    if canonical(installed["name"]) != canonical(metadata["name"]):
        errors.append("installed name differs from pyproject.toml")
    if installed["version"] != metadata["version"]:
        errors.append("installed version differs from pyproject.toml")
    if sorted(installed["entry_points"]) != declared_entry_points(metadata):
        errors.append("installed entry points differ from pyproject.toml")
    if errors:
        raise DistributionError("; ".join(errors))
    return {
        "version": installed["version"],
        "wheel": wheel.name,
        "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "entry_points": [f"{group}:{name}" for group, name, _ in declared_entry_points(metadata)],
    }


def check_all(root: Path, dependencies: Path) -> dict:
    rows, projects = [], {}
    for path in discover(root):
        row = {"project": path.relative_to(root).as_posix(), "status": "failed"}
        rows.append(row)
        try:
            text = (path / "pyproject.toml").read_text(encoding="utf-8")
            metadata = tomllib.loads(text)["project"]
            row["name"] = canonical(metadata["name"])
            if not isinstance(metadata.get("version"), str):
                raise DistributionError("project.version must be a literal string")
            if row["name"] in projects:
                raise DistributionError("another packages/ project has the same name")
            projects[row["name"]] = (path, metadata)
        except (KeyError, ValueError, OSError) as error:
            row["error"] = f"{type(error).__name__}: {error}"
    for row in rows:
        if "error" in row:
            continue
        path, metadata = projects[row["name"]]
        # tessera-control is an unpinned peer install; its checkout source stands in for it.
        imports = [*peer_sources(row["name"], projects), root / "src", dependencies]
        with tempfile.TemporaryDirectory(prefix="tessera-plugin-") as directory:
            try:
                row.update(check(path, metadata, imports, Path(directory).resolve()))
                row["status"] = "passed"
            except (ValueError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
                row["error"] = f"{type(error).__name__}: {error}"
    passed = bool(rows) and all(row["status"] == "passed" for row in rows)
    return {
        "status": "passed" if passed else "failed",
        "count": len(rows),
        "distributions": rows,
        "dependency_mode": "existing local references; no downloads",
        "acceptance": "packaging_only_no_connector_or_provider_ran",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--dependencies",
        type=Path,
        default=Path(sysconfig.get_path("purelib")),
        help="site-packages holding third-party dependencies (default: this interpreter's)",
    )
    args = parser.parse_args(argv)
    report = check_all(args.root.resolve(), args.dependencies.resolve())
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
