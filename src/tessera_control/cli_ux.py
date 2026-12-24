"""One style for what the ``tessera`` commands say to a person: help, errors, hints, empty lists.

Rules every caller relies on:

* stdout stays the command's result. Hints go to stderr, as a ``hint:`` line or, where a command
  already reports its errors as one JSON object, as an added ``hint`` key;
* a hint after a *successful* command is shown only when stdout is a terminal, except where the
  success is probably not what was meant (a mistyped state directory, an unreadable list);
* nothing here prints a header, a token or a rejected input value.

``TESSERA_DEBUG=1`` turns the short error of ``guard`` back into the full traceback. ``sys.stdout``
is None when the command was started with stdout closed; nothing here may assume otherwise.
``sys.stderr`` is None in the same way, and ``print(file=None)`` and argparse's ``print_help(None)``
then write to stdout: ``print_message`` is the way to write a message to stderr.
"""

from __future__ import annotations

import argparse
import difflib
import http.client
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEBUG_ENV = "TESSERA_DEBUG"
_DATABASE_NAME = "tessera.sqlite3"  # store.DATABASE_NAME, without importing the store for --help

# Help for the options most commands share; used only where a command gives none of its own.
_COMMON_HELP = {
    "--state-dir": "control state directory, as created by `tessera init`",
    "--owner-header": "private (0600) owner header file, usually STATE_DIR/owner.header",
    "--control-url": "loopback origin of the running control service (default: %(default)s)",
    "--project-id": "id of the project to work in",
    "--campaign-id": "campaign id, as shown by `tessera campaign list`",
    "--rationale": "why, recorded with the decision",
    "--reason": "why, recorded with the action",
    "--idempotency-key": "reuse only to retry the identical request",
}


# --- help ------------------------------------------------------------------------------------


class HelpFormatter(argparse.HelpFormatter):
    """Wraps prose as usual but keeps text that has its own line breaks (examples) as written."""

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        if "\n" in text:
            return "\n".join(indent + line for line in text.splitlines())
        return super()._fill_text(text, width, indent)


class _Subcommands(argparse._SubParsersAction):
    """A subcommand without a description shows its one-line help at the top of ``--help``."""

    def add_parser(self, name: str, **kwargs: Any) -> Any:
        text = kwargs.get("help")
        if text and text is not argparse.SUPPRESS and not kwargs.get("description"):
            text = text.replace("%%", "%")
            kwargs["description"] = text[:1].upper() + text[1:] + ("" if text[-1] in ".)" else ".")
        return super().add_parser(name, **kwargs)


class TesseraParser(argparse.ArgumentParser):
    """argparse with next steps. Subparsers inherit this class; usage errors keep their code."""

    usage_exit_code = 2

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", HelpFormatter)
        super().__init__(*args, **kwargs)
        self.register("action", "parsers", _Subcommands)

    def add_argument(self, *names: Any, **kwargs: Any) -> argparse.Action:
        if "help" not in kwargs:
            text = next((_COMMON_HELP[n] for n in names if n in _COMMON_HELP), None)
            if text is not None:
                kwargs["help"] = text
        return super().add_argument(*names, **kwargs)

    def _subcommands(self) -> argparse._SubParsersAction | None:
        return next((a for a in self._actions if isinstance(a, argparse._SubParsersAction)), None)

    def _selected(self, namespace: argparse.Namespace) -> argparse.ArgumentParser:
        """The innermost subcommand's parser, so an error names the command that was typed."""
        found: argparse.ArgumentParser = self
        while isinstance(found, TesseraParser):
            action = found._subcommands()
            chosen = None if action is None else getattr(namespace, action.dest, None)
            if action is None or not isinstance(chosen, str) or chosen not in action.choices:
                break
            found = action.choices[chosen]
        return found

    def parse_args(self, args: Any = None, namespace: Any = None) -> Any:
        parsed, extra = self.parse_known_args(args, namespace)
        if extra:
            self._selected(parsed).error("unrecognized arguments: " + " ".join(extra))
        return parsed

    def error(self, message: str) -> Any:
        action = self._subcommands()
        hint = f"run `{self.prog} --help` for the options and examples"
        if action is not None and message.endswith(f"arguments are required: {action.dest}"):
            if sys.stderr is not None:
                self.print_help(sys.stderr)
            print_message("")
            hint = f"choose one of the commands above, then `{self.prog} <command> --help`"
        else:
            wrong = re.search(r"invalid choice: '([^']*)' \(choose from (.*)\)$", message)
            unnamed = wrong is None or action is None or action.dest not in message
            if unnamed and sys.stderr is not None:
                self.print_usage(sys.stderr)
            if wrong is not None:
                choices = [c.strip().strip("'") for c in wrong[2].split(",")]
                close = difflib.get_close_matches(wrong[1], choices, n=1)
                if close:
                    hint = f"did you mean `{close[0]}`? " + hint
        print_message(f"{self.prog}: error: {message}")
        print_hint(hint)
        raise SystemExit(self.usage_exit_code)


def add_examples(command: argparse.ArgumentParser, *examples: str) -> None:
    """Runnable examples below ``--help``, one per line, whatever parser class is in use."""
    examples_text = "examples:\n" + "\n".join(f"  {line}" for line in examples)
    # Keep an epilog the command already set (deploy-check states its exit statuses there).
    command.epilog = f"{command.epilog}\n\n{examples_text}" if command.epilog else examples_text
    command.formatter_class = HelpFormatter


# --- hints -----------------------------------------------------------------------------------


def print_message(text: str) -> None:
    """One message to stderr; dropped when stderr is closed, so stdout stays the result."""
    if sys.stderr is not None:
        print(text, file=sys.stderr)


def print_hint(text: str | None) -> None:
    if text:
        print_message(f"hint: {text}")


def interactive_hint(text: str | None) -> None:
    """A hint after a success: only for a person at a terminal, never into a script's stderr."""
    if text and sys.stdout is not None and sys.stdout.isatty():
        print_hint(text)


def error_line(payload: dict[str, Any], hint: str | None) -> str:
    """A command's one-line JSON error object, with the next step added when there is one."""
    return json.dumps({**payload, "hint": hint} if hint else payload, sort_keys=True)


def state_hint(state_dir: Any) -> str | None:
    """What to do when ``state_dir`` holds no control database; None when it does."""
    try:
        if (Path(state_dir) / _DATABASE_NAME).is_file():
            return None
    except (OSError, ValueError, TypeError):
        pass
    return (
        f"no control database ({_DATABASE_NAME}) in --state-dir; check the path, or create a "
        "new state directory with `tessera init --state-dir DIR`"
    )


def status_hint(status: Any) -> str | None:
    """The next step for a control API refusal, by HTTP status."""
    if not isinstance(status, int):
        return None
    if status >= 500:
        return (
            "the control service is busy or failed; retry (a write with the same "
            "--idempotency-key), then check the `tessera serve` output"
        )
    return {
        401: "the credential was not accepted; pass the header file of this control service's "
        "own state directory",
        403: "this credential may not do that; use one with the needed permission, such as "
        "the owner header",
        404: "nothing here has that id; check it, and that --control-url is the right service",
        409: "the record changed or is not in a state that allows this; read it again and retry "
        "with its current revision or digest",
        422: "the control service rejected a field; the response body names it",
    }.get(status)


def transport_hint(kind: str | None) -> str | None:
    """The next step for a control call that got no usable answer (``ReviewError.kind``)."""
    if kind == "refused":
        return (
            "start it with `tessera serve --state-dir DIR --port 8765`, or point --control-url "
            "at the running service"
        )
    if kind == "timeout":
        return "set TESSERA_CLI_TIMEOUT_SECONDS (5-300) to wait longer"
    if kind in {"unreachable", "bad_body"}:
        return "check that --control-url is the Tessera control service, not another program"
    return None


def review_hint(error: Exception) -> str | None:
    """The next step for a ``ReviewError``: a transport failure or a refused header file/URL."""
    hint = transport_hint(getattr(error, "kind", None))
    if hint is not None:
        return hint
    text = str(error)
    if "header" in text.lower():
        if "private" in text:
            return "run `chmod 600` on the header file; it must be yours and not a symlink"
        if "malformed" in text:
            return "the file must hold one line, `Authorization: Bearer TOKEN`"
        return "check the header file's path; `tessera init` writes STATE_DIR/owner.header"
    if "control url" in text.lower():
        return "use the form http://127.0.0.1:8765"
    return None


# --- errors ----------------------------------------------------------------------------------


def describe_error(error: BaseException) -> str:
    """One short line for a common user error; never the rejected value itself."""
    listed = getattr(error, "errors", None)
    if type(error).__name__ == "ValidationError" and callable(listed):
        problems = [
            ".".join(str(part) for part in item.get("loc", ())) + f": {item.get('msg')}"
            for item in listed()
        ]
        more = f" (and {len(problems) - 3} more)" if len(problems) > 3 else ""
        return "; ".join(problems[:3]) + more
    if isinstance(error, json.JSONDecodeError):
        return f"not valid JSON: {error.msg} at line {error.lineno} column {error.colno}"
    if isinstance(error, UnicodeError):
        return "not valid UTF-8 text"
    if isinstance(error, KeyError):
        return f"missing field {error}"
    if isinstance(error, OSError) and error.strerror:
        return error.strerror + (f": {error.filename}" if error.filename else "")
    text = str(error).strip()
    return text.splitlines()[0][:500] if text else type(error).__name__


def error_hint(error: BaseException, state_dir: Any = None) -> str | None:
    """The next step for a local (file, database, input) error."""
    if state_dir is not None:
        missing = state_hint(state_dir)
        if missing:
            return missing
    if isinstance(error, PermissionError):
        return "run as the user that owns the path, or fix its permissions"
    if isinstance(error, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return "check the path for a typo, and that its parent directory exists"
    if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        return "another process is using the control database; retry, or stop that process"
    return None


def print_failure(label: str, error: BaseException, state_dir: Any = None) -> int:
    """``LABEL failed: ...`` plus the next step; returns the exit code 1."""
    print_message(f"{label} failed: {describe_error(error)}")
    print_hint(error_hint(error, state_dir))
    return 1


def _debug() -> bool:
    return os.environ.get(DEBUG_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def guard(label: str, call: Callable[[], int], *, expected: tuple[type[Exception], ...]) -> int:
    """Run one command; a user error that nothing below handled becomes a short message, exit 1.

    Only the common user-error types are caught: any other exception, a ``KeyError`` too, is a
    defect and keeps its traceback. Debug mode catches none of them; an interrupt and a closed
    pipe are handled either way."""
    caught: tuple[type[Exception], ...] = ()
    if not _debug():
        caught = (ValueError, OSError, sqlite3.Error, http.client.HTTPException, *expected)
    try:
        code = call()
        if sys.stdout is not None:
            sys.stdout.flush()
        return code
    except KeyboardInterrupt:
        print_message(f"\n{label}: interrupted")
        return 130
    except BrokenPipeError:
        # The reader (`| head`) went away. Python would complain again when it flushes at exit.
        if sys.stdout is not None:
            try:
                os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            except (OSError, ValueError):
                pass
        return 1
    except caught as error:
        print_message(f"{label} failed: {describe_error(error)}")
        print_hint(
            error_hint(error)
            or f"run `{label} --help`, or set {DEBUG_ENV}=1 to see the full traceback"
        )
        return 1
