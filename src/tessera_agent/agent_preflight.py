"""Offline preflight of an agents directory (``tessera agent-run check``).

Reads the operator's ``<agent>.json`` / ``<agent>.policy.json`` pairs (and a scripted agent's
script) under the host's own rules and reports every problem found, where the host stops at the
first and silently skips a profile without a policy. It writes nothing and opens no connection.

A report holds file names, key names and fixed texts only: never a value from a file. A clean
report says the files load; it says nothing about credentials, the tool catalog or the control
plane (``SCOPE_NOTE``).
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .agent_policy import AgentPolicy, key_names
from .agent_proposals import valid_agent_name
from .agent_supervisor import (
    MAX_MANIFEST_BYTES,
    AgentProfile,
    ProfileError,
    _owner_only_file,
    load_agent,
    load_script,
)

SCOPE_NOTE = (
    "Offline check of local profile and policy files only. It does NOT verify credentials, the "
    "tool catalog or its digest, or that the control plane is reachable."
)
_POLICY = ".policy.json"
_PROFILE = ".json"
_CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
_UNKNOWN_PROFILE_FIELDS = "unknown agent profile fields"


def _problem(code: str, file: str, message: str, hint: str | None = None) -> dict[str, str]:
    found = {"code": code, "file": ascii(file)[1:-1], "message": message}
    return found if hint is None else {**found, "hint": hint}


def _unsafe(path: Path, label: str, trusted: int, *, directory: bool = False) -> dict | None:
    """Why the host would refuse this path before reading it, or None."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _problem("missing", label, "does not exist")
    except (OSError, ValueError):
        return _problem("unreadable", label, "cannot be read by this user")
    if stat.S_ISLNK(info.st_mode):
        return _problem("symlink", label, "is a symbolic link", "Put the real file there.")
    if directory and not stat.S_ISDIR(info.st_mode):
        return _problem("not_a_directory", label, "is not a directory")
    if not directory and not stat.S_ISREG(info.st_mode):
        return _problem("not_a_regular_file", label, "is not a regular file")
    if info.st_mode & 0o022:
        return _problem(
            "writable_by_others",
            label,
            f"is writable by group or others (mode {stat.S_IMODE(info.st_mode):04o})",
            "Remove group and world write permission: chmod go-w.",
        )
    if info.st_uid != trusted:
        return _problem(
            "untrusted_owner",
            label,
            f"is owned by uid {info.st_uid}, not the trusted uid {trusted}",
            "The host trusts root only; pass --trusted-uid to check a local copy.",
        )
    return None


def _load_json(path: Path, trusted: int, kind: str) -> tuple[Any, dict | None]:
    unsafe = _unsafe(path, path.name, trusted)
    if unsafe is not None:
        return None, unsafe
    try:
        return json.loads(_owner_only_file(path, frozenset({trusted}), f"agent {kind}")), None
    except ProfileError as error:  # a fixed text
        return None, _problem(f"{kind}_unreadable", path.name, str(error))
    except json.JSONDecodeError as error:
        return None, _problem(
            f"{kind}_not_json",
            path.name,
            f"is not JSON (line {error.lineno}, column {error.colno})",
        )
    except ValueError:
        return None, _problem(f"{kind}_not_json", path.name, "is not UTF-8 JSON")
    except RecursionError:
        return None, _problem(f"{kind}_not_json", path.name, "is nested too deeply")


def _unknown_profile_fields(raw: Any) -> list[str]:
    """The keys ``AgentProfile`` does not know, asked one at a time: it refuses an unknown field
    before it looks at any value, and it alone holds the list of known ones."""
    unknown = []
    for key in raw if isinstance(raw, Mapping) else ():
        try:
            AgentProfile.from_dict({"version": 1, key: 1})
        except ProfileError as error:
            if str(error) == _UNKNOWN_PROFILE_FIELDS:
                unknown.append(key)
    return unknown


def _parse(cls, raw: Any, file: str, kind: str) -> tuple[Any, dict | None]:
    """``cls.from_dict(raw)``; its error texts name fields, never values."""
    try:
        return cls.from_dict(raw), None
    except ValueError as error:
        text = str(error)
    except TypeError:
        text = "a field has the wrong JSON type"
    if text == _UNKNOWN_PROFILE_FIELDS:
        text = f"{text}: {key_names(_unknown_profile_fields(raw))}"
    return None, _problem(f"{kind}_invalid", file, text)


def _check_script(profile: AgentProfile, file: str, trusted: int) -> dict | None:
    """The configured script. Its path is a profile value, so it is never printed."""
    label = "the script_path file"
    script = Path(profile.script_path or "")
    try:
        parent = os.stat(script.parent)
    except OSError:
        parent = None
    if parent is not None and (parent.st_mode & 0o022 or parent.st_uid != trusted):
        found: dict | None = _problem(
            "directory_unsafe",
            label,
            "is in a directory that is writable by group or others or not owned by the trusted uid",
        )
    else:
        found = _unsafe(script, label, trusted)
    if found is not None:
        return {**found, "code": f"script_{found['code']}", "file": file} | {
            "message": f"{label} {found['message']}"
        }
    try:
        load_script(profile, trusted_uids=(trusted,))
    except ProfileError as error:
        text = str(error)
        code = text if _CODE.fullmatch(text) else "script_invalid"
        return _problem(code, file, f"{label} was refused: {text}")
    return None


def _check_agent(directory: Path, agent: str, trusted: int) -> tuple[dict, AgentProfile | None]:
    profile_file, policy_file = agent + _PROFILE, agent + _POLICY
    problems: list[dict] = []
    parsed: dict[str, Any] = {}
    for kind, cls, file in (
        ("profile", AgentProfile, profile_file),
        ("policy", AgentPolicy, policy_file),
    ):
        raw, found = _load_json(directory / file, trusted, kind)
        if found is None:
            parsed[kind], found = _parse(cls, raw, file, kind)
        if found is not None:
            problems.append(found)
    profile, policy = parsed.get("profile"), parsed.get("policy")
    for kind, file in (("profile", profile_file), ("policy", policy_file)):
        if parsed.get(kind) is not None and parsed[kind].agent != agent:
            problems.append(
                _problem(
                    "agent_name_mismatch", file, "its agent field does not match its file name"
                )
            )
    if profile is not None and policy is not None and profile.project_id != policy.project_id:
        problems.append(
            _problem(
                "project_mismatch", policy_file, f"its project_id differs from {profile_file}'s"
            )
        )
    if profile is not None and profile.provider == "scripted":
        found = _check_script(profile, profile_file, trusted)
        if found is not None:
            problems.append(found)
    if not problems:
        # The host's own loader has the last word, so a pass here is a pass there.
        try:
            load_agent(directory, agent, trusted_uids=(trusted,))
        except ValueError as error:
            problems.append(_problem("refused_by_host", profile_file, str(error)))
    result = {
        "agent": agent,
        "ok": not problems,
        "provider": None
        if profile is None
        else profile.provider or ("anthropic" if profile.live_model else "disabled"),
        "problems": problems,
    }
    return result, profile


def _other_document(path: Path, trusted: int) -> bool:
    """True for JSON that is plainly not a profile (a script or a tool manifest), which the host
    ignores too. Anything unclear is reported as an orphan profile."""
    try:
        document = json.loads(
            _owner_only_file(path, frozenset({trusted}), max_bytes=MAX_MANIFEST_BYTES)
        )
    except (ValueError, RecursionError):
        return False
    if isinstance(document, list):
        return True
    return isinstance(document, Mapping) and bool(
        {"manifest_version", "responses", "script"} & set(document)
    )


def check_agents_dir(directory: str | Path, *, trusted_uid: int | None = None) -> dict[str, Any]:
    """Every problem in ``directory``'s agent files. ``trusted_uid``: who may own them (root when
    omitted, as the host requires)."""
    directory = Path(directory)
    trusted = 0 if trusted_uid is None else trusted_uid
    problems: list[dict] = []
    agents: list[dict] = []
    ignored: list[str] = []

    def report() -> dict[str, Any]:
        return {
            "ok": not problems and all(agent["ok"] for agent in agents),
            "agents_dir": str(directory),
            "trusted_uid": trusted,
            "agents": agents,
            "problems": problems,
            "ignored_files": ignored,
            "scope_note": SCOPE_NOTE,
        }

    unsafe = _unsafe(directory, str(directory), trusted, directory=True)
    if unsafe is not None:
        # The host refuses every file in such a directory, whatever the files hold.
        problems.append(unsafe)
        return report()
    try:
        names = {name for name in os.listdir(directory) if name.endswith(_PROFILE)}
    except OSError:
        problems.append(_problem("unreadable", str(directory), "cannot be listed by this user"))
        return report()

    scripts = set()
    orphans = []
    for name in sorted(names):
        is_policy = name.endswith(_POLICY)
        agent = name[: -len(_POLICY if is_policy else _PROFILE)]
        if agent + (_PROFILE if is_policy else _POLICY) not in names:
            orphans.append((name, agent, is_policy))
        elif not is_policy:
            if not valid_agent_name(agent):
                problems.append(
                    _problem(
                        "invalid_agent_name",
                        name,
                        "the host ignores this pair: an agent name is lower-case letters, digits, "
                        "'-' or '_', starting with a letter",
                    )
                )
                continue
            result, profile = _check_agent(directory, agent, trusted)
            agents.append(result)
            if profile is not None and profile.script_path:
                scripts.add(os.path.normpath(profile.script_path))
    for name, agent, is_policy in orphans:
        other = ascii(agent + (_PROFILE if is_policy else _POLICY))[1:-1]
        if is_policy:
            problems.append(
                _problem("orphan_policy", name, f"has no matching profile {other}; not hosted")
            )
        elif os.path.normpath(os.path.abspath(directory / name)) in scripts or _other_document(
            directory / name, trusted
        ):
            ignored.append(ascii(name)[1:-1])
        else:
            problems.append(
                _problem("orphan_profile", name, f"has no matching policy {other}; not hosted")
            )
    if not agents and not problems:
        problems.append(
            _problem(
                "no_agents", str(directory), "holds no <agent>.json / <agent>.policy.json pair"
            )
        )
    return report()


def render_text(report: Mapping[str, Any]) -> str:
    def lines(problems, indent):
        for found in problems:
            yield f"{indent}{found['file']}: {found['message']} [{found['code']}]"
            if "hint" in found:
                yield f"{indent}  hint: {found['hint']}"

    out = [f"Agents directory {ascii(report['agents_dir'])[1:-1]}"]
    out += lines(report["problems"], "FAIL  ")
    for agent in report["agents"]:
        provider = f" (provider {agent['provider']})" if agent["provider"] else ""
        out.append(f"{'ok  ' if agent['ok'] else 'FAIL'}  {agent['agent']}{provider}")
        out += lines(agent["problems"], "      ")
    out += [f"skip  {name}: not a profile" for name in report["ignored_files"]]
    out.append("Result: " + ("all checks passed" if report["ok"] else "problems found"))
    out.append(f"Note: {report['scope_note']}")
    return "\n".join(out)
