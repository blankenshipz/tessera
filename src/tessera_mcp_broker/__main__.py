"""``python -m tessera_mcp_broker serve --socket PATH [--proxy-url http://127.0.0.1:PORT]``"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from .errors import BrokerError
from .server import BrokerService, serve
from .ssrf import LocalProxy


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tessera_mcp_broker")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("serve", help="serve the broker on a private Unix socket")
    command.add_argument("--socket", required=True, type=Path, help="socket path (mode 0600)")
    command.add_argument(
        "--proxy-url",
        help="loopback egress proxy, as http://127.0.0.1:PORT; without it the broker "
        "connects directly to checked public addresses",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    options = _parser().parse_args(argv)
    try:
        proxy = None
        if options.proxy_url is not None:
            address = options.proxy_url.removeprefix("http://").removesuffix("/")
            proxy = LocalProxy.parse(address)
        # No custody backend is wired in yet, so a request that names a secret is refused.
        asyncio.run(serve(BrokerService(proxy=proxy), options.socket))
    except BrokerError as error:
        print(f"tessera-mcp-broker: {error.code}: {error.message}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
