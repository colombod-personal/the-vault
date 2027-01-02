"""Outbound requests to addresses someone else chose (client metadata, a chat's file, a webhook): the shared defence.

Every resolved address must be public, the connection goes to the address that was checked with the host name kept for TLS and
the Host header (so DNS cannot answer differently between the check and the connection), redirects are not followed, no proxy.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections.abc import Callable

import httpx

MAX_ADDRESSES = 3  # of a host's addresses: so many unreachable records cannot hold a request for minutes


class NotPublic(Exception):
    """The host does not resolve, or one of its addresses is not on the public internet. The message says which."""


class Busy(Exception):
    """Every slot is taken: nothing was started."""


class TooSlow(Exception):
    """The wall-clock limit passed."""


# Ranges that are not on the public internet although a plain is_global test passes some of them (review of PR #478): the
# IPv4-compatible form (::a.b.c.d), SIIT-translated addresses, site-local, the local-use NAT64 prefix, the 6to4 relay anycast.
DENIED_V6 = tuple(ipaddress.ip_network(n) for n in ("::/96", "::ffff:0:0:0/96", "fec0::/10", "64:ff9b:1::/48"))
DENIED_V4 = tuple(ipaddress.ip_network(n) for n in ("192.88.99.0/24",))


def public_address(value: str) -> bool:
    """True for an address on the public internet. IPv4-mapped, NAT64 and 6to4 forms are judged
    by the IPv4 address they carry; Teredo and anything private, loopback, link-local, shared
    (100.64/10), multicast, reserved or unspecified is refused."""
    try:
        ip = ipaddress.ip_address(value.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return public_address(str(ip.ipv4_mapped))
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return public_address(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
        if ip in ipaddress.ip_network("2002::/16"):
            return public_address(str(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)))
        if ip in ipaddress.ip_network("2001::/32"):
            return False
        if any(ip in net for net in DENIED_V6):
            return False
    elif any(ip in net for net in DENIED_V4):
        return False
    return ip.is_global and not ip.is_multicast


def interleaved(addresses: list[str]) -> list[str]:
    """IPv4 and IPv6 addresses taking turns, IPv4 first: of the first few, one of each family is tried, so a host with
    several AAAA records does not hide its A records from a runtime that has no IPv6 route."""
    v4 = [a for a in addresses if ":" not in a]
    v6 = [a for a in addresses if ":" in a]
    out: list[str] = []
    for i in range(max(len(v4), len(v6))):
        out += v4[i:i + 1] + v6[i:i + 1]
    return out


def system_resolver(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})


def public_addresses(resolver, host: str) -> list[str]:
    """The host's addresses, or ``NotPublic`` unless it resolves and every one of them is public."""
    try:
        found = resolver(host)
    except OSError:
        raise NotPublic("does not resolve") from None
    if not found or not all(public_address(a) for a in found):
        raise NotPublic("resolves to a non-public address")
    return list(found)


def request(method: str, url: str, host: str, found: list[str] | None, read: Callable, *, transport, deadline: float,
            headers: dict, content: bytes | None = None, trace: Callable | None = None,
            retry: type[Exception] = httpx.TransportError):
    """``read(response)`` of one request, connected to one of ``found`` (``None``: not pinned, as with a test transport). On
    ``retry`` the next address is tried; the last such error is raised when none answered in time."""
    failure: Exception = httpx.ConnectTimeout("too slow")
    for address in [None] if found is None else interleaved(found)[:MAX_ADDRESSES]:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        target, sent, extensions = url, dict(headers), {"trace": trace} if trace else {}
        if address is not None:
            target = str(httpx.URL(url).copy_with(host=address))
            sent["Host"], extensions["sni_hostname"] = host, host
        try:
            with httpx.Client(transport=transport, timeout=httpx.Timeout(left), follow_redirects=False, trust_env=False) as client:
                with client.stream(method, target, headers=sent, content=content, extensions=extensions) as res:
                    return read(res)
        except retry as exc:
            failure = exc
    raise failure


def bounded(work: Callable, seconds: float, slots: threading.Semaphore, name: str, cut: Callable | None = None,
            done: Callable = lambda: None):
    """``work()`` in a worker the caller waits on for at most ``seconds``, DNS lookup included, however slowly the other end
    drips; at most as many at once as ``slots`` allows. ``done`` runs when the worker ends, however long after the caller.
    ``cut`` ends the connection of a worker that is out of time (without it the worker ends at its own timeouts and gives its
    slot back then)."""
    if not slots.acquire(blocking=False):
        raise Busy()
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["value"] = work()
        except Exception as exc:  # noqa: BLE001  (raised again in the caller)
            outcome["error"] = exc
        finally:
            slots.release()
            done()

    worker = threading.Thread(target=run, daemon=True, name=name)
    try:
        worker.start()
    except BaseException:  # no thread to be had: nothing will run, nothing may stay counted
        slots.release()
        done()
        raise
    worker.join(seconds)
    if worker.is_alive():
        if cut:
            cut()
            worker.join(0.5)
        raise TooSlow()  # whatever ending the connection raised in the worker, it was too slow
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]
