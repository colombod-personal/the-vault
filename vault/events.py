"""MCP Events (SEP-3415, ``io.modelcontextprotocol/events``, Beta): subscribing and unsubscribing, webhook delivery only.

The specification is modelcontextprotocol/ext-events, ``specification/beta/events/events.mdx`` (docs/mcp-extensions.md). What can
be subscribed to is in ``event_types``, the sending in ``event_delivery``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import locks, oauth_server, tokens
from .event_delivery import FORBIDDEN, NOT_FOUND, Credential, box, dispatch, unseal, watermark
from .event_types import TYPES, EventType, iso
from .file_fetch import Refused
from .models import AccessToken, EventSubscription, OAuthGrant, User, utcnow
from .ratelimit import hit
from .webhook_sender import NotSent, Sender

MAX_SUBSCRIPTIONS = 10  # per person
DEFAULT_TTL = timedelta(hours=1)
MIN_TTL, MAX_TTL = timedelta(minutes=5), timedelta(hours=24)  # no subscription without an end
SUBSCRIBES_A_MINUTE = 30
VERIFICATIONS_PER_HOST, VERIFICATIONS_PER_HOST_ALL = 10, 600  # a minute, per account and across accounts
ROTATION_GRACE = timedelta(minutes=10)
# The rest of the extension's error codes (its "Error Handling" table).
EXHAUSTED, UNSUPPORTED, CALLBACK_ERROR = -32025, -32026, -32027


class EventError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def credential_of(db: Session, bearer: str) -> Credential:
    if oauth_server.is_access_token(bearer):
        found = db.scalar(select(OAuthGrant.id).where(OAuthGrant.access_hash == oauth_server._hash(bearer)))
        kind = "grant"
    elif tokens.is_pat(bearer):
        found = db.scalar(select(AccessToken.id).where(AccessToken.token_hash == tokens._hash(bearer)))
        kind = "token"
    else:
        found, kind = None, ""
    if found is None:
        raise EventError(FORBIDDEN, "Forbidden: subscribe with a connected app or a personal access token")
    return Credential(kind, found)


def signing_key(secret: object) -> bytes:
    if isinstance(secret, str) and secret.startswith("whsec_"):
        try:
            key = base64.b64decode(secret[6:], validate=True)
        except (binascii.Error, ValueError):
            key = b""
        if 24 <= len(key) <= 64:
            return key
    raise EventError(-32602, "Invalid params: delivery.secret must be whsec_ and base64 of 24 to 64 random bytes")


def _verify(sender: Sender, url: str, subscription_id: str, key: bytes, user_id: int) -> None:
    """The endpoint must echo a fresh challenge before anything else is sent to it (no flooding of a stranger's address)."""
    challenge = secrets.token_urlsafe(32)
    body = json.dumps({"type": "verification", "challenge": challenge}, separators=(",", ":")).encode()
    reason = "challenge_failed"
    try:
        status, answer = sender.post(url, subscription_id, [key], f"msg_verification_{secrets.token_hex(12)}", body, owner=user_id)
        if 200 <= status < 300:
            given = json.loads(answer).get("challenge")
            if isinstance(given, str) and hmac.compare_digest(given.encode(), challenge.encode()):
                return
        elif status >= 400:
            reason = "http_5xx" if status >= 500 else "http_4xx"
    except NotSent:
        raise EventError(EXHAUSTED, "ResourceExhausted: busy, try again in a minute", {"limit": "rate"}) from None
    except httpx.TimeoutException:
        reason = "timeout"
    except (httpx.HTTPError, Refused) as exc:
        reason = "tls_error" if "SSL" in str(exc) or "CERTIFICATE" in str(exc) else "connection_refused"
    except (ValueError, AttributeError, RecursionError):
        pass
    raise EventError(CALLBACK_ERROR, "CallbackEndpointError", {"reason": reason})


def subscription_id(user_id: int, url: str, name: str, arguments: dict) -> str:
    key = json.dumps([user_id, url, name, arguments], sort_keys=True, separators=(",", ":"))
    return "sub_" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _request(params: dict, valid: Callable) -> tuple[EventType, dict, str, dict]:
    name, arguments, delivery = params.get("name"), params.get("arguments"), params.get("delivery")
    arguments = {} if arguments is None else arguments
    kind = TYPES.get(name) if isinstance(name, str) else None
    if kind is None:
        raise EventError(NOT_FOUND, "NotFound: unknown event name (events/list names them)", {"kind": "event"})
    why = valid(kind.descriptor()["inputSchema"], arguments, "arguments")
    if not why and any(value is None for value in arguments.values()):  # it would filter on "is null" and never match
        why = "leave an argument out rather than sending null"
    if why:
        raise EventError(-32602, f"Invalid params: {why}")
    if not isinstance(delivery, dict):
        raise EventError(-32602, "Invalid params: delivery must be a webhook with a url")
    if delivery.get("mode", "webhook") != "webhook":
        raise EventError(UNSUPPORTED, "Unsupported: only webhook delivery is offered",
                         {"feature": "deliveryMode", "value": str(delivery["mode"])[:20]})
    url = delivery.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise EventError(-32602, "Invalid params: delivery.url must be an https address")
    return kind, arguments, url, delivery


def _milliseconds(params: dict, name: str) -> timedelta:
    asked = params[name]
    if type(asked) is not int or asked < 0:
        raise EventError(-32602, f"Invalid params: {name} must be a number of milliseconds")
    return timedelta(milliseconds=min(asked, 10**12))


def _ttl(params: dict) -> timedelta:
    if "ttlMs" not in params:
        return DEFAULT_TTL
    if params["ttlMs"] is None:  # no expiry is not granted: the longest finite one is
        return MAX_TTL
    return max(MIN_TTL, min(_milliseconds(params, "ttlMs"), MAX_TTL))


def _replay(params: dict) -> tuple[int | None, timedelta | None]:
    """(the cursor to replay from, how far back at most)."""
    cursor = params.get("cursor")
    if cursor is not None and not (isinstance(cursor, str) and cursor.isascii() and cursor.isdigit() and len(cursor) < 19):
        raise EventError(-32602, "Invalid params: cursor must be one this server gave, or null")
    max_age = None if params.get("maxAgeMs") is None else _milliseconds(params, "maxAgeMs")
    return None if cursor is None else int(cursor), max_age


def _start(db: Session, kind: EventType, user_id: int, cursor: int | None, max_age: timedelta | None,
           now: datetime) -> tuple[int, bool]:
    """Where a new subscription starts, and whether events after the caller's cursor are skipped by that."""
    head = kind.head(db, user_id)
    if cursor is None:
        return head, False
    start = min(cursor, head)
    floor = kind.head(db, user_id, now - max_age) if max_age is not None else 0
    gone = False  # the row the cursor names was deleted, and maybe others after it
    if not kind.passes and cursor > 0:
        at = kind.after(db, user_id, {}, cursor - 1)
        gone = not at or at[0].position != cursor
    return max(start, floor), gone or floor > start


def _room(db: Session, user_id: int, ident: str) -> None:
    count = db.scalar(select(func.count()).select_from(EventSubscription).where(EventSubscription.user_id == user_id))
    if count >= MAX_SUBSCRIPTIONS and db.get(EventSubscription, ident) is None:
        raise EventError(EXHAUSTED, "ResourceExhausted: too many subscriptions", {"limit": "subscriptions", "max": MAX_SUBSCRIPTIONS})


def _limit(db: Session, server_secret: str, what: str, *limits: tuple[int, tuple]) -> None:
    """Count this call for each (allowed a minute, whose), under a keyed hash so the counters name no one. One over its own limit
    stops there: it does not use up the next, shared one."""
    def count(whose: tuple) -> int:
        return hit(db, hmac.new(server_secret.encode(), repr(("events", *whose)).encode(), "sha256").hexdigest(), int(time.time() // 60))

    over = any(count(whose) > allowed for allowed, whose in limits)
    db.commit()
    if over:
        raise EventError(EXHAUSTED, f"ResourceExhausted: too many {what}, try again in a minute", {"limit": "rate"})


def subscribe(db: Session, sender: Sender, server_secret: str, user_id: int, credential: Credential, params: dict,
              valid: Callable) -> dict:
    kind, arguments, url, delivery = _request(params, valid)
    try:
        host = sender.check(url)
    except Refused as exc:
        raise EventError(-32602, f"Invalid params: delivery.url: {exc.reason}") from None
    key, (cursor, max_age), ttl, now = signing_key(delivery.get("secret")), _replay(params), _ttl(params), utcnow()
    _limit(db, server_secret, "subscribe calls", (SUBSCRIBES_A_MINUTE, (user_id,)))
    db.execute(delete(EventSubscription).where(EventSubscription.user_id == user_id, EventSubscription.expires_at <= now))
    db.commit()

    ident = subscription_id(user_id, url, kind.name, arguments)
    _room(db, user_id, ident)
    verified = db.scalar(select(EventSubscription.id).where(EventSubscription.user_id == user_id,
                                                            EventSubscription.url == url).limit(1)) is not None
    db.commit()  # no connection held while the endpoint answers
    if not verified:
        # per account, so one cannot use up a shared callback host for everyone; and a ceiling across accounts against flooding
        _limit(db, server_secret, "verifications for this host", (VERIFICATIONS_PER_HOST, (user_id, host)),
               (VERIFICATIONS_PER_HOST_ALL, ("everyone", host)))
        _verify(sender, url, ident, key, user_id)
    start, truncated = _start(db, kind, user_id, cursor, max_age, now)
    db.commit()

    locks.lock_account(db, user_id)  # one at a time from here to the commit: the count holds, whatever ran meanwhile
    if db.scalar(select(User.id).where(User.id == user_id)) is None:
        raise EventError(FORBIDDEN, "Forbidden: this account was deleted")
    _room(db, user_id, ident)
    row = db.get(EventSubscription, ident, with_for_update=True, populate_existing=True)
    if row is None:
        row = EventSubscription(id=ident, user_id=user_id, name=kind.name, arguments=arguments, url=url, cursor=start, created_at=now)
        db.add(row)
    else:  # a refresh goes on from where it was
        truncated = row.skipped or oauth_server._aware(row.expires_at) <= utcnow()  # it lapsed meanwhile: deletions went unmarked
        _rotate(row, server_secret, key, now)
    row.secret = box(server_secret).encrypt(key)
    row.credential_kind, row.credential_id = credential.kind, credential.id
    row.expires_at, row.skipped = now + ttl, False
    db.commit()

    dispatch(db, sender, server_secret, user_id)  # what is waiting and due
    left = db.get(EventSubscription, ident, with_for_update=True, populate_existing=True)
    position = watermark(left.cursor, left.failed) if left else None
    if left and left.skipped:
        truncated, left.skipped = True, False
    db.commit()
    return {"resultType": "complete", "id": ident, "refreshBefore": iso(now + ttl),
            "cursor": None if position is None else str(position), "truncated": truncated}


def _rotate(row: EventSubscription, server_secret: str, key: bytes, now: datetime) -> None:
    """If the key is a new one: keep the old for a while, and try again from the start (it may be the repair)."""
    old = unseal(server_secret, row.secret)
    if old == key:
        return
    row.failed = {p: [0, 0, before] for p, (_, _, before) in row.failed.items()}
    if old is not None:
        row.previous_secret, row.previous_until = row.secret, now + ROTATION_GRACE


def unsubscribe(db: Session, user_id: int, params: dict, valid: Callable) -> dict:
    """Only ever the caller's own: the key includes the person."""
    kind, arguments, url, _ = _request(params, valid)
    gone = db.execute(delete(EventSubscription).where(
        EventSubscription.user_id == user_id, EventSubscription.id == subscription_id(user_id, url, kind.name, arguments)))
    db.commit()
    if not gone.rowcount:
        raise EventError(NOT_FOUND, "NotFound: no such subscription", {"kind": "subscription"})
    return {"resultType": "complete"}
