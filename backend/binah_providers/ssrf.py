"""The public-host boundary for anything this app fetches.

Every address the page reader will connect to is classified here, and the
classification fails closed: a resolver error, an unparseable answer, an empty
answer, or any single non-public address means the request does not happen.

Two different lines of defence are used together, because either alone is
bypassable:

1. **The URL is judged** (``validate_page_url``): scheme, port, userinfo,
   length, control characters, literal and shorthand IPs, single-label and
   internal-looking names. This is what a caller gets told about.
2. **Every DNS answer is judged** (``resolve_pinned``), and the chosen address
   is pinned for the TCP connection while the original hostname is kept for the
   ``Host`` header and TLS. A hostname that resolves to a public address now and
   a private one a millisecond later cannot get us to the private one, because
   the connection target was decided here.

The blocked ranges are the ones the render guard uses, including the IPv4-mapped
and NAT64 forms of the same addresses; ``ip.is_global`` alone is not enough to
say a v6 address is public.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .contracts import PageUnavailable

Resolver = Callable[[str], Iterable[str]]

GUARD_POLICY: dict[str, Any] = {
    "schemes": ["http", "https"],
    "ports": [80, 443],
    "blocked_cidrs": [
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "::/96",
        "::ffff:0:0:0/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2001::/32",
        "2002::/16",
    ],
}

BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(str(cidr)) for cidr in GUARD_POLICY["blocked_cidrs"]
)
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")
_V6_CHARS = frozenset("0123456789abcdef:.")
_DEFAULT_PORT = {"http": 80, "https": 443}
MAX_URL_CHARS = 2000
#: Names that are internal by convention, even when a resolver lies about them.
BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp")

_INVALID_URL = "That does not look like a web address."


def address_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether one resolved address may be connected to. Fails closed."""

    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return address_is_public(mapped)
    if ip.version == 6 and ip not in _GLOBAL_UNICAST_V6:
        return False
    if any(ip.version == network.version and ip in network for network in BLOCKED_NETWORKS):
        return False
    return bool(ip.is_global)


def _parse_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP a literal host denotes, including ``inet_aton`` shorthand (``2130706433``)."""

    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):
        return None


def normalized_host(host: str) -> str | None:
    """ASCII (IDNA) form of a host, or None when it is not a plain host name."""

    if ":" in host:
        return host if set(host) <= _V6_CHARS else None
    try:
        ascii_host = host if host.isascii() else host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    ascii_host = ascii_host.lower().rstrip(".")
    if not ascii_host or not set(ascii_host) <= _HOST_CHARS:
        return None
    return ascii_host


def resolved_all_public(addresses: Iterable[str]) -> bool:
    count = 0
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(str(raw).strip())
        except ValueError:
            return False
        if not address_is_public(ip):
            return False
        count += 1
    return count > 0


def public_host_addresses(hostname: str, *, port: int = 443) -> tuple[str, ...]:
    """DNS answers for a host, deduplicated, in answer order."""

    return tuple(
        dict.fromkeys(
            str(sockaddr[0])
            for _family, _type, _proto, _canonname, sockaddr in socket.getaddrinfo(
                hostname, port, type=socket.SOCK_STREAM
            )
        )
    )


def host_is_public(host: str, *, resolver: Resolver = public_host_addresses) -> bool:
    ascii_host = normalized_host(host)
    if ascii_host is None:
        return False
    literal = _parse_literal(ascii_host)
    if literal is not None:
        return address_is_public(literal)
    if ":" in ascii_host:
        return False
    try:
        return resolved_all_public(resolver(ascii_host))
    except Exception:  # noqa: BLE001 - a resolver fault must fail closed
        return False


def is_public_http_url(url: str, *, resolver: Resolver = public_host_addresses) -> bool:
    """The whole-URL judgement used before any socket is opened."""

    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return False
    if scheme not in GUARD_POLICY["schemes"] or not host:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if (port if port is not None else _DEFAULT_PORT[scheme]) not in GUARD_POLICY["ports"]:
        return False
    return host_is_public(host, resolver=resolver)


def validate_page_url(raw: str) -> str:
    """A public http(s) address, or :class:`PageUnavailable` saying what to fix."""

    url = str(raw or "").strip()
    if not url:
        raise PageUnavailable("invalid_url", "Paste the web address of the page.")
    if "://" not in url:
        url = f"https://{url}"
    if len(url) > MAX_URL_CHARS or any(ord(character) < 33 for character in url):
        raise PageUnavailable("invalid_url", _INVALID_URL)
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError as exc:
        raise PageUnavailable("invalid_url", _INVALID_URL) from exc
    if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
        raise PageUnavailable(
            "invalid_url",
            "Use a normal web address that starts with https:// and has no login in it.",
        )
    if parts.scheme == "http" and parts.port not in (None, 80):
        raise PageUnavailable("invalid_url", "Only normal web ports can be read.")
    if parts.scheme == "https" and parts.port not in (None, 443):
        raise PageUnavailable("invalid_url", "Only normal web ports can be read.")
    if (
        "." not in host
        or host.endswith(BLOCKED_SUFFIXES)
        or host == "localhost"
        or normalized_host(host) is None
    ):
        raise PageUnavailable("invalid_url", "Only public web pages can be read.")
    if re.fullmatch(r"[\d.]+|[0-9a-f:]+", host):
        raise PageUnavailable("invalid_url", "Use the page's name, not a numeric address.")
    return url


@dataclass(frozen=True)
class PinnedTarget:
    """One connection decided in advance: connect to ``address``, present ``host``."""

    scheme: str
    host: str
    port: int
    address: str
    host_header: str

    @property
    def request_url_base(self) -> str:
        """``scheme://address:port``; the path is appended by the fetcher."""

        host_part = f"[{self.address}]" if ":" in self.address else self.address
        default = _DEFAULT_PORT[self.scheme]
        netloc = host_part if self.port == default else f"{host_part}:{self.port}"
        return f"{self.scheme}://{netloc}"

    @property
    def host_header_value(self) -> str:
        if self.port == _DEFAULT_PORT[self.scheme]:
            return self.host
        return f"{self.host}:{self.port}"


def resolve_pinned(url: str, *, resolver: Resolver = public_host_addresses) -> PinnedTarget:
    """Choose the address to connect to, or refuse.

    Every answer must be public. The first IPv4 answer is preferred so a dual
    stack host is reachable from an IPv4-only network; otherwise the first
    answer is used. The hostname itself never reaches DNS again for this
    request.
    """

    safe_url = validate_page_url(url)
    parts = urlsplit(safe_url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".").lower()
    port = parts.port if parts.port is not None else _DEFAULT_PORT[scheme]
    if port not in GUARD_POLICY["ports"]:
        raise PageUnavailable("invalid_url", "Only normal web ports can be read.")

    literal = _parse_literal(normalized_host(host) or host)
    addresses: tuple[str, ...]
    if literal is not None:
        if not address_is_public(literal):
            raise PageUnavailable("invalid_url", "Only public web pages can be read.")
        addresses = (str(literal),)
    else:
        try:
            addresses = tuple(resolver(host))
        except Exception as exc:  # noqa: BLE001 - a resolver fault is a refusal
            raise PageUnavailable(
                "transport_error", "That page's address could not be looked up. Check the address."
            ) from exc
        if not addresses:
            raise PageUnavailable("not_found", "That page's address could not be found.")
        if not resolved_all_public(addresses):
            raise PageUnavailable("invalid_url", "Only public web pages can be read.")

    chosen = next((address for address in addresses if ":" not in address), addresses[0])
    return PinnedTarget(
        scheme=scheme,
        host=host,
        port=port,
        address=str(chosen),
        host_header=host,
    )


__all__ = [
    "BLOCKED_NETWORKS",
    "BLOCKED_SUFFIXES",
    "GUARD_POLICY",
    "MAX_URL_CHARS",
    "PinnedTarget",
    "Resolver",
    "address_is_public",
    "host_is_public",
    "is_public_http_url",
    "normalized_host",
    "public_host_addresses",
    "resolve_pinned",
    "resolved_all_public",
    "validate_page_url",
]
