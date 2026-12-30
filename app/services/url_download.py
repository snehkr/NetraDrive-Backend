"""Fetching a user-supplied URL without letting it reach our own network."""

import asyncio
import ipaddress
import mimetypes
import os
import re
import socket
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import unquote

import httpx

from app.utils.filenames import clean_filename

MAX_REDIRECTS = 5
MAX_ADDRESSES = 6


class UnsafeURLError(ValueError):
    """The URL points somewhere the server must not connect to."""


# IPv6 ranges that lead to the IPv4 address in their last 32 bits: mapped,
# IPv4-compatible and NAT64
IPV4_IN_IPV6 = [
    ipaddress.ip_network(n) for n in ("::ffff:0:0/96", "::/96", "64:ff9b::/96")
]


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        if any(ip in network for network in IPV4_IN_IPV6):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.is_site_local:
            return False
    return ip.is_global and not ip.is_multicast


async def resolve_public_addresses(url: httpx.URL) -> list[str]:
    """Resolve the URL's host and return the addresses, all safe to use."""
    if url.scheme not in ("http", "https") or not url.host:
        raise UnsafeURLError("Only http and https links are supported.")
    try:
        default_port = 80 if url.scheme == "http" else 443
        found = await asyncio.get_running_loop().getaddrinfo(
            url.host, url.port or default_port, type=socket.SOCK_STREAM
        )
    except (OSError, UnicodeError):
        raise UnsafeURLError(f"Could not find the server {url.host}.")
    addresses = list(dict.fromkeys(entry[4][0] for entry in found))
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise UnsafeURLError("This link points to a private network address.")
    return addresses[:MAX_ADDRESSES]


async def _get(client: httpx.AsyncClient, url: httpx.URL) -> httpx.Response:
    """
    GET without following redirects, from the first address that answers.

    The request goes to the exact address that was checked (keeping the
    original Host header and TLS name), so a DNS answer that changes between
    the check and the connection can't redirect it inside.
    """
    failure: Optional[Exception] = None
    for address in await resolve_public_addresses(url):
        request = client.build_request(
            "GET",
            url.copy_with(host=address),
            headers={
                "Host": url.netloc.decode("ascii"),
                "User-Agent": "Mozilla/5.0 (compatible; NetraDrive)",
                # Compressed bodies would not match Content-Length
                "Accept-Encoding": "identity",
            },
            extensions={"sni_hostname": url.raw_host.decode("ascii")},
        )
        try:
            return await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            failure = e
    raise failure


@asynccontextmanager
async def open_url(url: str):
    """Stream a GET response, checking the address of every redirect."""
    current = httpx.URL(url)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=8.0, read=120.0), trust_env=False
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            response = await _get(client, current)
            try:
                if response.has_redirect_location:
                    current = current.join(response.headers["location"])
                    continue
                if response.is_error:
                    raise ValueError(
                        f"The server answered with an error ({response.status_code})."
                    )
                yield response
                return
            finally:
                await response.aclose()
    raise ValueError("Too many redirects.")


def filename_for(url: str, headers: Optional[httpx.Headers] = None) -> str:
    """Best name for a download: the server's suggestion, else the URL's."""
    headers = headers or httpx.Headers()
    disposition = headers.get("content-disposition", "")
    name = None
    if match := re.search(r"filename\*\s*=\s*[\w-]+'[\w-]*'([^;]+)", disposition, re.I):
        name = unquote(match[1].strip().strip('"'))
    elif match := re.search(r'filename\s*=\s*("([^"]+)"|[^;]+)', disposition, re.I):
        name = match[2] or match[1].strip()
    name = clean_filename(name or unquote(httpx.URL(url).path), fallback="download")
    if not os.path.splitext(name)[1]:
        mime_type = headers.get("content-type", "").split(";")[0].strip()
        name += mimetypes.guess_extension(mime_type) or ""
    return name
