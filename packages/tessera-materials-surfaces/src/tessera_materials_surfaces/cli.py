"""``materials <surface>``: one verb per surface, printing the route's JSON.

``add_parser`` is declared as the ``tessera.module.cli`` entry point: the host owns the
``tessera materials`` command and its ``--state-dir``, and the verbs go directly under it.
``python -m tessera_materials_surfaces.cli materials`` runs them alone. Each verb sends one GET
to the running control service with the owner's header file. So the answer, the authorization and
the ``materials_module_disabled`` refusal are the route's own. Exit 0 with JSON on stdout, or 2
with ``code: detail`` on stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import SURFACES

DEFAULT_CONTROL_URL = "http://127.0.0.1:8765"
AUTOMATION_LABEL = "tessera-cli:materials-surfaces"
TIMEOUT_SECONDS = 60
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class SurfaceRefused(ValueError):  # noqa: N818 - condition name, as in the peer packages
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def add_parser(subcommands: Any) -> None:
    """Add one verb per surface to ``subcommands``, the host's ``tessera materials`` group."""
    for surface in SURFACES:
        verb = subcommands.add_parser(surface.name, help=surface.help)
        verb.add_argument(
            "--owner-header",
            type=Path,
            required=True,
            help="your private file with one 'Authorization: Bearer ...' line",
        )
        verb.add_argument(
            "--control-url",
            default=DEFAULT_CONTROL_URL,
            help="a loopback http://HOST:PORT origin, or an https:// origin",
        )
        verb.set_defaults(handler=run, surface_entry=surface)


def _origin(value: str) -> str:
    """The origin to send the credential to: plain HTTP stays on this machine."""
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        url = host = port = None
    if (
        not host
        or not (url.scheme == "https" or (url.scheme == "http" and host in _LOOPBACK and port))
        or url.username is not None
        or url.password is not None
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise SurfaceRefused(
            "control_url_invalid", "it must be a loopback http://HOST:PORT or an https:// origin"
        )
    shown = f"[{host}]" if ":" in host else host
    return f"{url.scheme}://{shown}" + (f":{port}" if port else "")


def _authorization(path: Path) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            private = (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and not stat.S_IMODE(info.st_mode) & 0o077
            )
            text = stream.read(65537).decode("ascii").strip() if private else ""
    except (OSError, UnicodeDecodeError):
        raise SurfaceRefused("owner_header_invalid", "the file could not be read") from None
    if not private:
        raise SurfaceRefused(
            "owner_header_invalid", "it must be a private regular file owned by you"
        )
    name, _, value = text.partition(": ")
    if name != "Authorization" or not value.startswith("Bearer ") or not value.isprintable():
        raise SurfaceRefused("owner_header_invalid", "it is not one Authorization: Bearer line")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_arguments: Any) -> None:
        return None


def fetch(control_url: str, owner_header: Path, path: str) -> Any:
    """One GET, with no proxy and no redirect."""
    request = urllib.request.Request(
        _origin(control_url) + path,
        headers={
            "Authorization": _authorization(owner_header),
            "X-Tessera-Automation": AUTOMATION_LABEL,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            raise _refusal(error.code, error.read(65536)) from None
    except OSError as error:
        raise SurfaceRefused("control_unreachable", type(error).__name__) from None
    except ValueError:
        raise SurfaceRefused("control_bad_response", "the answer is not JSON") from None


def _refusal(status: int, body: bytes) -> SurfaceRefused:
    try:
        found = json.loads(body)
        code, detail = found.get("code"), str(found.get("detail"))
    except (ValueError, AttributeError):
        code, detail = None, f"HTTP {status}"
    code = code or "control_refused"
    return SurfaceRefused(code, detail.removeprefix(f"{code}: "))


def run(arguments: argparse.Namespace) -> int:
    path = arguments.surface_entry.path
    try:
        answer = fetch(arguments.control_url, arguments.owner_header, path)
    except SurfaceRefused as error:
        print(str(error), file=sys.stderr)
        return 2
    json.dump(answer, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tessera_materials_surfaces.cli")
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "materials", help="read Materials evidence (read-only)"
    )
    add_parser(command.add_subparsers(dest="surface", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
