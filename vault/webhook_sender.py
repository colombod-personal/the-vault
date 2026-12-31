"""Signed webhook POSTs to an address a client chose (Standard Webhooks), for MCP events (``vault.events``)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import socket
import threading
import time
from collections import Counter
from urllib.parse import urlsplit

import httpx

from .file_fetch import Refused, check_url
from .pinned import Busy, NotPublic, TooSlow, bounded, public_addresses, request, system_resolver

TIMEOUT_SECONDS = 4.0
MAX_CONCURRENT_SENDS = 8  # across everyone: slow receivers can't take all of the server's threads
MAX_URL = 2048
MAX_PER_OWNER = 2  # sends at once for one account, so it cannot take every slot
ANSWER_LIMIT = 64 * 1024  # of a receiver's answer: only the challenge is read


class NotSent(Exception):
    """Nothing was contacted (every send slot is busy, or the subscription ended), so it is not the receiver's failure."""


def sign(key: bytes, message_id: str, timestamp: str, body: bytes) -> str:
    return "v1," + base64.b64encode(hmac.digest(key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256)).decode()


class Sender:
    """One signed POST to a callback address a client chose, so: https on 443 only, every resolved address public, the
    connection made to the address that was checked, no redirect, no proxy, and only a little of the answer read. The whole
    send, DNS included, has a wall-clock limit however slowly the receiver drips, and only a few run at once.
    ``transport`` and ``resolver`` replace the network and DNS in tests and with the twins."""

    def __init__(self, transport: httpx.BaseTransport | None = None, resolver=None):
        self.transport = transport
        self.resolver = resolver or system_resolver
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_SENDS)
        self._owners: Counter = Counter()
        self._guard = threading.Lock()

    def check(self, url: object) -> str:
        """The callback's host name, or ``Refused``. Nothing is contacted."""
        try:
            host = urlsplit(url).hostname or "" if isinstance(url, str) and len(url) <= MAX_URL else None
        except ValueError:  # such as an unclosed "["
            host = None
        if host is None:
            raise Refused("not an address", kind="cannot_hand_over")
        return check_url(url, (host,))

    def post(self, url: str, subscription_id: str, keys: list[bytes], message_id: str, body: bytes,
             timeout: float = TIMEOUT_SECONDS, owner: object = None) -> tuple[int, bytes]:
        """(status, start of the answer). Raises ``Refused`` or ``httpx.HTTPError``."""
        host = self.check(url)
        stamp = str(int(time.time()))
        headers = {"Content-Type": "application/json", "webhook-id": message_id, "webhook-timestamp": stamp,
                   "webhook-signature": " ".join(sign(k, message_id, stamp, body) for k in keys),
                   "X-MCP-Subscription-Id": subscription_id, "User-Agent": "TheVault-events/1", "Accept-Encoding": "identity"}
        streams: list = []  # the connection's streams, so the deadline can end it
        deadline = time.monotonic() + timeout

        def watch(event: str, info: dict) -> None:
            if event.endswith(("connect_tcp.complete", "start_tls.complete")):
                streams.append(info["return_value"])

        def cut() -> None:  # httpx times out each read, not the whole send
            for stream in streams:
                try:
                    stream.get_extra_info("socket").shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    pass  # already closed

        def read(res: httpx.Response) -> tuple[int, bytes]:
            answer = b""  # raw, never decompressed: a small compressed answer can't become a large one
            for chunk in [res.content] if res.is_stream_consumed else res.iter_raw():
                answer += chunk
                if len(answer) >= ANSWER_LIMIT:
                    break
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("too slow")
            return res.status_code, answer[:ANSWER_LIMIT]

        def send() -> tuple[int, bytes]:
            try:
                found = None if self.transport else public_addresses(self.resolver, host)
            except NotPublic as exc:
                raise Refused(f"host {exc}") from None
            return request("POST", url, host, found, read, transport=self.transport, deadline=deadline, headers=headers,
                           content=body, trace=watch, retry=httpx.ConnectError)  # nothing was sent: the next address

        with self._guard:
            if self._owners[owner] >= MAX_PER_OWNER:
                raise NotSent("this account's send slots are busy")
            self._owners[owner] += 1
        def done() -> None:  # the account's count lasts as long as the worker does, not as long as the caller waits
            with self._guard:
                self._owners[owner] -= 1

        try:
            return bounded(send, timeout, self._slots, "event-webhook", cut, done)
        except Busy:
            done()  # no worker was started
            raise NotSent("every send slot is busy") from None
        except TooSlow:
            raise httpx.ReadTimeout("too slow") from None
        except (Refused, httpx.HTTPError):
            raise
        except Exception as exc:  # noqa: BLE001  (the class name only: a message can carry the address)
            raise Refused(f"send failed: {type(exc).__name__}") from None

