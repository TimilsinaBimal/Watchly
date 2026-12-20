import asyncio
import ipaddress
import socket

import httpx


class BlockedAddressError(Exception):
    """The host resolves to an address that is not on the public internet."""


async def resolve_host(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    # ::ffff:127.0.0.1 reaches loopback, but only the IPv4 form says so.
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


class PublicAddressTransport(httpx.AsyncHTTPTransport):
    """For URLs a user supplies: connects only to public addresses.

    The host is resolved here and the request goes to that address, so the address
    that was checked is the one connected to. A DNS answer that changes between a
    check and the connect (rebinding) has nothing left to change. The Host header
    and the TLS server name stay the hostname, so certificates verify as usual.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        addresses = await resolve_host(host)
        # Every record, not just the one used: a name with one public and one
        # private address is refused rather than left to the order of the answer.
        if not addresses or not all(_is_public(address) for address in addresses):
            raise BlockedAddressError
        # ponytail: IPv4 first because a container without IPv6 cannot reach an AAAA
        # answer; try each address in turn if IPv6-only instances turn up.
        address = min(addresses, key=lambda a: ":" in a)
        request.url = request.url.copy_with(host=address)
        request.extensions["sni_hostname"] = host
        return await super().handle_async_request(request)
