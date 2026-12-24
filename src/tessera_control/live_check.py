"""Shared parts of the read-only smoke checks (``tessera api check``, ``tessera mcp check``):
the report and a bounded, GET-only HTTP probe.

Nothing here prints a token, a header, a path or a response body. Text that came from a server
passes through ``clean`` before it reaches a message.
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

Status = Literal["PASS", "WARN", "FAIL"]
NAMES_SHOWN = 12
SECRET_PREFIX = 16  # this much of a secret is enough to redact what follows it
SECRET_TAIL = 4  # as is this much of one where ``clean`` cut the text
CUT = "..."


def clean(value: Any, limit: int = 80) -> str:
    """Server-provided text made safe for a terminal: printable ASCII only, bounded."""
    text = "".join(c if 32 <= ord(c) < 127 else "?" for c in str(value)[: limit + 1])
    return text if len(text) <= limit else text[:limit] + CUT


@dataclass(frozen=True)
class Check:
    id: str
    status: Status
    message: str
    hint: str | None = None
    names: tuple[str, ...] = ()  # appended to the message; the text output shows the first few

    def text(self, limit: int | None = None) -> str:
        if not self.names:
            return self.message
        shown = self.names if limit is None else self.names[:limit]
        rest = len(self.names) - len(shown)
        more = f" (+{rest} more; --json lists all)" if rest else ""
        return f"{self.message}: {', '.join(shown)}{more}"


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)  # scrubbed from everything rendered

    def _add(
        self, status: Status, id: str, message: str, hint: str | None, names: Iterable[str]
    ) -> None:
        self.checks.append(Check(id, status, message, hint, tuple(clean(n, 200) for n in names)))

    def passed(self, id: str, message: str) -> None:
        self._add("PASS", id, message, None, ())

    def warn(self, id: str, message: str, hint: str, names: Iterable[str] = ()) -> None:
        self._add("WARN", id, message, hint, names)

    def fail(self, id: str, message: str, hint: str, names: Iterable[str] = ()) -> None:
        self._add("FAIL", id, message, hint, names)

    def count(self, status: Status) -> int:
        return sum(check.status == status for check in self.checks)

    @property
    def ok(self) -> bool:
        return self.count("FAIL") == 0

    def _scrub(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
            # ``clean`` may have cut the secret short, at any length.
            if len(secret) > SECRET_PREFIX:
                text = re.sub(re.escape(secret[:SECRET_PREFIX]) + r"[!-~]*", "[redacted]", text)
            for length in range(min(len(secret) - 1, SECRET_PREFIX), SECRET_TAIL - 1, -1):
                text = text.replace(secret[:length] + CUT, "[redacted]" + CUT)
        return text

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [
                {
                    "id": check.id,
                    "status": check.status,
                    "message": self._scrub(check.text()),
                    "hint": None if check.hint is None else self._scrub(check.hint),
                }
                for check in self.checks
            ],
            "summary": {
                "pass": self.count("PASS"),
                "warn": self.count("WARN"),
                "fail": self.count("FAIL"),
            },
        }

    def render(self) -> str:
        width = max((len(check.id) for check in self.checks), default=0)
        lines = []
        for check in self.checks:
            text = self._scrub(check.text(NAMES_SHOWN))
            lines.append(f"{check.status}  {check.id:<{width}}  {text}")
            if check.hint is not None:
                lines.append(f"      hint: {self._scrub(check.hint)}")
        verdict = "ok" if self.ok else "failed"
        warnings = self.count("WARN")
        lines.append(
            f"Result: {verdict} ({self.count('PASS')} passed, "
            f"{warnings} warning{'' if warnings == 1 else 's'}, {self.count('FAIL')} failed)"
        )
        return "\n".join(lines)


class ProbeError(Exception):
    """A request or reply that is not usable. ``message`` and ``hint`` are safe to print;
    ``reached`` is false when no HTTP reply arrived at all."""

    def __init__(self, message: str, hint: str, *, reached: bool = True):
        super().__init__(message)
        self.message, self.hint, self.reached = message, hint, reached


def parse_json(body: bytes | str) -> Any:
    """Strict JSON (no NaN or Infinity). ValueError, without the text, for anything else."""

    def refuse(_: str) -> None:
        raise ValueError

    try:
        return json.loads(body, parse_constant=refuse)
    except (ValueError, RecursionError):
        raise ValueError("not valid JSON") from None


@dataclass(frozen=True)
class Reply:
    status: int
    headers: httpx.Headers
    body: bytes

    def json(self) -> Any:
        """The JSON body, or a ProbeError for a redirect, another media type or a broken body."""
        if 300 <= self.status < 400:
            raise ProbeError(
                f"HTTP {self.status} redirect (not followed)",
                "Give --control-url the final origin of the control API; a proxy or login page "
                "may be answering instead.",
            )
        kind = self.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind != "application/json" and not kind.endswith("+json"):
            raise ProbeError(
                f"HTTP {self.status} with content type {clean(kind) or 'missing'!r}, not JSON",
                "Something other than the Tessera control API may be listening; check "
                "--control-url and any proxy in front of it.",
            )
        try:
            return parse_json(self.body)
        except ValueError:
            raise ProbeError(
                f"HTTP {self.status} with a body that is not valid JSON ({len(self.body)} bytes)",
                "Check --control-url and any proxy that may rewrite or truncate replies.",
            ) from None


class Probe:
    """GET-only client for one origin. ``timeout`` is one deadline over connect, headers and the
    whole body, so a server that trickles bytes cannot extend it."""

    def __init__(
        self,
        origin: str,
        *,
        timeout: float,
        max_bytes: int,
        ca_file: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._origin, self._timeout, self._max_bytes = origin.rstrip("/"), timeout, max_bytes
        self._transport, self._clock = transport, clock
        # OSError (ssl.SSLError included) when the bundle is missing or not PEM.
        self._verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(ca_file)) if ca_file is not None else True
        )

    def get(self, path: str, *, token: str | None = None, destination: str | None = None) -> Reply:
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "tessera-check",
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if destination is not None:
            headers["X-Agent-Destination"] = destination
        outcome: list[Reply | Exception] = []
        deadline = self._clock() + self._timeout

        def work() -> None:
            try:
                outcome.append(self._get(path, headers, deadline))
            except Exception as error:  # noqa: BLE001 - classified in the calling thread
                outcome.append(error)

        # httpx bounds each socket operation, not the request, and cannot bound a name lookup.
        # A daemon thread lets the caller give up on time; _get stops itself soon after.
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(self._timeout)
        result = outcome[0] if outcome else httpx.ReadTimeout("deadline")
        if isinstance(result, Reply):
            return result
        raise self._failure(result) from None

    def _get(self, path: str, headers: dict[str, str], deadline: float) -> Reply:
        with (
            httpx.Client(
                follow_redirects=False,
                trust_env=False,
                timeout=self._timeout,
                verify=self._verify,
                transport=self._transport,
            ) as client,
            client.stream("GET", self._origin + path, headers=headers) as response,
        ):
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ProbeError(
                    f"HTTP {response.status_code} with a compressed body that was not requested",
                    "A proxy may be rewriting replies; check the control API directly.",
                )
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > self._max_bytes:
                    raise ProbeError(
                        f"HTTP {response.status_code} with a body over {self._max_bytes} bytes "
                        "(reading stopped)",
                        "Check that --control-url is the control API, or raise --max-bytes.",
                    )
                body += chunk
                if self._clock() > deadline:
                    raise httpx.ReadTimeout("deadline")
            return Reply(response.status_code, response.headers, bytes(body))

    def _failure(self, error: Exception) -> ProbeError:
        """A fixed message for each failure; the exception's own text is never used."""
        if isinstance(error, ProbeError):
            return error
        if isinstance(error, httpx.TimeoutException):
            return ProbeError(
                f"no complete reply within {self._timeout:g}s",
                "Check that the control API is running and reachable, or raise --timeout.",
                reached=False,
            )
        causes: list[BaseException] = []
        current: BaseException | None = error
        while current is not None and current not in causes:
            causes.append(current)
            current = current.__cause__ or current.__context__
        if any(isinstance(cause, ssl.SSLError) for cause in causes):
            message = "the TLS connection failed"
            hint = "Check the server's certificate and name; use --ca-file for a private CA."
        elif any(isinstance(cause, socket.gaierror) for cause in causes):
            message, hint = "the host name does not resolve", "Check --control-url and DNS."
        elif isinstance(error, httpx.ConnectError):
            message = "the connection was refused or failed"
            hint = "Start the control API (tessera serve) or correct --control-url."
        else:
            message = f"the request failed ({type(error).__name__})"
            hint = "Check that --control-url is an HTTP server and see the control API's log."
        return ProbeError(message, hint, reached=False)


def describe(names: Sequence[str]) -> str:
    return ", ".join(clean(name) for name in names) or "none"
