"""Downloads from sites outside the house.

The art browser fetches from addresses that came from other servers (a museum's answer, or an address
the user typed). Everything here exists so that cannot reach the user's own network:

- only https, on the default port, with no login in the address;
- only host names that were approved for that source, never an address written as numbers;
- every address a name resolves to must be a public one, and the connection is made to exactly those
  addresses, so a name cannot answer differently the second time;
- redirects are followed by hand, a few at most, and each hop is checked the same way;
- answers are cut off at a size limit and a time limit, and nothing is sent but a plain request.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from collections.abc import Collection
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.resolver import ThreadedResolver

from frameartdash import __version__

JSON_LIMIT = 4 * 1024 * 1024
IMAGE_LIMIT = 40 * 1024 * 1024
TIMEOUT_S = 60
MAX_REDIRECTS = 3
USER_AGENT = f"FrameArtDash/{__version__} (+https://github.com/konetzed/FrameArtDash)"

_HOST = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
# Ranges that are not "private" to Python but still do not lead to a public site.
_NOT_PUBLIC = tuple(
    ipaddress.ip_network(n)
    for n in (
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2002::/16",
        "2001::/32",
        "100.64.0.0/10",
        "::/96",
        "192.88.99.0/24",
    )  # fmt: skip
)


class FetchError(Exception):
    """A download that was refused or failed. The text is fit to show the user."""


def is_public(address: str) -> bool:
    """Whether an address is one on the public internet."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not any(ip in net for net in _NOT_PUBLIC)


def valid_host(host: object) -> str | None:
    """The host name in lower case if it can be a public site's name, else None.

    A name made of letters, digits and dashes with at least one dot and a letter-only ending. That rules
    out numbers (``127.0.0.1``, ``2130706433``), single words (``localhost``, ``router``) and anything
    with a port, a path or a login in it.
    """
    if not isinstance(host, str):
        return None
    host = host.strip().lower().rstrip(".")
    if not _HOST.fullmatch(host) or host.rsplit(".", 1)[-1] in (
        "local",
        "lan",
        "internal",
        "int",
        "home",
        "localhost",
    ):
        return None
    return host


def check_url(url: object, hosts: Collection[str]) -> str:
    """The address itself if it may be fetched, else a FetchError."""
    if not isinstance(url, str) or len(url) > 2000 or not url.isprintable() or " " in url:
        raise FetchError("That is not a usable address")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise FetchError("Only https addresses are allowed")
    if parts.username is not None or parts.password is not None:
        raise FetchError("An address with a login in it is not allowed")
    try:
        port = parts.port
    except ValueError:
        raise FetchError("That is not a usable address") from None
    if port not in (None, 443):
        raise FetchError("Only the standard https port is allowed")
    host = (parts.hostname or "").lower()
    if valid_host(host) != host:
        raise FetchError("The address must use a public site name")
    if host not in hosts:
        raise FetchError(f"{host} is not one of this source's sites")
    return url


class NotPublic(OSError):
    """A name that leads somewhere other than the public internet."""


class PublicResolver(ThreadedResolver):
    """Looks names up like normal, but refuses a name if any address it gives is not a public one."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        found = await super().resolve(host, port, family)
        if not found or not all(is_public(r["host"]) for r in found):
            raise NotPublic(f"{host} does not lead to a public address")
        return found


class Fetcher:
    """Fetches JSON and pictures under the rules above. One session is shared and closed with ``close``."""

    def __init__(self, resolver: aiohttp.abc.AbstractResolver | None = None, https_only: bool = True) -> None:
        self._resolver = resolver or PublicResolver()
        # Tests talk to a server on this machine; nothing in the app turns this off.
        self._https_only = https_only
        self._session: aiohttp.ClientSession | None = None

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=self._resolver, use_dns_cache=False, limit=16),
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,  # a proxy from the environment would skip the checks on the address
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S, sock_connect=10),
                headers={"User-Agent": USER_AGENT},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    def _allowed(self, url: str, hosts: Collection[str]) -> str:
        if self._https_only:
            return check_url(url, hosts)
        if urlsplit(url).hostname not in hosts:  # tests only: still keeps to the named sites
            raise FetchError("That site is not one of this source's sites")
        return url

    async def get(
        self,
        url: str,
        hosts: Collection[str],
        limit: int = JSON_LIMIT,
        accept: str = "*/*",
        headers: dict[str, str] | None = None,
    ) -> bytes:
        """The body of ``url``, which must be on one of ``hosts``, at most ``limit`` bytes long.

        ``headers`` is for the way a site asks to be told who is calling. It is set in code, never taken
        from a document.
        """
        try:
            async with asyncio.timeout(TIMEOUT_S):
                return await self._get(url, hosts, limit, {"Accept": accept, **(headers or {})})
        except FetchError:
            raise
        except aiohttp.ClientConnectorError as e:
            host = urlsplit(url).hostname or "that site"
            if isinstance(e.os_error, NotPublic):
                raise FetchError(f"{host} leads to a private address, which is not allowed") from None
            raise FetchError(f"{host} could not be reached") from None
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError, UnicodeError) as e:
            # The detail may hold an address or a name; say only what kind of failure it was.
            what = "took too long" if isinstance(e, TimeoutError) else "could not be reached"
            host = (urlsplit(url).hostname or "that site") if isinstance(url, str) else "that site"
            raise FetchError(f"{host} {what}") from None

    async def _get(self, url: str, hosts: Collection[str], limit: int, headers: dict[str, str]) -> bytes:
        client = self._client()
        for _ in range(MAX_REDIRECTS + 1):
            self._allowed(url, hosts)
            async with client.get(url, allow_redirects=False, headers=headers) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    where = resp.headers.get("Location")
                    if not where:
                        raise FetchError("A redirect led nowhere")
                    url = urljoin(url, where)
                    continue
                host = urlsplit(url).hostname
                if resp.status != 200:
                    raise FetchError(f"{host} answered {resp.status}")
                if resp.content_length is not None and resp.content_length > limit:
                    raise FetchError(f"{host} sent more than the {limit // 1048576} MB allowed")
                body = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    body += chunk
                    if len(body) > limit:
                        raise FetchError(f"{host} sent more than the {limit // 1048576} MB allowed")
                return bytes(body)
        raise FetchError("Too many redirects")

    async def json(
        self, url: str, hosts: Collection[str], limit: int = JSON_LIMIT, headers: dict[str, str] | None = None
    ):
        body = await self.get(url, hosts, limit, "application/json, application/ld+json;q=0.9", headers)
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise FetchError(f"{urlsplit(url).hostname} did not send usable data") from None
