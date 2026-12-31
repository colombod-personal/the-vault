"""MCP Events (SEP-3415, ``io.modelcontextprotocol/events``, Beta): webhook delivery only.

The specification is modelcontextprotocol/ext-events, ``specification/beta/events/events.mdx`` (docs/mcp-extensions.md).

There is no background worker: what is pending is sent after a request that changed something (``dispatch``), and on every
subscribe or refresh. Each event type reads a table that already exists and the cursor is its row id, so nothing is queued and a
delivery that failed is read again. Payloads carry ids and facts, never a list, a name the person typed or a file name.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import catalog_queries, locks, oauth_server, tokens
from . import provenance as prov
from .api.schemas import MAX_ID
from .file_fetch import Refused
from .models import (EVENT_WRITES_LOCK, AccessToken, Card, Deck, DeckVersion, Entry, EventSubscription, Import, LegalityChange,
                     OAuthGrant, User, utcnow)
from .ratelimit import hit
from .webhook_sender import MAX_CONCURRENT_SENDS, TIMEOUT_SECONDS, NotSent, Sender, sign  # noqa: F401 - part of this module's face

log = logging.getLogger("vault.events")

MAX_SUBSCRIPTIONS = 10  # per person
DEFAULT_TTL = timedelta(hours=1)
MIN_TTL, MAX_TTL = timedelta(minutes=5), timedelta(hours=24)  # no subscription without an end
SUBSCRIBES_A_MINUTE = 30
VERIFICATIONS_PER_HOST, VERIFICATIONS_PER_HOST_ALL = 10, 600  # a minute, per account and across accounts
BATCH = 20  # events per subscription per dispatch
BUDGET_SECONDS = 8.0  # for one person's dispatch: a slow receiver must not hold a write request for long
STOP_AFTER = 3  # failures in a row in one dispatch: the endpoint is down, the rest waits
GIVE_UP_AFTER = 5  # attempts at one event, spaced out by RETRY_AFTER (7.5 minutes in all), before it is abandoned
RETRY_AFTER = timedelta(seconds=30)  # doubled after each failure
MIN_SEND_SECONDS = 1.0  # less of the budget than this left: don't start a send that would be counted as the receiver's failure
WRITERS_WAIT = "2s"  # for writers in flight (a long import): past it, what is pending goes out after a later change
ROTATION_GRACE = timedelta(minutes=10)
# The extension's error codes (its "Error Handling" table).
NOT_FOUND, FORBIDDEN, EXHAUSTED, UNSUPPORTED, CALLBACK_ERROR = -32023, -32024, -32025, -32026, -32027


class EventError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _iso(value: datetime) -> str:
    value = oauth_server._aware(value)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# -- event types -----------------------------------------------------------------------------------------------------
#
# The cursor is a row id, and ids are not committed in the order they are given out: row 10 can appear after row 11. So
# whoever inserts an import or a deck version first takes this person's write lock, shared (vault.models), and a reader takes
# it alone: it waits for writers in flight and holds off new ids until the caller commits, at once. It holds no other lock.


def _after_writers(read: Callable) -> Callable:
    def waiting(db: Session, user_id: int, *rest):
        db.execute(text(f"SET LOCAL lock_timeout = '{WRITERS_WAIT}'"))
        db.execute(select(func.pg_advisory_xact_lock(EVENT_WRITES_LOCK, user_id)))
        return read(db, user_id, *rest)

    return waiting


@dataclass(frozen=True)
class Occurrence:
    position: int
    timestamp: str
    data: dict


@dataclass(frozen=True)
class EventType:
    name: str
    title: str
    description: str
    arguments: dict  # inputSchema properties
    payload: dict  # payloadSchema properties
    head: Callable[..., int]  # (db, user id, before=None): the latest position, or the latest older than ``before``
    after: Callable[[Session, int, dict, int], list[Occurrence]]  # (db, user id, arguments, position), oldest first
    passes: bool = False  # rows that don't match now never will: the cursor moves past them (a card added later is not news)

    def descriptor(self) -> dict:
        def schema(properties: dict, required: list[str]) -> dict:
            return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

        return {"name": self.name, "title": self.title, "description": self.description, "delivery": ["webhook"],
                "inputSchema": schema(self.arguments, []), "payloadSchema": schema(self.payload, list(self.payload))}


@_after_writers
def _import_head(db: Session, user_id: int, before: datetime | None = None) -> int:
    query = select(func.max(Import.id)).where(Import.user_id == user_id)
    return db.scalar(query.where(Import.created_at < before) if before else query) or 0


@_after_writers
def _imports(db: Session, user_id: int, arguments: dict, position: int) -> list[Occurrence]:
    rows = db.scalars(select(Import).where(Import.user_id == user_id, Import.id > position).order_by(Import.id).limit(BATCH))
    return [Occurrence(i.id, _iso(i.created_at), {"change_id": i.id, "kind": i.kind, "copies": i.copies}) for i in rows]


@_after_writers
def _deck_head(db: Session, user_id: int, before: datetime | None = None) -> int:
    query = select(func.max(DeckVersion.id)).join(Deck, Deck.id == DeckVersion.deck_id).where(Deck.user_id == user_id)
    return db.scalar(query.where(DeckVersion.created_at < before) if before else query) or 0


@_after_writers
def _decks(db: Session, user_id: int, arguments: dict, position: int) -> list[Occurrence]:
    query = (select(DeckVersion).join(Deck, Deck.id == DeckVersion.deck_id)
             .where(Deck.user_id == user_id, DeckVersion.id > position))
    if "deck_id" in arguments:
        query = query.where(Deck.id == arguments["deck_id"])  # someone else's id matches nothing: no sign it exists
    rows = db.scalars(query.order_by(DeckVersion.id).limit(BATCH))
    return [Occurrence(v.id, _iso(v.created_at), {"deck_id": v.deck_id, "version_id": v.id, "change": v.source}) for v in rows]


def _legality_head(db: Session, user_id: int, before: datetime | None = None) -> int:
    query = select(func.max(LegalityChange.id))
    return db.scalar(query.where(LegalityChange.observed_on <= before.date()) if before else query) or 0


def _legality(db: Session, user_id: int, arguments: dict, position: int) -> list[Occurrence]:
    owned = (select(Card.oracle_id, func.min(Card.name).label("name")).join(Entry, Entry.scryfall_id == Card.scryfall_id)
             .where(Entry.user_id == user_id).group_by(Card.oracle_id).subquery())
    query = (select(LegalityChange, owned.c.name).join(owned, owned.c.oracle_id == LegalityChange.oracle_id)
             .where(LegalityChange.id > position))
    if "format" in arguments:
        query = query.where(LegalityChange.format == arguments["format"])
    found = []
    for change, name in db.execute(query.order_by(LegalityChange.id).limit(BATCH)):
        day: date = change.observed_on
        source = prov.computed("legality change log: the Vault compared Scryfall's legalities between daily loads",
                               catalog_queries.provenance_for(db, "oracle_cards"), as_of=day)
        found.append(Occurrence(change.id, f"{day.isoformat()}T00:00:00Z", {
            "oracle_id": change.oracle_id, "name": name, "format": change.format, "old": change.old or "not_legal",
            "new": change.new or "not_legal", "observed_on": day.isoformat(),
            "provenance": [source.model_dump(exclude_none=True)]}))
    return found


STRING, INTEGER = {"type": "string"}, {"type": "integer"}
TYPES: dict[str, EventType] = {t.name: t for t in (
    EventType("collection.changed", "Collection changed",
              "Fires when the person's collection changes: a file import, a change made by an assistant, a move between "
              "buckets, a reset or an undo. Read the collection with the tools to see what changed.",
              {}, {"change_id": INTEGER, "kind": STRING, "copies": INTEGER}, _import_head, _imports),
    EventType("deck.changed", "Deck changed",
              "Fires when a saved deck's cards change, including a change made by this assistant. Optionally for one deck.",
              {"deck_id": {**INTEGER, "minimum": 1, "maximum": MAX_ID, "description": "Only this saved deck (from list_decks)."}},
              {"deck_id": INTEGER, "version_id": INTEGER, "change": STRING}, _deck_head, _decks),
    EventType("legality.changed", "A card you own changed legality",
              "Fires when a card in the person's collection is banned, restricted, unbanned or enters or leaves a format "
              "(from Scryfall's card data, checked daily; delivered at the next refresh or change). Optionally for one format.",
              {"format": {**STRING, "maxLength": 40, "description": "A format as Scryfall names it, such as commander or modern."}},
              {"oracle_id": STRING, "name": STRING, "format": STRING, "old": STRING, "new": STRING, "observed_on": STRING,
               "provenance": {"type": "array", "items": {"type": "object"}}}, _legality_head, _legality, passes=True),
)}


def listing() -> list[dict]:
    return [t.descriptor() for t in TYPES.values()]


# -- who is asking ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    """The connection a subscription was made with: it ends when this does (revoked, signed out, expired)."""
    kind: str  # "grant" (a connected app) or "token" (a personal access token)
    id: int

    def alive(self, db: Session, user_id: int) -> bool:
        grant = self.kind == "grant"
        row = db.get(OAuthGrant if grant else AccessToken, self.id)
        return (row is not None and row.user_id == user_id and "read" in (row.access_scopes if grant else row.scopes).split()
                and oauth_server._aware(row.refresh_expires if grant else row.expires_at) > utcnow())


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


# -- secrets and signatures ------------------------------------------------------------------------------------------


def _box(server_secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"vault-event-secrets:" + server_secret.encode()).digest()))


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


# -- subscribing -----------------------------------------------------------------------------------------------------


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


def _ttl(params: dict) -> timedelta:
    if "ttlMs" not in params:
        return DEFAULT_TTL
    asked = params["ttlMs"]
    if asked is None:  # no expiry is not granted: the longest finite one is
        return MAX_TTL
    if not isinstance(asked, int) or isinstance(asked, bool) or asked < 0:
        raise EventError(-32602, "Invalid params: ttlMs must be a number of milliseconds")
    return max(MIN_TTL, min(timedelta(milliseconds=min(asked, 10**12)), MAX_TTL))


def subscribe(db: Session, sender: Sender, server_secret: str, user_id: int, credential: Credential, params: dict,
              valid: Callable) -> dict:
    kind, arguments, url, delivery = _request(params, valid)
    try:
        host = sender.check(url)
    except Refused as exc:
        raise EventError(-32602, f"Invalid params: delivery.url: {exc.reason}") from None
    key = signing_key(delivery.get("secret"))
    cursor = params.get("cursor")
    if cursor is not None and not (isinstance(cursor, str) and cursor.isascii() and cursor.isdigit() and len(cursor) < 19):
        raise EventError(-32602, "Invalid params: cursor must be one this server gave, or null")
    max_age = params.get("maxAgeMs")
    if max_age is not None and not (type(max_age) is int and max_age >= 0):
        raise EventError(-32602, "Invalid params: maxAgeMs must be a number of milliseconds")
    ttl, now = _ttl(params), utcnow()
    minute = int(time.time() // 60)

    def counted(*of: object) -> int:  # under a keyed hash, so the counters name no one
        return hit(db, hmac.new(server_secret.encode(), repr(("events", *of)).encode(), "sha256").hexdigest(), minute)

    if counted(user_id) > SUBSCRIBES_A_MINUTE:
        db.commit()
        raise EventError(EXHAUSTED, "ResourceExhausted: too many subscribe calls, try again in a minute", {"limit": "rate"})
    db.execute(delete(EventSubscription).where(EventSubscription.user_id == user_id, EventSubscription.expires_at <= now))
    db.commit()

    ident = subscription_id(user_id, url, kind.name, arguments)

    def full() -> None:
        count = db.scalar(select(func.count()).select_from(EventSubscription).where(EventSubscription.user_id == user_id))
        if count >= MAX_SUBSCRIPTIONS and db.get(EventSubscription, ident) is None:
            raise EventError(EXHAUSTED, "ResourceExhausted: too many subscriptions",
                             {"limit": "subscriptions", "max": MAX_SUBSCRIPTIONS})

    full()
    verified = db.scalar(select(EventSubscription.id).where(EventSubscription.user_id == user_id,
                                                            EventSubscription.url == url).limit(1)) is not None
    db.commit()  # no connection held while the endpoint answers
    if not verified:
        # per account, so one cannot use up a shared callback host for everyone; and a ceiling across accounts against flooding
        if counted(user_id, host) > VERIFICATIONS_PER_HOST or counted("everyone", host) > VERIFICATIONS_PER_HOST_ALL:
            db.commit()
            raise EventError(EXHAUSTED, "ResourceExhausted: too many verifications for this host", {"limit": "rate"})
        db.commit()
        _verify(sender, url, ident, key, user_id)
    head = kind.head(db, user_id)
    floor = 0  # replay starts no earlier than maxAgeMs ago
    if cursor is not None and max_age is not None:
        floor = kind.head(db, user_id, now - timedelta(milliseconds=min(max_age, 10**12)))
    gone = False
    if cursor is not None and not kind.passes and int(cursor) > 0:
        at = kind.after(db, user_id, {}, int(cursor) - 1)
        gone = not at or at[0].position != int(cursor)
    db.commit()
    locks.lock_account(db, user_id)  # one at a time from here to the commit: the count holds, whatever ran meanwhile
    if db.scalar(select(User.id).where(User.id == user_id)) is None:
        raise EventError(FORBIDDEN, "Forbidden: this account was deleted")
    full()
    row = db.get(EventSubscription, ident, with_for_update=True, populate_existing=True)
    truncated = False
    if row is None:
        start = head if cursor is None else min(int(cursor), head)
        truncated = gone or floor > start
        row = EventSubscription(id=ident, user_id=user_id, name=kind.name, arguments=arguments, url=url,
                                cursor=max(start, floor), created_at=now)
        db.add(row)
    else:
        truncated = row.skipped
        old = _open(server_secret, row.secret)
        if old != key:  # a new key may be the repair: try again from the start
            row.failed = {p: [0, 0, before] for p, (_, _, before) in row.failed.items()}
            if old is not None:
                row.previous_secret, row.previous_until = row.secret, now + ROTATION_GRACE
    row.secret = _box(server_secret).encrypt(key)
    row.credential_kind, row.credential_id = credential.kind, credential.id
    row.expires_at, row.skipped = now + ttl, False
    refresh_before = row.expires_at
    db.commit()
    dispatch(db, sender, server_secret, user_id)  # what is waiting and due
    left = db.get(EventSubscription, ident, with_for_update=True, populate_existing=True)
    position = _watermark(left.cursor, left.failed) if left else None
    if left and left.skipped:
        truncated, left.skipped = True, False
    db.commit()
    return {"resultType": "complete", "id": ident, "refreshBefore": _iso(refresh_before),
            "cursor": None if position is None else str(position), "truncated": truncated}


def unsubscribe(db: Session, user_id: int, params: dict, valid: Callable) -> dict:
    """Only ever the caller's own: the key includes the person."""
    kind, arguments, url, _ = _request(params, valid)
    gone = db.execute(delete(EventSubscription).where(
        EventSubscription.user_id == user_id, EventSubscription.id == subscription_id(user_id, url, kind.name, arguments)))
    db.commit()
    if not gone.rowcount:
        raise EventError(NOT_FOUND, "NotFound: no such subscription", {"kind": "subscription"})
    return {"resultType": "complete"}


# -- delivering ------------------------------------------------------------------------------------------------------


def _open(server_secret: str, sealed: bytes) -> bytes | None:
    try:
        return _box(server_secret).decrypt(sealed)
    except InvalidToken:
        return None


def _keys(server_secret: str, row: EventSubscription) -> list[bytes]:
    """The keys to sign with: the one before too, for a while after a change."""
    old = row.previous_secret if row.previous_until and oauth_server._aware(row.previous_until) > utcnow() else None
    return [key for sealed in (row.secret, old) if sealed and (key := _open(server_secret, sealed))]


def dispatch(db: Session, sender: Sender, server_secret: str, user_id: int) -> int:
    """Send what is pending on this person's live subscriptions. Returns how many were accepted. Delivery is at least once:
    two requests at once may both send an event, with the same ``webhook-id``, which the receiver drops."""
    started, sent, now = time.monotonic(), 0, utcnow()
    idents = list(db.scalars(select(EventSubscription.id).where(EventSubscription.user_id == user_id,
                                                                EventSubscription.expires_at > now)
                             .order_by(EventSubscription.created_at).limit(MAX_SUBSCRIPTIONS)))
    if not idents:
        return 0  # most people: one read, nothing else
    db.commit()
    for ident in idents:
        if BUDGET_SECONDS - (time.monotonic() - started) < MIN_SEND_SECONDS:
            break
        try:
            sent += _deliver(db, sender, server_secret, user_id, ident, started)
        except OperationalError as exc:
            db.rollback()
            log.info("event dispatch put off: %s", type(exc.orig).__name__)
            if getattr(exc.orig, "sqlstate", None) == "55P03":  # writers in flight: the others wait on the same lock
                break
        except Exception as exc:  # noqa: BLE001  (one subscription's trouble is not the next one's)
            db.rollback()
            log.warning("event dispatch failed for one subscription: %s", type(exc).__name__)
    return sent


def _deliver(db: Session, sender: Sender, server_secret: str, user_id: int, ident: str, started: float) -> int:
    sent = 0
    row = db.get(EventSubscription, ident)
    if row is None:
        return 0
    url, position, failed = row.url, row.cursor, dict(row.failed)
    keys = _keys(server_secret, row)
    kind = TYPES.get(row.name)
    # Access is rechecked at delivery: a revoked app or token, or a type that is gone, ends the subscription.
    if not keys or kind is None or not Credential(row.credential_kind, row.credential_id).alive(db, user_id):
        db.commit()
        if not keys or _terminate(sender, url, ident, keys, kind is None, user_id):
            db.execute(delete(EventSubscription).where(EventSubscription.id == ident))
            db.commit()
        return 0
    head = kind.head(db, user_id) if kind.passes else None  # read first: what is added meanwhile stays ahead
    # Each event is retried on its own: those due again, then what is new.
    pending, lost = [], []
    for at in sorted(int(p) for p, (_, due, _) in failed.items() if due <= time.time()):
        again = kind.after(db, user_id, row.arguments, at - 1)
        if again and again[0].position == at:
            pending.append(again[0])
        else:
            lost.append(at)  # its row is gone
            del failed[str(at)]
    waiting = sum(due > time.time() for _, due, _ in failed.values())
    take = waiting < STOP_AFTER  # as many as that waiting for their next try: the endpoint is down
    fresh = kind.after(db, user_id, row.arguments, position) if take else []
    db.commit()  # no lock and no connection held while the endpoint answers
    for at in lost:
        _settle(db, ident, at, skipped=True)

    def live() -> bool:
        """Asked before every POST: unsubscribing or disconnecting while a batch goes out stops the rest of it."""
        db.expire_all()
        current = db.get(EventSubscription, ident)
        on = (current is not None and oauth_server._aware(current.expires_at) > utcnow()
              and Credential(current.credential_kind, current.credential_id).alive(db, user_id))
        db.commit()
        return on

    in_a_row = 0
    for item in pending + fresh:
        left = BUDGET_SECONDS - (time.monotonic() - started)
        if left < MIN_SEND_SECONDS or in_a_row >= STOP_AFTER or not live():
            break
        # one message is one event on one subscription: the same id on every retry, and not made from the eventId
        message_id = "msg_" + hmac.new(server_secret.encode(), f"{ident}:{item.position}".encode(), "sha256").hexdigest()[:32]
        tries, _, before = failed.pop(str(item.position), (0, 0, position))
        position = max(position, item.position)
        body = json.dumps({"eventId": f"evt_{kind.name}_{item.position}", "name": kind.name, "timestamp": item.timestamp,
                           "data": item.data, "cursor": str(_watermark(position, failed))},
                          separators=(",", ":"), ensure_ascii=False).encode()
        try:
            status, _ = sender.post(url, ident, keys, message_id, body, min(left, TIMEOUT_SECONDS), owner=user_id)
        except NotSent:
            break
        except (httpx.HTTPError, Refused) as exc:
            status = None
            log.info("event delivery failed: %s", type(exc).__name__)  # never the address: it can carry a secret
        if status is not None and 200 <= status < 300:
            sent, in_a_row = sent + 1, 0
            _settle(db, ident, item.position)
        elif status in (410, 413) or tries + 1 >= GIVE_UP_AFTER:  # those two are never retried
            _settle(db, ident, item.position, skipped=True)  # abandoned: the next refresh says so (truncated)
        else:
            in_a_row += 1
            again = [tries + 1, time.time() + RETRY_AFTER.total_seconds() * 2 ** tries, before]
            failed[str(item.position)] = again
            _settle(db, ident, item.position, retry=again)
        if status is None:
            break  # no answer: the time left is for the other subscriptions
    else:
        if head is not None and take and len(fresh) < BATCH:
            _settle(db, ident, head, only_cursor=True)
    return sent


def _watermark(position: int, failed: dict) -> int:
    """Everything at or before it was accepted or abandoned, so the client may keep it."""
    return min([position, *(before for _, _, before in failed.values())])


def _settle(db: Session, ident: str, position: int, *, retry: list | None = None, skipped: bool = False,
            only_cursor: bool = False) -> None:
    """Record what happened to one event, on the row as it is now: another request may be delivering too."""
    row = db.get(EventSubscription, ident, with_for_update=True, populate_existing=True)
    if row is not None and not ((retry or skipped) and position <= row.cursor and str(position) not in row.failed):
        failed = {p: v for p, v in row.failed.items() if only_cursor or p != str(position)}
        row.failed = {**failed, str(position): retry} if retry else failed
        row.cursor, row.skipped = max(row.cursor, position), row.skipped or skipped
    db.commit()


def _terminate(sender: Sender, url: str, ident: str, keys: list[bytes], type_gone: bool, user_id: int) -> bool:
    """Tell the endpoint the subscription is over (one try). False: nothing was sent, ask again later."""
    error = ({"code": NOT_FOUND, "message": "NotFound", "data": {"kind": "event"}} if type_gone else
             {"code": FORBIDDEN, "message": "Forbidden", "data": {"reason": "Access revoked"}})
    body = json.dumps({"type": "terminated", "error": error}, separators=(",", ":")).encode()
    try:
        sender.post(url, ident, keys, f"msg_terminated_{secrets.token_hex(12)}", body, owner=user_id)
    except NotSent:
        return False
    except (Refused, httpx.HTTPError) as exc:
        log.info("terminated notice not delivered: %s", type(exc).__name__)
    return True


def ending(db: Session, server_secret: str, user_id: int) -> list[tuple[str, str, list[bytes]]]:
    """What to tell once the account is gone. A read only: the caller holds the account lock until it has erased."""
    rows = db.scalars(select(EventSubscription).where(EventSubscription.user_id == user_id)).all()
    return [(r.url, r.id, keys) for r in rows if (keys := _keys(server_secret, r))]


def notify_ended(sender: Sender, targets: list[tuple[str, str, list[bytes]]], user_id: int) -> None:
    """After the erasure was committed: tell each endpoint, within the usual budget."""
    until = time.monotonic() + BUDGET_SECONDS - MIN_SEND_SECONDS
    for url, ident, keys in targets:
        while time.monotonic() < until and not _terminate(sender, url, ident, keys, False, user_id):
            time.sleep(0.1)  # the send slots are busy, and there is no later: the subscription is gone
