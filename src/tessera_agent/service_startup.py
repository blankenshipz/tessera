"""Fixed installed-service startup mapping for systemd LoadCredential files.

No shell, arbitrary executable, provider authentication or credential discovery.
Only references in the manager-provided CREDENTIALS_DIRECTORY are read.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sys
from pathlib import Path

from .model_destinations import (
    RUNTIME_ANTHROPIC_MESSAGES,
    DestinationRefused,
    destination,
    refuse_api_key_environment,
)
from .reasoning_admission import startup_refusal
from .remote_reasoning_runtime import (
    CLOSED_STATES,
    EXIT_BLOCKED,
    EXIT_COMPLETED,
    _closed_run,
    validate_profile,
)
from .remote_reasoning_store import (
    ReasoningStore,
    manager_directory_ok,
    manager_file_ok,
    private_file,
)

_FORWARDED = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
# Manager-provided file (systemd LoadCredential=model-credential:...) holding the
# profile's opaque anthropic-api-key:// reference. Tessera compares it in constant
# time and never forwards it into any output or the child environment.
MODEL_CREDENTIAL_FILE = "model-credential"
# Manager-provided Anthropic API key (LoadCredential=anthropic-api-key:...). Startup
# only checks it is a private non-empty regular file; the supervisor reads it at call
# time. It is never placed in the child environment, argv or any output.
ANTHROPIC_API_KEY_FILE = "anthropic-api-key"
# Manager-provided copy of the admission marker (LoadCredential=admission:...). It holds a
# non-secret reference (ADR 0163); start-up reads it only to refuse a malformed or expired one.
ADMISSION_FILE = "admission"
_AGENT_REF = ("agent_token_env", "TESSERA_REASONING_AGENT_TOKEN", "agent-token")
_HARNESS_REF = ("harness_token_env", "TESSERA_REASONING_HARNESS_TOKEN", "harness-password")


class StartupBlocked(ValueError):
    """Sanitized startup denial; no underlying exception or file contents logged."""


_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")


def _blocked_code(error: StartupBlocked) -> str | None:
    """The denial's fixed code, or None if its text is anything but a snake_case token."""
    text = str(error)
    return text if _SAFE_CODE.fullmatch(text) else None


def credential_root(environment: dict[str, str]) -> Path:
    value = environment.get("CREDENTIALS_DIRECTORY", "")
    if not value or not Path(value).is_absolute():
        raise StartupBlocked("missing_manager_credential_directory")
    path = Path(value)
    info = path.lstat()
    if not manager_directory_ok(info):
        raise StartupBlocked("invalid_manager_credential_directory")
    return path


def admission_refusal(environment: dict[str, str]) -> str | None:
    """Reason code when the loaded admission marker refuses the start, else None.

    A missing file (an older unit without the credential) or a bare marker passes. The content is
    never logged or returned; only the fixed code.
    """
    value = environment.get("CREDENTIALS_DIRECTORY", "")
    if not value or not Path(value).is_absolute():
        return None
    try:
        content = private_file(Path(value) / ADMISSION_FILE, credentials_dir=Path(value))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "admission_marker_unreadable"
    return startup_refusal(content)


def refuse_forbidden_environment(environment: dict[str, str]) -> None:
    """Fail closed on any API-key fallback variable before any profile is read."""
    try:
        refuse_api_key_environment(environment)
    except DestinationRefused:
        raise StartupBlocked("api_key_environment_present") from None


def require_model_credential(
    root: Path, profile: dict, filename: str = MODEL_CREDENTIAL_FILE
) -> None:
    """Anthropic profiles need the manager-provided reference file.

    The file must hold exactly the profile's opaque credential_ref (one trailing
    newline allowed). Neither value is ever echoed, logged or forwarded.
    """
    if profile["model"]["providerID"] != "anthropic":
        return
    try:
        content = private_file(root / filename, credentials_dir=root)
    except (OSError, ValueError):
        raise StartupBlocked("missing_or_invalid_model_credential_reference") from None
    if not content.strip():
        raise StartupBlocked("missing_or_invalid_model_credential_reference")
    if content.endswith(b"\n"):
        content = content[:-1]
    expected = profile.get("credential_ref")
    if (
        not isinstance(expected, str)
        or any(b <= 32 or b >= 127 for b in content)
        or not expected.isascii()
        or not hmac.compare_digest(content, expected.encode("ascii"))
    ):
        raise StartupBlocked("model_credential_reference_mismatch")


def require_api_key_file(root: Path) -> None:
    """Stat-level check only: a private, owned, non-empty regular file. Never echoed."""
    try:
        info = (root / ANTHROPIC_API_KEY_FILE).lstat()
    except OSError:
        raise StartupBlocked("missing_or_invalid_model_api_key_credential") from None
    if not manager_file_ok(info) or not 0 < info.st_size <= 64 * 1024:
        raise StartupBlocked("missing_or_invalid_model_api_key_credential")


def token_reference(root: Path, name: str) -> str:
    token = private_file(root / name, credentials_dir=root).decode("ascii").rstrip("\n")
    if not token or len(token) > 4096 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
        raise StartupBlocked("invalid_runtime_credential")
    return token


def closed_run_exit(state_dir: Path, environment: dict[str, str]) -> int | None:
    """The exit code when the configured run identity already ended, else None.

    A closed run is never resumed or rerun, so no model credential is needed to say so. Only the
    profile (for its run id) and an existing journal are read; nothing is created, no credential
    file is touched and nothing is forwarded. A missing profile or journal, an invalid profile or
    an unclosed run returns None so the caller's fail-closed credential checks decide.
    """
    root = credential_root(environment)
    profile = json.loads(private_file(root / "profile", credentials_dir=root))
    validate_profile(profile)
    if not (state_dir / "reasoning.sqlite3").is_file():
        return None
    store = ReasoningStore(state_dir)
    try:
        closed = _closed_run(store, profile["run_id"])
    finally:
        store.close()
    if closed is None:
        return None
    print(
        f"tessera-reasoning: run {profile['run_id']} already closed (state {closed['state']});"
        " not rerun, no model call, no model credential needed."
        " Start a new run with a new run identity.",
        file=sys.stderr,
        flush=True,
    )
    return EXIT_COMPLETED if closed["state"] == "completed" else EXIT_BLOCKED


def _stop_noop(reason: str) -> int:
    print(f"tessera-reasoning stop: {reason}; nothing to stop.", file=sys.stderr, flush=True)
    return 0


def reasoning_stop(state_dir: Path, environment: dict[str, str]) -> int:
    """Idempotent ExecStop: request a stop of a live supervisor's open run, else exit 0.

    Stop needs no model credential, admission marker or complete profile and starts nothing, so
    none is checked. It exits 0 without writing when the state has no journal, when the manager
    reports the main process already exited (systemd sets EXIT_CODE and no MAINPID for a control
    process after the main process ended, including before a crash restart, which must resume the
    open run), or when the run identity is unknown or already closed. Only the profile's run id is
    read. An open run that cannot be identified or stopped raises, so the caller exits nonzero.
    """
    if not (state_dir / "reasoning.sqlite3").is_file():
        return _stop_noop("no run journal")
    if "EXIT_CODE" in environment and not environment.get("MAINPID"):
        return _stop_noop("supervisor not running")
    store = ReasoningStore(state_dir)
    try:
        try:
            root = credential_root(environment)
            run_id = json.loads(private_file(root / "profile", credentials_dir=root))["run_id"]
            if not isinstance(run_id, str):
                raise StartupBlocked("invalid_run_identity")
        except Exception:
            # Without the run identity only a journal with no open run is safe to leave alone.
            states = {row[0] for row in store.db.execute("SELECT state FROM runs")}
            if states <= CLOSED_STATES:
                return _stop_noop("no open run")
            raise
        closed = _closed_run(store, run_id)
        if closed is not None:
            return _stop_noop(f"run {run_id} already closed (state {closed['state']})")
        try:
            store.get(run_id)
        except ValueError:
            return _stop_noop("configured run identity not in the journal")
        store.stop(run_id)
    finally:
        store.close()
    print(f"tessera-reasoning stop: stop requested for run {run_id}.", file=sys.stderr, flush=True)
    return 0


def launch_spec(mode: str, state_dir: Path, environment: dict[str, str]):
    """Return only a fixed Python module argv and allowlisted child environment."""
    if mode not in {"reasoning", "a2a"} or not state_dir.is_absolute():
        raise StartupBlocked("unsupported_service_profile")
    refuse_forbidden_environment(environment)
    root = credential_root(environment)
    profile_path = root / "profile"
    profile = json.loads(private_file(profile_path, credentials_dir=root))
    child = {name: environment[name] for name in _FORWARDED if name in environment}
    # Never forward arbitrary provider keys, PYTHONPATH or loader/shell overrides.
    child["PYTHONNOUSERSITE"] = "1"
    if mode == "reasoning":
        validate_profile(profile)
        require_model_credential(root, profile)
        found = destination(profile["model"]["providerID"], profile["account_mode"])
        references = [_AGENT_REF]
        if found.runtime == RUNTIME_ANTHROPIC_MESSAGES:
            # Direct Messages API: no harness password or harness token.
            require_api_key_file(root)
            # The child reads the key from the same manager directory at call time.
            child["CREDENTIALS_DIRECTORY"] = str(root)
        else:
            references.append(_HARNESS_REF)
        for field, variable, reference in references:
            if profile.get(field) != variable:
                raise StartupBlocked("unsupported_credential_environment_name")
            child[variable] = token_reference(root, reference)
        private_file(
            root / "prompt", credentials_dir=root
        )  # Runtime enforces prompt digest/length.
        command = [
            sys.executable,
            "-m",
            "tessera_agent.remote_reasoning_runtime",
            "run",
            "--profile",
            str(profile_path),
            "--state-dir",
            str(state_dir),
            "--prompt-file",
            str(root / "prompt"),
        ]
    else:
        if profile.get("control_token_env") != "TESSERA_A2A_CONTROL_TOKEN":
            raise StartupBlocked("unsupported_credential_environment_name")
        if profile.get("database") != str(state_dir / "peer.sqlite3"):
            raise StartupBlocked("peer_database_outside_service_state")
        port = profile.get("listen_port", 8771)
        if type(port) is not int or not 1024 <= port <= 65535:
            raise StartupBlocked("invalid_unprivileged_loopback_peer_port")
        child["TESSERA_A2A_CONTROL_TOKEN"] = token_reference(root, "agent-token")
        # The child re-reads its root-owned profile, accepted only inside this directory.
        child["CREDENTIALS_DIRECTORY"] = str(root)
        # Listener policy is fixed here, never inherited from caller/config.
        command = [
            sys.executable,
            "-m",
            "tessera_control.a2a_peer",
            "--config",
            str(profile_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
    return command, child


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("reasoning", "reasoning-stop", "a2a", "research"))
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if not args.state_dir.is_absolute():
            raise StartupBlocked("absolute_service_state_required")
        refuse_forbidden_environment(dict(os.environ))
        if args.mode == "reasoning-stop":
            # Before every credential, admission and profile check: stop starts nothing.
            return reasoning_stop(args.state_dir, dict(os.environ))
        if args.mode == "reasoning":
            # One-shot: an already-closed run exits 0 or 2 before the admission marker is
            # judged (an expired marker must not turn a finished run into a failed unit) and
            # without any credential check. An open or unknown run falls through: an
            # expired or malformed marker still refuses with 78, never weakened.
            try:
                closed_exit = closed_run_exit(args.state_dir, dict(os.environ))
            except Exception:
                # An unreadable profile or journal cannot show the run closed: the admission and
                # credential checks below decide, and each fails closed.
                closed_exit = None
            if closed_exit is not None:
                return closed_exit
            code = admission_refusal(dict(os.environ))
            if code is not None:
                print(f"Tessera reasoning start refused: {code}", file=sys.stderr)
                return 78
        if args.mode == "research":
            # Packaging may expose this fixed entrypoint, but no source manifest
            # or environment switch can substitute for installed admission.
            from .research_service import main as research_main

            # Use only the operator-supplied private manager directory, with the
            # same mapper validation as other modes. No inferred default path.
            reference = credential_root(dict(os.environ)) / "profile"
            return research_main(["--config", str(reference), "--state-dir", str(args.state_dir)])
        command, child = launch_spec(args.mode, args.state_dir, dict(os.environ))
        os.execve(sys.executable, command, child)
    except StartupBlocked as error:
        # Raised only by this package with a fixed code, which names the failed check.
        code = _blocked_code(error)
        print(
            f"Tessera service startup blocked{f' ({code})' if code else ''};"
            " inspect private references and profile.",
            file=sys.stderr,
        )
        return 78
    except Exception:
        # Do not expose parser/decoder/upstream contents or secret-bearing exceptions.
        print(
            "Tessera service startup blocked; inspect private references and profile.",
            file=sys.stderr,
        )
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
