"""Endpoint checks and the resolve-then-pin transport.

Direct mode resolves the name once per connection, refuses it if ANY address is not public, and
dials only the addresses it checked. TLS still names and verifies the original host, so a
rebinding resolver gains nothing.

Proxy mode sends ``CONNECT host:443`` to a proxy on loopback. ``tessera_worker.egress_proxy``
then does the same resolve, check and pin itself, and the broker needs no DNS or outside route.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import ssl
import time
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from tessera_worker.egress_proxy import Resolver, default_resolver, is_public_address

from ._json import sha256_json
from .errors import (
    ConnectFailed,
    EgressDenied,
    EndpointNotAllowlisted,
    InvalidEndpoint,
    RedirectRefused,
    ResolveFailed,
    SsrfBlocked,
)

HTTPS_PORT = 443
MAX_ALLOWLIST_ENTRIES = 32
MAX_URL_LENGTH = 2048
MAX_PROXY_HEAD_BYTES = 8 * 1024
DEFAULT_CONNECT_TIMEOUT = 10.0
MIN_ATTEMPT_SECONDS = 1.0
SEND_STATE = "tessera_send_state"

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_URL_TEXT = re.compile(r"[!-~]+")


# --- Endpoint and allowlist --------------------------------------------------------------------


def _dns_name(value: Any) -> str:
    """The lower-cased DNS name, or a refusal. IP literals in any spelling are not names."""
    if not isinstance(value, str) or not 1 <= len(value) <= 253:
        raise InvalidEndpoint("the host must be a DNS name")
    name = value.lower()
    labels = name.split(".")
    if len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels):
        raise InvalidEndpoint("the host must be a fully qualified DNS name in ASCII form")
    # Resolvers read "127.1" and "0x7f.1" as addresses. No public top-level name is a number.
    if labels[-1].isdigit() or re.fullmatch(r"0x[0-9a-f]*", labels[-1]):
        raise InvalidEndpoint("the host must be a DNS name, not an IP address")
    return name


@dataclass(frozen=True, order=True)
class AllowlistEntry:
    host: str
    port: int = HTTPS_PORT

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _dns_name(self.host))
        if type(self.port) is not int or self.port != HTTPS_PORT:
            raise InvalidEndpoint("only port 443 is allowed")


@dataclass(frozen=True)
class EgressAllowlist:
    """1 to 32 exact ``host:port`` pairs, sorted, so entry order never changes the digest."""

    entries: tuple[AllowlistEntry, ...]

    def __post_init__(self) -> None:
        entries = tuple(sorted(self.entries))
        if not 1 <= len(entries) <= MAX_ALLOWLIST_ENTRIES:
            raise InvalidEndpoint(f"an allowlist has 1 to {MAX_ALLOWLIST_ENTRIES} entries")
        if len(set(entries)) != len(entries):
            raise InvalidEndpoint("allowlist entries must be unique")
        object.__setattr__(self, "entries", entries)

    @classmethod
    def parse(cls, values: Iterable[str | Mapping[str, Any]]) -> EgressAllowlist:
        """Read ``"host:port"`` strings or ``{"host", "port"}`` objects."""
        if isinstance(values, str | bytes | Mapping) or not isinstance(values, Iterable):
            raise InvalidEndpoint("an allowlist is a list of host:port entries")
        entries = []
        for value in values:
            if isinstance(value, str):
                host, separator, port = value.rpartition(":")
                if not separator or not re.fullmatch(r"[0-9]{1,5}", port):
                    raise InvalidEndpoint("an allowlist entry is host:port")
                entries.append(AllowlistEntry(host, int(port)))
            elif isinstance(value, Mapping) and set(value) == {"host", "port"}:
                entries.append(AllowlistEntry(value["host"], value["port"]))
            else:
                raise InvalidEndpoint("an allowlist entry is host:port")
            if len(entries) > MAX_ALLOWLIST_ENTRIES:
                break  # __post_init__ refuses it
        return cls(tuple(entries))

    def allows(self, host: str, port: int) -> bool:
        return any(entry.host == host and entry.port == port for entry in self.entries)

    @property
    def hosts(self) -> tuple[str, ...]:
        return tuple(entry.host for entry in self.entries)

    @property
    def sha256(self) -> str:
        return sha256_json([{"host": item.host, "port": item.port} for item in self.entries])


def allowlist_sha256(values: Iterable[str | Mapping[str, Any]]) -> str:
    return EgressAllowlist.parse(values).sha256


@dataclass(frozen=True)
class ConnectorEndpoint:
    """One validated Streamable HTTP URL whose host is in its own allowlist."""

    url: str
    host: str
    allowlist: EgressAllowlist

    @classmethod
    def parse(
        cls, url: str, allowlist: EgressAllowlist | Iterable[str | Mapping[str, Any]]
    ) -> ConnectorEndpoint:
        if not isinstance(allowlist, EgressAllowlist):
            allowlist = EgressAllowlist.parse(allowlist)
        if not isinstance(url, str) or len(url) > MAX_URL_LENGTH or not _URL_TEXT.fullmatch(url):
            raise InvalidEndpoint("the endpoint must be a printable ASCII URL")
        if "\\" in url:
            raise InvalidEndpoint("the endpoint may not contain a backslash")
        if "#" in url:
            raise InvalidEndpoint("the endpoint may not have a fragment")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise InvalidEndpoint("the endpoint is not a valid URL") from None
        if parts.scheme != "https":
            raise InvalidEndpoint("the endpoint must use https")
        if "@" in parts.netloc:
            raise InvalidEndpoint("the endpoint may not contain user information")
        if parts.netloc.endswith(":") or port not in (None, HTTPS_PORT):
            raise InvalidEndpoint("the endpoint must use port 443")
        host = _dns_name(parts.hostname)
        if not allowlist.allows(host, HTTPS_PORT):
            raise EndpointNotAllowlisted("the endpoint host is not in the allowlist")
        query = f"?{parts.query}" if parts.query else ""
        return cls(f"https://{host}{parts.path or '/'}{query}", host, allowlist)


# --- Address checks ----------------------------------------------------------------------------


def is_connectable_address(value: str) -> bool:
    """The shared public-address predicate, narrowed for this broker.

    The predicate admits some translated IPv6 forms that embed a public IPv4 address, and
    multicast. The broker refuses every mapped, NAT64, 6to4 and Teredo address, plus multicast
    and site-local, whatever they embed. NAT64 falls under ``is_reserved``; a mapped address does
    not on newer Pythons, which answer for the embedded address, so it is checked by itself.
    """
    if not is_public_address(value):
        return False
    address = ipaddress.ip_address(value.split("%", 1)[0])
    if address.is_multicast or address.is_reserved or address.is_unspecified:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        embeds_ipv4 = address.ipv4_mapped or address.sixtofour or address.teredo
        return not (address.is_site_local or embeds_ipv4)
    return True


async def resolve_public(
    host: str, port: int, *, resolver: Resolver = default_resolver
) -> list[str]:
    """Every address of ``host``, or a refusal if any one of them is not public."""
    try:
        addresses = list(await resolver(host, port))
    except OSError:  # includes TimeoutError and socket.gaierror
        raise ResolveFailed("the endpoint host could not be resolved") from None
    if not addresses:
        raise ResolveFailed("the endpoint host has no address")
    if not all(is_connectable_address(address) for address in addresses):
        raise SsrfBlocked("the endpoint host resolves to a non-public address")
    return addresses


# --- Connections -------------------------------------------------------------------------------


@dataclass(frozen=True)
class LocalProxy:
    """The egress proxy's address. It must be on loopback."""

    host: str
    port: int

    def __post_init__(self) -> None:
        # Not resolved by name: a changed hosts file must not move the proxy off this machine.
        host = "127.0.0.1" if self.host == "localhost" else self.host
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise InvalidEndpoint("the egress proxy must be on loopback")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise InvalidEndpoint("the egress proxy port is invalid")
        object.__setattr__(self, "host", host)

    @classmethod
    def parse(cls, value: str) -> LocalProxy:
        host, separator, port = value.rpartition(":")
        if not separator or not re.fullmatch(r"[0-9]{1,5}", port):
            raise InvalidEndpoint("the egress proxy address is host:port")
        return cls(host.removeprefix("[").removesuffix("]"), int(port))


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Dials checked addresses, or the local proxy. httpcore starts TLS on what it returns,
    with the original host name for both SNI and certificate verification."""

    def __init__(
        self,
        allowlist: EgressAllowlist,
        proxy: LocalProxy | None,
        resolver: Resolver,
        network: httpcore.AsyncNetworkBackend,
    ) -> None:
        self._allowlist = allowlist
        self._proxy = proxy
        self._resolver = resolver
        self._network = network

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if not self._allowlist.allows(host, port):
            raise EndpointNotAllowlisted("the destination is not in the allowlist")
        limit = DEFAULT_CONNECT_TIMEOUT if timeout is None else timeout
        try:
            async with asyncio.timeout(limit):
                if self._proxy is not None:
                    return await self._tunnel(self._proxy, host, port, limit)
                return await self._direct(host, port, limit)
        except TimeoutError:
            raise ConnectFailed("connecting to the endpoint timed out") from None

    async def _direct(self, host: str, port: int, limit: float) -> httpcore.AsyncNetworkStream:
        deadline = time.monotonic() + limit
        addresses = await resolve_public(host, port, resolver=self._resolver)
        for index, address in enumerate(addresses):
            left = deadline - time.monotonic()
            # An equal share each, so one silent address cannot use up the others' time.
            share = max(left / (len(addresses) - index), MIN_ATTEMPT_SECONDS)
            try:
                return await self._network.connect_tcp(address, port, timeout=share)
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError):
                continue
        raise ConnectFailed("no checked address of the endpoint accepted a connection")

    async def _tunnel(
        self, proxy: LocalProxy, host: str, port: int, limit: float
    ) -> httpcore.AsyncNetworkStream:
        try:
            stream = await self._network.connect_tcp(proxy.host, proxy.port, timeout=limit)
        except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError):
            raise ConnectFailed("the local egress proxy is not reachable") from None
        try:
            target = f"{host}:{port}"
            await stream.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = await stream.read(MAX_PROXY_HEAD_BYTES)
                head += chunk
                if not chunk or len(head) > MAX_PROXY_HEAD_BYTES:
                    raise ConnectFailed("the local egress proxy gave no valid answer")
            status = re.match(rb"HTTP/1\.[01] ([0-9]{3})(?: |\r)", head)
            if status is None or not head.endswith(b"\r\n\r\n"):
                raise ConnectFailed("the local egress proxy gave no valid answer")
            if status[1] == b"403":
                raise EgressDenied("the local egress proxy refused the destination")
            if status[1] != b"200":
                raise ConnectFailed("the local egress proxy could not open the tunnel")
        except (httpcore.NetworkError, httpcore.TimeoutException, OSError):
            await stream.aclose()
            raise ConnectFailed("the local egress proxy closed the connection") from None
        except BaseException:
            await stream.aclose()
            raise
        return stream

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise EndpointNotAllowlisted("unix sockets are not an outbound destination")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@dataclass
class SendState:
    """Whether one request may have left this process. Assumed sent unless a transport that can
    tell (``tracked``) says it was not."""

    tracked: bool = False
    started: bool = False

    @property
    def maybe_sent(self) -> bool:
        return self.started or not self.tracked


@contextmanager
def _httpx_errors() -> Iterator[None]:
    """httpx's documented exceptions for httpcore's, which share their names."""
    try:
        yield
    except (httpcore.TimeoutException, httpcore.NetworkError, httpcore.ProtocolError) as error:
        kind = getattr(httpx, type(error).__name__, httpx.TransportError)
        raise kind(type(error).__name__) from None
    except OSError as error:
        # httpcore lets some socket faults through, such as ssl.SSLError for a corrupt TLS record.
        raise httpx.NetworkError(type(error).__name__) from None


class _Body(httpx.AsyncByteStream):
    def __init__(self, stream: Any) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _httpx_errors():
            async for part in self._stream:
                yield part

    async def aclose(self) -> None:
        with _httpx_errors():
            await self._stream.aclose()


def default_ssl_context() -> ssl.SSLContext:
    """Certificate and host name verification on; ``SSL_CERT_FILE`` and friends are ignored."""
    return httpx.create_ssl_context(trust_env=False)


class PinnedTransport(httpx.AsyncBaseTransport):
    """HTTPS to allowlisted hosts only, over checked addresses, refusing every redirect.

    ``resolver``, ``network`` and ``ssl_context`` exist for tests. No service option sets them.
    """

    def __init__(
        self,
        allowlist: EgressAllowlist,
        *,
        proxy: LocalProxy | None = None,
        resolver: Resolver = default_resolver,
        network: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._allowlist = allowlist
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context or default_ssl_context(),
            max_connections=2,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedBackend(
                allowlist, proxy, resolver, network or httpcore.AnyIOBackend()
            ),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        state = request.extensions.get(SEND_STATE)
        if not isinstance(state, SendState):
            state = SendState()
        state.tracked = True
        url = request.url
        if url.scheme != "https" or not self._allowlist.allows(url.host, url.port or HTTPS_PORT):
            raise EndpointNotAllowlisted("the destination is not in the allowlist")

        async def trace(name: str, _info: Mapping[str, Any]) -> None:
            if name.endswith("send_request_headers.started"):
                state.started = True

        with _httpx_errors():
            response = await self._pool.handle_async_request(
                httpcore.Request(
                    method=request.method,
                    url=httpcore.URL(
                        scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path
                    ),
                    headers=request.headers.raw,
                    content=request.stream,
                    extensions={"timeout": request.extensions.get("timeout", {}), "trace": trace},
                )
            )
        body = _Body(response.stream)
        if 300 <= response.status < 400:
            await body.aclose()
            raise RedirectRefused("the server answered with a redirect", request_sent=True)
        return httpx.Response(response.status, headers=response.headers, stream=body)

    async def aclose(self) -> None:
        # The answer is already read or lost: a fault while closing must not replace it.
        with contextlib.suppress(httpx.HTTPError), _httpx_errors():
            await self._pool.aclose()


__all__ = [
    "AllowlistEntry",
    "ConnectorEndpoint",
    "EgressAllowlist",
    "LocalProxy",
    "PinnedTransport",
    "SendState",
    "allowlist_sha256",
    "default_ssl_context",
    "is_connectable_address",
    "resolve_public",
]
