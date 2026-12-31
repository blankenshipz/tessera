"""Commands that send one JSON document to a control route and act on its verdict.

``tessera fidelity-cascade``, ``adaptive-series``, ``experience-batch`` and ``compute-profile``
share this module. The control plane checks every value. The client is
``owner_ops_cli.run_control_call``, so requests, idempotency keys, automation labels and JSON output
are those of ``tessera owner``, with these differences:

* the request comes from ``--request FILE`` (``-`` for stdin), and a field option replaces the same
  field of that document;
* a check answers 200 even when it refuses, so the exit code follows ``valid``, ``accepted`` or
  ``verified``: 0 only for true, 1 for a refusal by verdict or by status, 2 for unusable arguments;
* every refusal is also one ``refused: CODE: detail`` line on stderr;
* ``--control-url`` defaults to ``$TESSERA_CONTROL_URL`` when it is set.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .cli_ux import describe_error, print_hint, print_message, status_hint
from .owner_ops_cli import Call, InputError, connection_options, run_control_call, transport_class

CONTROL_URL_ENV = "TESSERA_CONTROL_URL"
VERDICTS = ("valid", "accepted", "verified")
# A set can hold 20,000 candidates, and a refusal can name each of them.
ANSWER_BYTES = 64 * 1024 * 1024
REFUSAL_BYTES = 16 * 1024 * 1024

# (body field, help); the option is the field's name with dashes.
Field = tuple[str, str]


def _option(field: str) -> str:
    return "--" + field.replace("_", "-")


def request_command(
    actions: argparse._SubParsersAction,
    name: str,
    text: str,
    *,
    files: tuple[Field, ...] = (),
    texts: tuple[Field, ...] = (),
    write: bool = False,
    body: bool = True,
) -> argparse.ArgumentParser:
    """Add a verb of one project route; ``build_body`` reads the options it adds."""
    command = actions.add_parser(name, help=text)
    command.add_argument("--project-id", required=True)
    if body:
        # Without field options the document is the only way to say anything.
        command.add_argument(
            "--request",
            metavar="FILE",
            required=not (files or texts),
            help="JSON file with the request body, or - for stdin",
        )
    for field, about in files:
        command.add_argument(
            _option(field),
            dest=f"file_{field}",
            metavar="FILE",
            help=f"JSON file, or - for stdin: {about}",
        )
    for field, about in texts:
        command.add_argument(_option(field), dest=f"text_{field}", help=about)
    connection_options(command, write=write)
    url = os.environ.get(CONTROL_URL_ENV)
    if url:
        command.set_defaults(control_url=url)
    return command


def _document(option: str, path: str) -> Any:
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        return json.loads(text)
    except RecursionError:
        raise InputError(f"{option}: the JSON is nested too deeply") from None
    except (OSError, ValueError) as error:
        raise InputError(f"{option}: {describe_error(error)}") from None


def build_body(arguments: argparse.Namespace) -> dict[str, Any]:
    """The ``--request`` document with each given field option put in its place."""
    given = {name: value for name, value in vars(arguments).items() if value is not None}
    files = {
        name.removeprefix("file_"): path for name, path in given.items() if name[:5] == "file_"
    }
    sources = [path for path in (arguments.request, *files.values()) if path == "-"]
    if len(sources) > 1:
        raise InputError("only one option can read stdin")
    body = {} if arguments.request is None else _document("--request", arguments.request)
    if not isinstance(body, dict):
        raise InputError("--request: the document must be a JSON object")
    for field, path in files.items():
        body[field] = _document(_option(field), path)
    body.update(
        {name.removeprefix("text_"): text for name, text in given.items() if name[:5] == "text_"}
    )
    if not body:
        raise InputError("give the request with --request or its field options")
    return body


def _printable(value: Any) -> str:
    """One line of a refusal; its text can repeat names that came from a request."""
    return "".join(char if char.isprintable() else "?" for char in str(value))[:500]


def _explain_invalid(body: dict[str, Any] | None, model: Any) -> None:
    """Name the fields behind a 422, which the service answers without naming any."""
    from pydantic import ValidationError

    try:
        model.model_validate_json(json.dumps(body))
    except ValidationError as error:
        print_message(f"invalid request: {_printable(describe_error(error))}")


def judge(call: Call, status: int, response: Any, model: Callable[[], Any] | None = None) -> bool:
    """Whether the answer is a yes; each refusal in it goes to stderr."""
    answer: Mapping[str, Any] = response if isinstance(response, dict) else {}
    if not 200 <= status < 300:
        print_message(
            f"refused: {_printable(answer.get('code', f'http_{status}'))}: "
            f"{_printable(answer.get('detail', 'no readable answer'))}"
        )
        if status == 422 and model is not None:
            _explain_invalid(call.body, model())
        elif status != 409:  # a coded conflict says more than the general hint would
            print_hint(status_hint(status))
        return False
    if answer and all(answer.get(name, True) is True for name in VERDICTS):
        return True
    for item in answer.get("refusals") or ():
        text = item.get("detail", item.get("message"))
        print_message(f"refused: {_printable(item.get('code'))}: {_printable(text)}")
    return False


def run_request(
    arguments: argparse.Namespace,
    command: str,
    build: Callable[[argparse.Namespace], Call],
    *,
    model: Callable[[], Any] | None = None,
    transport_factory: Any = None,
) -> int:
    """Send one request; ``model`` loads the route's body model, only to explain a 422."""
    return run_control_call(
        arguments,
        command,
        build,
        transport_factory or transport_class(ANSWER_BYTES, REFUSAL_BYTES),
        judge=lambda call, status, response: judge(call, status, response, model),
    )
