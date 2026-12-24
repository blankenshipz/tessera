"""Opt-in live check of the outbound MCP broker against one real HTTPS MCP server.

Never collected by pytest or CI. It contacts the endpoint you name, once, without retries: one
handshake and one ``tools/list``. With ``--call-tool`` it lists the tools again, as the broker does
before every call, and then calls that one tool once. The call can have real effects.

A token comes from ``--token-file`` (yours, no access for group or others) or ``--token-stdin``.
There is no option for a token on the command line. The JSON summary has no token, no tool
description and no result text.

Exit codes: 0 when everything asked for succeeded, 1 when the broker refused or the tool reported
an error, 2 for a wrong command line or an unusable token source.

    python dev/mcp_broker_live_harness.py --endpoint https://mcp.example.com/mcp \\
        --connector-id example --token-file ./token --proxy-url http://127.0.0.1:8118
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx

from tessera_mcp_broker import (
    DEFAULT_TIMEOUT,
    BrokerError,
    ConnectorEndpoint,
    ConnectorSnapshot,
    InvalidEndpoint,
    LocalProxy,
    McpBrokerClient,
    SecretToken,
    connector_slug,
    scan_for_token_echo,
)

MAX_TOKEN_BYTES = 16 * 1024
MAX_TIMEOUT = 60.0
PRINCIPAL_KIND = "service_account"


class UsageError(Exception):
    """A wrong command line or token source. The message never quotes what was given."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's message quotes the arguments, and one of them could be a token.
        self.print_usage(sys.stderr)
        self.exit(
            2,
            f"{self.prog}: error: invalid arguments (not repeated here, in case one is a token);"
            " a token is read from --token-file or --token-stdin only\n",
        )


def _timeout(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds <= MAX_TIMEOUT:  # also refuses nan
        raise ValueError
    return seconds


def _arguments(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError
    return parsed


def build_parser() -> argparse.ArgumentParser:
    # No abbreviations: "--token" must not be read as the start of another option.
    parser = _Parser(
        prog="mcp_broker_live_harness.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--endpoint", required=True, help="https URL, port 443, no query")
    parser.add_argument("--connector-id", required=True)
    parser.add_argument("--connector-slug", help="used in tool names (default: the connector id)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--token-file", type=Path, help="bearer token file, mode 0600 or 0400")
    source.add_argument("--token-stdin", action="store_true", help="read the token from a pipe")
    parser.add_argument(
        "--proxy-url", help="loopback egress proxy; without it the harness connects directly"
    )
    parser.add_argument("--call-tool", metavar="EXPOSED_NAME", help="call this one tool once")
    parser.add_argument("--args-json", type=_arguments, help="JSON object, with --call-tool only")
    parser.add_argument(
        "--timeout",
        type=_timeout,
        default=DEFAULT_TIMEOUT,
        help=f"seconds per exchange, at most {MAX_TIMEOUT:g} (default: {DEFAULT_TIMEOUT:g})",
    )
    return parser


def _secret(raw: bytes) -> SecretToken:
    if len(raw) > MAX_TOKEN_BYTES:
        raise UsageError("the token is too long")
    try:
        return SecretToken(raw.decode("ascii").strip())
    except (UnicodeDecodeError, BrokerError):
        raise UsageError("the token source does not hold one usable bearer token") from None


def read_token_file(path: Path) -> SecretToken:
    try:
        # O_NONBLOCK: opening a FIFO must not hang before it can be refused.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise UsageError("the token file cannot be opened (a symbolic link is refused)") from None
    with os.fdopen(descriptor, "rb") as source:
        status = os.fstat(source.fileno())  # the open file, not whatever the path names later
        if not stat.S_ISREG(status.st_mode):
            raise UsageError("the token file is not a regular file")
        if status.st_uid not in (0, os.geteuid()):
            raise UsageError("the token file belongs to another user")
        if status.st_mode & 0o077:
            raise UsageError("the token file is open to group or others; use mode 0600")
        return _secret(source.read(MAX_TOKEN_BYTES + 1))


def read_token(options: argparse.Namespace) -> SecretToken | None:
    if options.token_file is not None:
        return read_token_file(options.token_file)
    if options.token_stdin:
        if sys.stdin.isatty():
            raise UsageError("--token-stdin needs a pipe; a terminal would show the token")
        return _secret(sys.stdin.buffer.read(MAX_TOKEN_BYTES + 1))
    return None


def parse_endpoint(value: str) -> ConnectorEndpoint:
    """The broker's own checks, and no query: that is another place where a key could be."""
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        raise InvalidEndpoint("the endpoint is not a valid URL") from None
    if parts.scheme != "https":  # before the allowlist, so that the message names the cause
        raise InvalidEndpoint("the endpoint must use https")
    if "?" in value:
        raise InvalidEndpoint("the harness takes no query in the endpoint; it could hold a key")
    return ConnectorEndpoint.parse(value, [f"{host}:443"])


def parse_proxy(value: str | None) -> LocalProxy | None:
    if value is None:
        return None
    if not value.startswith("http://"):
        raise InvalidEndpoint("the proxy URL is http://127.0.0.1:PORT")
    return LocalProxy.parse(value.removeprefix("http://").removesuffix("/"))


def _snapshot_summary(snapshot: ConnectorSnapshot) -> dict[str, Any]:
    return {
        "module_id": snapshot.module_id,
        "protocol_version": snapshot.protocol_version,
        "server_name": snapshot.server_info["name"],
        "server_version": snapshot.server_info["version"],
        "snapshot_sha256": snapshot.snapshot_sha256,
        "upstream_catalog_sha256": snapshot.upstream_catalog_sha256,
        "tools": [
            {
                "upstream_name": tool.upstream_name,
                "exposed_name": tool.exposed_name,
                "status": tool.status,
                "tool_sha256": tool.tool_sha256,
            }
            for tool in snapshot.tools
        ],
    }


async def run(
    options: argparse.Namespace,
    endpoint: ConnectorEndpoint,
    proxy: LocalProxy | None,
    token: SecretToken | None,
    summary: dict[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Fill ``summary`` step by step, so a refusal keeps what was learned before it.

    ``transport`` exists for tests. No option sets it.
    """
    async with McpBrokerClient(
        endpoint,
        connector_id=options.connector_id,
        connector=options.connector_slug or options.connector_id,
        token=token,
        proxy=proxy,
        timeout=options.timeout,
        transport=transport,
    ) as client:
        snapshot = await client.capture_snapshot()
        summary["snapshot"] = _snapshot_summary(snapshot)
        if options.call_tool is None:
            return
        result = await client.call_tool(
            snapshot, options.call_tool, options.args_json or {}, principal_kind=PRINCIPAL_KIND
        )
        text = result.payload["content"].encode("utf-8")
        summary["call"] = {
            "exposed_name": options.call_tool,
            "is_error": result.is_error,
            "truncated": result.truncated,
            "dropped_items": result.dropped_items,
            "content_bytes": len(text),
            "content_sha256": hashlib.sha256(text).hexdigest(),
            "tools_changed": result.tools_changed,
        }
        if result.is_error:
            summary["status"] = "tool_error"


def main(
    argv: Sequence[str] | None = None, *, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    parser = build_parser()
    options = parser.parse_args(argv)
    if options.args_json is not None and options.call_tool is None:
        parser.error("--args-json needs --call-tool")
    summary: dict[str, Any] = {"status": "ok"}
    token = None
    try:
        # Everything local is checked before the token is read or a connection is opened.
        endpoint, proxy = parse_endpoint(options.endpoint), parse_proxy(options.proxy_url)
        connector_slug(options.connector_slug or options.connector_id)
        token = read_token(options)
        summary |= {
            "endpoint_host": endpoint.host,
            "egress": "direct" if proxy is None else "proxy",
            "authenticated": token is not None,
        }
        asyncio.run(run(options, endpoint, proxy, token, summary, transport=transport))
    except UsageError as error:
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 2
    except BrokerError as error:
        summary |= {"status": "refused", "error": error.as_dict()}
    output = json.dumps(summary, indent=2, sort_keys=True)  # ASCII: names are untrusted text
    try:
        # The broker has scanned every answer already. This also covers the options.
        scan_for_token_echo(output, [] if token is None else [token])
    except BrokerError:
        print(f"{parser.prog}: error: the summary would show the token", file=sys.stderr)
        return 1
    print(output)
    return 0 if summary["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
