"""Twin of a callback endpoint for MCP webhook events (``vault/events.py``).

What it enforces, from the Events extension (modelcontextprotocol/ext-events, Beta; **not compared with a live client**):

- ``webhook-id``, ``webhook-timestamp``, ``webhook-signature`` and ``X-MCP-Subscription-Id`` on every POST; the signature is
  Standard Webhooks' HMAC-SHA256 of ``id.timestamp.body`` with one of the secrets given to it, otherwise 401.
- A timestamp more than 5 minutes old is refused; a body over 256 KiB answers 413.
- ``{"type": "verification", "challenge": c}`` is answered ``200 {"challenge": c}``.
- ``webhook-id`` names the message, not the event: a repeated one is acknowledged and not recorded twice.
- A ``{"type": "terminated"}`` envelope is recorded in ``terminated``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

import httpx

from .base import Request, Twin, json_response

HOST = "receiver.example.com"
CALLBACK = f"https://{HOST}/mcp-events/callback_1"


class WebhookReceiverTwin(Twin):
    name = "webhook_receiver"
    hosts = (HOST,)

    def __init__(self):
        super().__init__()
        self.secrets: list[str] = []
        self.events: list[dict] = []
        self.terminated: list[dict] = []
        self.seen: set[str] = set()
        self.verifications = 0
        self.route("POST", HOST, "/mcp-events/{callback}", self._receive)

    def reset(self) -> None:
        super().reset()
        self.events.clear()
        self.terminated.clear()
        self.seen.clear()
        self.verifications = 0

    def signed_by(self, req: Request) -> list[str]:
        """The secrets whose signature this delivery carries."""
        signed = f"{req.headers.get('webhook-id')}.{req.headers.get('webhook-timestamp')}.".encode() + req.raw.content
        given = req.headers.get("webhook-signature", "").split()
        return [s for s in self.secrets
                if "v1," + base64.b64encode(hmac.digest(base64.b64decode(s[6:]), signed, hashlib.sha256)).decode() in given]

    def _receive(self, req: Request) -> httpx.Response:
        if len(req.raw.content) > 256 * 1024:
            return self.error(413, "too_large", "Over 256 KiB")
        stamp = req.headers.get("webhook-timestamp", "")
        if not stamp.isdigit() or abs(time.time() - int(stamp)) > 300:
            return self.error(401, "stale", "Timestamp missing or old")
        if not req.headers.get("x-mcp-subscription-id") or not self.signed_by(req):
            return self.error(401, "bad_signature", "Signature does not verify")
        body = req.json()
        if body.get("type") == "verification":
            self.verifications += 1
            return json_response(200, {"challenge": body["challenge"]})
        if req.headers["webhook-id"] in self.seen:
            return json_response(200, {})
        self.seen.add(req.headers["webhook-id"])
        (self.terminated if body.get("type") == "terminated" else self.events).append(
            {**body, "subscription": req.headers["x-mcp-subscription-id"]})
        return json_response(200, {})
