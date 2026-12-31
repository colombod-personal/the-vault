"""Signed webhook POSTs to an address a client chose (Standard Webhooks), for MCP events (``vault.events``)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import socket
import threading
import time
from urllib.parse import urlsplit

import httpx

from .file_fetch import MAX_ADDRESSES, Refused, check_url, public_addresses, system_resolver
from .oauth_clients import interleaved

TIMEOUT_SECONDS = 4.0
MAX_CONCURRENT_SENDS = 8  # across everyone: slow receivers can't take all of the server's threads
MAX_URL = 2048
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
             timeout: float = TIMEOUT_SECONDS) -> tuple[int, bytes]:
        """(status, start of the answer). Raises ``Refused`` or ``httpx.HTTPError``."""
        host = self.check(url)
        stamp = str(int(time.time()))
        headers = {"Content-Type": "application/json", "webhook-id": message_id, "webhook-timestamp": stamp,
                   "webhook-signature": " ".join(sign(k, message_id, stamp, body) for k in keys),
                   "X-MCP-Subscription-Id": subscription_id, "User-Agent": "TheVault-events/1", "Accept-Encoding": "identity"}
        if not self._slots.acquire(blocking=False):
            raise NotSent("every send slot is busy")
        outcome: dict = {}
        streams: list = []  # the connection's streams, so the caller can end it
        deadline = time.monotonic() + timeout

        def watch(event: str, info: dict) -> None:
            if event.endswith(("connect_tcp.complete", "start_tls.complete")):
                streams.append(info["return_value"])

        def work() -> None:
            try:
                outcome["answer"] = self._send(url, host, headers, body, deadline, watch)
            except (Refused, httpx.HTTPError) as exc:
                outcome["error"] = exc
            except Exception as exc:  # noqa: BLE001  (the class name only: a message can carry the address)
                outcome["error"] = Refused(f"send failed: {type(exc).__name__}")
            finally:
                self._slots.release()

        worker = threading.Thread(target=work, daemon=True, name="event-webhook")
        worker.start()
        worker.join(timeout)
        if worker.is_alive():  # still reading headers or a chunk: httpx times out each read, not the whole send
            for stream in streams:
                try:
                    stream.get_extra_info("socket").shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    pass  # already closed
            worker.join(0.5)
            raise httpx.ReadTimeout("too slow")  # whatever ending the connection raised in the worker, it was too slow
        if "answer" in outcome:
            return outcome["answer"]
        raise outcome.get("error") or httpx.ReadTimeout("too slow")

    def _send(self, url: str, host: str, headers: dict, body: bytes, deadline: float, watch) -> tuple[int, bytes]:
        addresses: list = [None]
        if self.transport is None:  # pin: connect to an address that was checked
            addresses = interleaved(public_addresses(self.resolver, host))[:MAX_ADDRESSES]
        failure: httpx.HTTPError = httpx.ConnectTimeout("too slow")
        for address in addresses:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            target, extensions, sent = url, {"trace": watch}, dict(headers)
            if address is not None:
                target = str(httpx.URL(url).copy_with(host=address))
                sent["Host"], extensions["sni_hostname"] = host, host
            try:
                with httpx.Client(transport=self.transport, timeout=left, follow_redirects=False, trust_env=False) as client:
                    with client.stream("POST", target, content=body, headers=sent, extensions=extensions) as res:
                        answer = b""  # raw, never decompressed: a small compressed answer can't become a large one
                        for chunk in [res.content] if res.is_stream_consumed else res.iter_raw():
                            answer += chunk
                            if len(answer) >= ANSWER_LIMIT:
                                break
                            if time.monotonic() > deadline:
                                raise httpx.ReadTimeout("too slow")
                        return res.status_code, answer[:ANSWER_LIMIT]
            except httpx.ConnectError as exc:  # nothing was sent: the next address
                failure = exc
        raise failure
