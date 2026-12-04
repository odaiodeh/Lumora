"""Credential-free, cookie-free, DNS-pinned worker HttpClientPool adapter (K-03)."""

import asyncio
import http.cookiejar
import ipaddress
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx
from pydantic import JsonValue

from lumora.resources.records import DestinationDeniedError
from lumora.sdk import HttpResponse

_ALLOWED_DEFAULT_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "user-agent",
        "x-client-name",
        "x-client-version",
    }
)

_ALLOWED_SCHEMES = frozenset({"http", "https"})


class _NullCookieJar(http.cookiejar.CookieJar):
    """CookieJar that never stores or attaches cookies across shared worker requests."""

    def set_cookie(self, cookie: http.cookiejar.Cookie) -> None:  # type: ignore[override]
        return None

    def extract_cookies(self, response: object, request: object) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request: object) -> None:  # type: ignore[override]
        return None


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


@dataclass(frozen=True)
class DestinationPolicy:
    """Operator-configured network egress destination confinement policy (S-01, K-03)."""

    allowed_hosts: frozenset[str] = frozenset()
    allow_private_networks: bool = False
    allowed_schemes: frozenset[str] = _ALLOWED_SCHEMES

    def _validate_host_basics(self, host: str) -> tuple[str, bool, bool]:
        normalized = host.strip().lower().rstrip(".")
        if not normalized:
            raise DestinationDeniedError("Destination host must be non-empty")

        explicitly_allowed = normalized in {h.lower().rstrip(".") for h in self.allowed_hosts}
        if self.allowed_hosts and not explicitly_allowed:
            raise DestinationDeniedError(
                f"Destination host {normalized!r} is not in operator allowed_hosts"
            )

        permit_private = explicitly_allowed or self.allow_private_networks
        if not permit_private and (
            normalized in ("localhost", "localhost.localdomain")
            or normalized.endswith(".localhost")
        ):
            raise DestinationDeniedError(
                f"Destination host {normalized!r} is denied by private-network confinement policy"
            )
        return normalized, permit_private, explicitly_allowed

    def _validate_resolved_ips(
        self,
        normalized: str,
        infos: list[Any],
        *,
        permit_private: bool,
    ) -> str:
        resolved_ips: list[str] = []
        for _, _, _, _, sockaddr in infos:
            addr_str = str(sockaddr[0])
            ip = ipaddress.ip_address(addr_str)
            if not permit_private and _is_non_public_ip(ip):
                raise DestinationDeniedError(
                    f"Destination host {normalized!r} resolves to a non-public address"
                )
            resolved_ips.append(str(ip))
        if not resolved_ips:
            raise DestinationDeniedError(
                f"Destination host {normalized!r} resolved to zero addresses"
            )
        return resolved_ips[0]

    def _check_host(self, host: str, port: int | None, *, resolve_dns: bool) -> str | None:
        normalized, permit_private, _ = self._validate_host_basics(host)
        try:
            literal_ip = ipaddress.ip_address(normalized)
        except ValueError:
            literal_ip = None

        if literal_ip is not None:
            if not permit_private and _is_non_public_ip(literal_ip):
                raise DestinationDeniedError(
                    f"Destination IP {normalized!r} is denied by private-network confinement policy"
                )
            return str(literal_ip)

        if not resolve_dns:
            return None

        try:
            infos = socket.getaddrinfo(normalized, port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise DestinationDeniedError(
                f"Destination host {normalized!r} could not be resolved"
            ) from exc
        return self._validate_resolved_ips(normalized, infos, permit_private=permit_private)

    async def _check_host_async(
        self,
        host: str,
        port: int | None,
        *,
        resolve_dns: bool,
    ) -> str | None:
        normalized, permit_private, _ = self._validate_host_basics(host)
        try:
            literal_ip = ipaddress.ip_address(normalized)
        except ValueError:
            literal_ip = None

        if literal_ip is not None:
            if not permit_private and _is_non_public_ip(literal_ip):
                raise DestinationDeniedError(
                    f"Destination IP {normalized!r} is denied by private-network confinement policy"
                )
            return str(literal_ip)

        if not resolve_dns:
            return None

        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(normalized, port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise DestinationDeniedError(
                f"Destination host {normalized!r} could not be resolved"
            ) from exc
        return self._validate_resolved_ips(normalized, infos, permit_private=permit_private)

    def _parse_url(self, url: str) -> tuple[str, str, int | None]:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in self.allowed_schemes:
            raise DestinationDeniedError(
                f"URL scheme {scheme!r} is not permitted (allowed: {sorted(self.allowed_schemes)})"
            )
        if parsed.username is not None or parsed.password is not None:
            raise DestinationDeniedError("Embedded URL credentials (userinfo) are forbidden")
        if not parsed.hostname:
            raise DestinationDeniedError("Destination URL must include a hostname")
        return scheme, parsed.hostname, parsed.port

    def check_url(self, url: str, *, resolve_dns: bool = True) -> str | None:
        _, hostname, port = self._parse_url(url)
        return self._check_host(hostname, port, resolve_dns=resolve_dns)

    async def check_url_async(self, url: str, *, resolve_dns: bool = True) -> str | None:
        _, hostname, port = self._parse_url(url)
        return await self._check_host_async(hostname, port, resolve_dns=resolve_dns)

    def check_host_port(self, host: str, port: int, *, resolve_dns: bool = True) -> str | None:
        if not 1 <= port <= 65535:
            raise DestinationDeniedError(f"Invalid destination port {port}")
        return self._check_host(host, port, resolve_dns=resolve_dns)

    async def check_host_port_async(
        self,
        host: str,
        port: int,
        *,
        resolve_dns: bool = True,
    ) -> str | None:
        if not 1 <= port <= 65535:
            raise DestinationDeniedError(f"Invalid destination port {port}")
        return await self._check_host_async(host, port, resolve_dns=resolve_dns)


class _PinnedAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Pins TCP connect targets to verified resolved IPs while preserving origin pooling and SNI."""

    def __init__(
        self,
        policy: DestinationPolicy,
        inner: httpcore.AsyncNetworkBackend,
    ) -> None:
        self._policy = policy
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned_ip = await self._policy.check_host_port_async(host, port, resolve_dns=True)
        return await self._inner.connect_tcp(
            pinned_ip or host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise DestinationDeniedError("Unix domain socket egress is forbidden")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class HttpxClientPool:
    """Worker-lifetime credential-free, cookie-free, DNS-pinned HTTP pool."""

    def __init__(
        self,
        *,
        default_timeout_seconds: float = 30.0,
        default_headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        limits: httpx.Limits | None = None,
        destination_policy: DestinationPolicy | None = None,
        resolve_dns: bool | None = None,
    ) -> None:
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be positive")
        cleaned_headers: dict[str, str] = {}
        for k, v in (default_headers or {}).items():
            if k.lower() not in _ALLOWED_DEFAULT_HEADERS:
                raise ValueError(
                    f"Worker-lifetime HttpClientPool must be credential-free; "
                    f"default header {k!r} is not in allowed non-credential headers (K-03)"
                )
            cleaned_headers[k] = v

        self._default_timeout_seconds = default_timeout_seconds
        self._destination_policy = destination_policy or DestinationPolicy()
        self._custom_transport = transport is not None
        self._resolve_dns = (transport is None) if resolve_dns is None else resolve_dns

        pool_limits = limits or httpx.Limits(max_connections=100, max_keepalive_connections=20)
        if transport is None:
            http_transport = httpx.AsyncHTTPTransport(limits=pool_limits)
            inner_backend = http_transport._pool._network_backend  # type: ignore[union-attr]
            http_transport._pool._network_backend = _PinnedAsyncNetworkBackend(  # type: ignore[union-attr]
                self._destination_policy, inner_backend
            )
            effective_transport: httpx.AsyncBaseTransport = http_transport
        else:
            effective_transport = transport

        self._client = httpx.AsyncClient(
            headers=cleaned_headers,
            cookies=_NullCookieJar(),
            timeout=default_timeout_seconds,
            transport=effective_transport,
            follow_redirects=False,
        )

    @property
    def is_closed(self) -> bool:
        return self._client.is_closed

    async def __aenter__(self) -> HttpxClientPool:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: JsonValue = None,
        content: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

        # For real network transport, _PinnedAsyncNetworkBackend resolves+pins at connect_tcp(),
        # preserving original hostname for HTTPX origin-scoped TLS pooling and str SNI.
        await self._destination_policy.check_url_async(
            url,
            resolve_dns=self._resolve_dns if self._custom_transport else False,
        )
        effective_timeout: float | httpx._client.UseClientDefault = (
            timeout_seconds if timeout_seconds is not None else httpx.USE_CLIENT_DEFAULT
        )
        response = await self._client.request(
            method=method.upper(),
            url=url,
            headers=dict(headers) if headers else None,
            params=dict(params) if params else None,
            json=json_body if json_body is not None else None,
            content=content,
            timeout=effective_timeout,
        )
        return HttpResponse(
            status_code=response.status_code,
            headers={k.lower(): v for k, v in response.headers.items()},
            body=response.content,
        )
