"""The control plane's side of the MCP broker socket: one request, one answer.

The broker is the only process that talks to an external MCP server. A request names a sealed
secret and never carries one. ``exchange`` moves one encoded line each way; tests give another.

A ``BrokerFailure`` says whether the operation may have reached the server. ``request_sent`` is
false only when the broker said so itself, or was never given the request. Everything else, a
lost answer included, counts as sent: the caller must not take it for "nothing happened".
"""

from __future__ import annotations

import json
import socket
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

BROKER_UNAVAILABLE = "broker_unavailable"
BROKER_ANSWER_LOST = "broker_answer_lost"
# Above the broker's own limits for a handshake, a listing and one call together.
SOCKET_TIMEOUT = 180.0
MAX_ANSWER_BYTES = 16 * 1024 * 1024 + 1024

Exchange = Callable[[bytes], bytes]


class BrokerFailure(Exception):
    def __init__(
        self, code: str, message: str, *, request_sent: bool, details: Mapping[str, Any] = {}
    ) -> None:
        super().__init__(message)
        self.code, self.message = code, message
        self.request_sent, self.details = request_sent, dict(details)


def unix_exchange(path: Path | str, timeout: float = SOCKET_TIMEOUT) -> Exchange:
    """Exchange lines over the broker's socket, with one connection for each request."""

    def exchange(line: bytes) -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(timeout)
            try:
                channel.connect(str(path))
            except OSError:
                raise BrokerFailure(
                    BROKER_UNAVAILABLE, "the MCP broker is not running", request_sent=False
                ) from None
            channel.sendall(line)
            answer = bytearray()
            while not answer.endswith(b"\n"):
                part = channel.recv(65536)
                if not part or len(answer) > MAX_ANSWER_BYTES:
                    raise ConnectionError("the broker's answer is incomplete")
                answer += part
            return bytes(answer)

    return exchange


class McpBrokerWire:
    def __init__(self, exchange: Exchange) -> None:
        self._exchange = exchange

    def request(self, operation: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """The result of one broker operation, or ``BrokerFailure``."""
        ident = uuid.uuid4().hex
        line = json.dumps(
            {"id": ident, "op": operation, "params": dict(params)},
            separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode()  # fmt: skip
        try:
            answer = json.loads(self._exchange(line + b"\n"))
            if answer["id"] != ident:
                raise ValueError("the answer is to another request")
            if answer["ok"] is True:
                result = answer["result"]
                if not isinstance(result, dict):
                    raise ValueError("the result is not an object")
                return result
            error = answer["error"]
            failure = BrokerFailure(
                str(error["code"]),
                str(error["message"]),
                request_sent=error["request_sent"] is not False,
                details=error.get("details") or {},
            )
        except BrokerFailure:
            raise
        except (OSError, KeyError, TypeError, ValueError):
            raise BrokerFailure(
                BROKER_ANSWER_LOST, "the MCP broker gave no readable answer", request_sent=True
            ) from None
        raise failure


__all__ = ["BrokerFailure", "Exchange", "McpBrokerWire", "unix_exchange"]
