"""MCP Events: webhook subscriptions, so an assistant (an OpenAI dot, ChatGPT) hears about changes without being asked to look.

The wire format is the one ChatGPT and dots implement (developers.openai.com/plugins/build/mcp-events, read 2026-12-31): the
``events`` capability, ``events/list``, ``events/subscribe``, ``events/unsubscribe``, Standard Webhooks signatures with
``webhook-id`` equal to ``eventId``, a challenge before anything is delivered, and ``-32015`` when the callback fails it. It is
the draft behind SEP-3415; only webhook delivery is offered (docs/mcp-extensions.md).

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
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import catalog_queries, locks, oauth_server, tokens
from . import provenance as prov
from .api.schemas import MAX_ID
from .file_fetch import Refused, check_url, public_address, system_resolver
from .models import (EVENT_WRITES_LOCK, AccessToken, Card, Deck, DeckVersion, Entry, EventSubscription, Import, LegalityChange,
                     OAuthGrant)
from .oauth_clients import interleaved
from .ratelimit import hit

log = logging.getLogger("vault.events")

MAX_SUBSCRIPTIONS = 10  # per person
DEFAULT_TTL = timedelta(hours=1)
MIN_TTL, MAX_TTL = timedelta(minutes=5), timedelta(hours=24)  # no subscription without an end
SUBSCRIBES_A_MINUTE = 30
BATCH = 20  # events per subscription per dispatch
BUDGET_SECONDS = 8.0  # for one person's dispatch: a slow receiver must not hold a write request for long
TIMEOUT_SECONDS = 4.0
GIVE_UP_AFTER = 8  # failed deliveries of one event, spaced out by RETRY_AFTER, before it is skipped (about an hour)
RETRY_AFTER = timedelta(seconds=30)  # doubled after each failure, up to RETRY_AT_MOST
RETRY_AT_MOST = timedelta(minutes=30)
MIN_SEND_SECONDS = 1.0  # less of the budget than this left: don't start a send that would be counted as the receiver's failure
MAX_CONCURRENT_SENDS = 8  # across everyone: slow receivers can't take all of the server's threads
MAX_ADDRESSES = 3  # of a callback host's addresses, taking turns between IPv4 and IPv6
MAX_URL = 2048
WRITERS_WAIT = "2s"  # for writers in flight (a long import): past it, what is pending goes out after a later change
ROTATION_GRACE = timedelta(minutes=10)
ANSWER_LIMIT = 64 * 1024  # of a receiver's answer: only the challenge is read
CALLBACK_ERROR = -32015  # ChatGPT's CallbackEndpointError


class EventError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    value = _aware(value)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# -- event types -----------------------------------------------------------------------------------------------------
#
# The cursor is a row id, and ids are not committed in the order they are given out: row 10 can appear after row 11. So
# whoever inserts an import or a deck version first takes this person's write lock, shared (vault.models), and a reader takes
# it alone: it waits for writers in flight and holds off new ids until the caller commits, at once. It holds no other lock.


def _wait_for_writers(db: Session, user_id: int) -> None:
    db.execute(text(f"SET LOCAL lock_timeout = '{WRITERS_WAIT}'"))
    db.execute(select(func.pg_advisory_xact_lock(EVENT_WRITES_LOCK, user_id)))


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
    head: Callable[[Session, int], int]  # the position "from now on" starts after
    after: Callable[[Session, int, dict, int], list[Occurrence]]  # (db, user id, arguments, position), oldest first
    passes: bool = False  # rows that don't match now never will: the cursor moves past them (a card added later is not news)

    def descriptor(self) -> dict:
        def schema(properties: dict, required: list[str]) -> dict:
            return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

        return {"name": self.name, "title": self.title, "description": self.description, "delivery": ["webhook"],
                "inputSchema": schema(self.arguments, []), "payloadSchema": schema(self.payload, list(self.payload))}


def _import_head(db: Session, user_id: int) -> int:
    _wait_for_writers(db, user_id)
    return db.scalar(select(func.max(Import.id)).where(Import.user_id == user_id)) or 0


def _imports(db: Session, user_id: int, arguments: dict, position: int) -> list[Occurrence]:
    _wait_for_writers(db, user_id)
    rows = db.scalars(select(Import).where(Import.user_id == user_id, Import.id > position).order_by(Import.id).limit(BATCH))
    return [Occurrence(i.id, _iso(i.created_at), {"change_id": i.id, "kind": i.kind, "copies": i.copies}) for i in rows]


def _deck_head(db: Session, user_id: int) -> int:
    _wait_for_writers(db, user_id)
    return db.scalar(select(func.max(DeckVersion.id)).join(Deck, Deck.id == DeckVersion.deck_id)
                     .where(Deck.user_id == user_id)) or 0


def _decks(db: Session, user_id: int, arguments: dict, position: int) -> list[Occurrence]:
    _wait_for_writers(db, user_id)
    query = (select(DeckVersion).join(Deck, Deck.id == DeckVersion.deck_id)
             .where(Deck.user_id == user_id, DeckVersion.id > position))
    if "deck_id" in arguments:
        query = query.where(Deck.id == arguments["deck_id"])  # someone else's id matches nothing: no sign it exists
    rows = db.scalars(query.order_by(DeckVersion.id).limit(BATCH))
    return [Occurrence(v.id, _iso(v.created_at), {"deck_id": v.deck_id, "version_id": v.id, "change": v.source}) for v in rows]


def _legality_head(db: Session, user_id: int) -> int:
    return db.scalar(select(func.max(LegalityChange.id))) or 0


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
              {"format": {**STRING, "description": "A format as Scryfall names it, such as commander or modern."}},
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
        if self.kind == "grant":
            row = db.get(OAuthGrant, self.id)
            end = row.refresh_expires if row else None
        else:
            row = db.get(AccessToken, self.id)
            end = row.expires_at if row else None
        if row is None or row.user_id != user_id:
            return False
        return (end if end.tzinfo else end.replace(tzinfo=timezone.utc)) > _now()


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
        raise EventError(-32024, "Forbidden: subscribe with a connected app or a personal access token")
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


def sign(key: bytes, message_id: str, timestamp: str, body: bytes) -> str:
    return "v1," + base64.b64encode(hmac.digest(key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256)).decode()


# -- sending ---------------------------------------------------------------------------------------------------------


class Busy(Refused):
    """Every send slot is taken: nothing was contacted, so it is not the receiver's failure."""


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
        if not isinstance(url, str) or len(url) > MAX_URL:
            raise Refused("not an address", kind="cannot_hand_over")
        return check_url(url, (urlsplit(url).hostname or "",))

    def post(self, url: str, subscription_id: str, keys: list[bytes], message_id: str, body: bytes,
             timeout: float = TIMEOUT_SECONDS) -> tuple[int, bytes]:
        """(status, start of the answer). Raises ``Refused`` or ``httpx.HTTPError``."""
        host = self.check(url)
        stamp = str(int(time.time()))
        headers = {"Content-Type": "application/json", "webhook-id": message_id, "webhook-timestamp": stamp,
                   "webhook-signature": " ".join(sign(k, message_id, stamp, body) for k in keys),
                   "X-MCP-Subscription-Id": subscription_id, "User-Agent": "TheVault-events/1", "Accept-Encoding": "identity"}
        if not self._slots.acquire(blocking=False):
            raise Busy("every send slot is busy")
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
        cut = worker.is_alive()
        if cut:  # still reading headers or a chunk: httpx times out each read, not the whole send
            for stream in streams:
                try:
                    stream.get_extra_info("socket").shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    pass  # already closed
            worker.join(0.5)
        if cut:  # whatever error ending the connection raised in the worker, it was too slow
            raise httpx.ReadTimeout("too slow")
        if "answer" in outcome:
            return outcome["answer"]
        if "error" in outcome:
            raise outcome["error"]
        raise httpx.ReadTimeout("too slow")  # the worker ends at its own timeouts and gives its slot back

    def _send(self, url: str, host: str, headers: dict, body: bytes, deadline: float, watch) -> tuple[int, bytes]:
        addresses: list = [None]
        if self.transport is None:  # pin: resolve now, refuse anything not public, connect to that address
            try:
                found = self.resolver(host)
            except OSError:
                raise Refused("host does not resolve") from None
            if not found or not all(public_address(a) for a in found):
                raise Refused("host resolves to a non-public address")
            addresses = interleaved(list(found))[:MAX_ADDRESSES]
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


def _verify(sender: Sender, url: str, subscription_id: str, key: bytes) -> None:
    """The endpoint must echo a fresh challenge before anything else is sent to it (no flooding of a stranger's address)."""
    challenge = secrets.token_urlsafe(32)
    body = json.dumps({"type": "verification", "challenge": challenge}, separators=(",", ":")).encode()
    reason = "challenge_failed"
    try:
        status, answer = sender.post(url, subscription_id, [key], f"msg_verification_{secrets.token_hex(12)}", body)
        if 200 <= status < 300:
            given = json.loads(answer).get("challenge")
            if isinstance(given, str) and hmac.compare_digest(given.encode(), challenge.encode()):
                return
        elif status >= 400:
            reason = "http_5xx" if status >= 500 else "http_4xx"
    except Busy:
        raise EventError(-32025, "ResourceExhausted: busy, try again in a minute", {"limit": "rate"}) from None
    except httpx.TimeoutException:
        reason = "timeout"
    except (httpx.HTTPError, Refused):
        reason = "connection_refused"
    except (ValueError, AttributeError):
        pass
    raise EventError(CALLBACK_ERROR, "CallbackEndpointError", {"reason": reason})


# -- subscribing -----------------------------------------------------------------------------------------------------


def subscription_id(user_id: int, url: str, name: str, arguments: dict) -> str:
    key = json.dumps([user_id, url, name, arguments], sort_keys=True, separators=(",", ":"))
    return "sub_" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _request(params: dict, valid: Callable) -> tuple[EventType, dict, str, dict]:
    name, arguments, delivery = params.get("name"), params.get("arguments") or {}, params.get("delivery")
    kind = TYPES.get(name) if isinstance(name, str) else None
    if kind is None:
        raise EventError(-32023, "NotFound: unknown event name (events/list names them)", {"kind": "event"})
    why = valid(kind.descriptor()["inputSchema"], arguments, "arguments")
    if not why and any(value is None for value in arguments.values()):  # it would filter on "is null" and never match
        why = "leave an argument out rather than sending null"
    if why:
        raise EventError(-32602, f"Invalid params: {why}")
    if not isinstance(delivery, dict) or delivery.get("mode", "webhook") != "webhook":
        raise EventError(-32602, "Invalid params: delivery must be a webhook with a url")
    url = delivery.get("url")
    return kind, arguments, url if isinstance(url, str) else "", delivery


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
        sender.check(url)
    except Refused as exc:
        raise EventError(-32602, f"Invalid params: delivery.url: {exc.reason}") from None
    key = signing_key(delivery.get("secret"))
    cursor = params.get("cursor")
    if cursor is not None and not (isinstance(cursor, str) and cursor.isascii() and cursor.isdigit() and len(cursor) < 19):
        raise EventError(-32602, "Invalid params: cursor must be one this server gave, or null")
    ttl, now = _ttl(params), _now()
    if hit(db, f"events:{user_id}", int(time.time() // 60)) > SUBSCRIBES_A_MINUTE:
        db.commit()
        raise EventError(-32025, "ResourceExhausted: too many subscribe calls, try again in a minute", {"limit": "rate"})
    db.execute(delete(EventSubscription).where(EventSubscription.user_id == user_id, EventSubscription.expires_at <= now))
    db.commit()

    ident = subscription_id(user_id, url, kind.name, arguments)

    def known() -> bool:
        return db.scalar(select(EventSubscription.id).where(EventSubscription.user_id == user_id,
                                                            EventSubscription.url == url).limit(1)) is not None

    def full() -> None:
        count = db.scalar(select(func.count()).select_from(EventSubscription).where(EventSubscription.user_id == user_id))
        if count >= MAX_SUBSCRIPTIONS and db.get(EventSubscription, ident) is None:
            raise EventError(-32025, "ResourceExhausted: too many subscriptions",
                             {"limit": "subscriptions", "max": MAX_SUBSCRIPTIONS})

    full()
    verified = known()
    db.commit()  # no connection held while the endpoint answers
    if not verified:
        _verify(sender, url, ident, key)
    head = kind.head(db, user_id)
    db.commit()
    locks.lock_account(db, user_id)  # one at a time from here to the commit: the count holds, whatever ran meanwhile
    full()
    row = db.get(EventSubscription, ident)
    truncated = False
    if row is None:
        row = EventSubscription(id=ident, user_id=user_id, name=kind.name, arguments=arguments, url=url,
                                cursor=head if cursor is None else min(int(cursor), head), created_at=now)
        db.add(row)
    else:
        truncated = row.skipped
        old = _open(server_secret, row)
        if old != key:  # a new key may be the repair: try again from the start
            row.attempts, row.retry_after = 0, None
            if old is not None:
                row.previous_secret, row.previous_until = row.secret, now + ROTATION_GRACE
    row.secret = _box(server_secret).encrypt(key)
    row.credential_kind, row.credential_id = credential.kind, credential.id
    row.expires_at, row.skipped = now + ttl, False
    refresh_before = row.expires_at
    db.commit()
    dispatch(db, sender, server_secret, user_id)  # what is waiting and due
    position = db.scalar(select(EventSubscription.cursor).where(EventSubscription.id == ident))
    return {"resultType": "complete", "id": ident, "refreshBefore": _iso(refresh_before),
            "cursor": None if position is None else str(position), "truncated": truncated}


def unsubscribe(db: Session, user_id: int, params: dict, valid: Callable) -> dict:
    """Idempotent, and only ever the caller's own: the key includes the person."""
    kind, arguments, url, _ = _request(params, valid)
    db.execute(delete(EventSubscription).where(EventSubscription.user_id == user_id,
                                               EventSubscription.id == subscription_id(user_id, url, kind.name, arguments)))
    db.commit()
    return {"resultType": "complete"}


# -- delivering ------------------------------------------------------------------------------------------------------


def _open(server_secret: str, row: EventSubscription, previous: bool = False) -> bytes | None:
    try:
        return _box(server_secret).decrypt(row.previous_secret if previous else row.secret)
    except (InvalidToken, TypeError):
        return None


def dispatch(db: Session, sender: Sender, server_secret: str, user_id: int) -> int:
    """Send what is pending on this person's live subscriptions. Returns how many were accepted. Delivery is at least once:
    two requests at once may both send an event, with the same ``webhook-id``, which the receiver drops."""
    started, sent, now = time.monotonic(), 0, _now()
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
    now, sent = _now(), 0
    row = db.get(EventSubscription, ident)
    if row is None:
        return 0
    url, position, attempts = row.url, row.cursor, row.attempts
    keys = [_open(server_secret, row)]
    if row.previous_until and _aware(row.previous_until) > now:
        keys.append(_open(server_secret, row, previous=True))
    keys = [k for k in keys if k]
    kind = TYPES.get(row.name)
    # Access is rechecked at delivery: a revoked app or token, or a type that is gone, ends the subscription.
    if not keys or kind is None or not Credential(row.credential_kind, row.credential_id).alive(db, user_id):
        db.execute(delete(EventSubscription).where(EventSubscription.id == ident))
        db.commit()
        return 0
    if row.retry_after and _aware(row.retry_after) > now:
        return 0
    head = kind.head(db, user_id) if kind.passes else None  # read first: what is added meanwhile stays ahead
    pending = kind.after(db, user_id, row.arguments, position)
    db.commit()  # no lock and no connection held while the endpoint answers
    def live() -> bool:
        """Asked before every POST: unsubscribing or disconnecting while a batch goes out stops the rest of it."""
        db.expire_all()
        current = db.get(EventSubscription, ident)
        on = (current is not None and _aware(current.expires_at) > _now()
              and Credential(current.credential_kind, current.credential_id).alive(db, user_id))
        db.commit()
        return on

    for item in pending:
        left = BUDGET_SECONDS - (time.monotonic() - started)
        if left < MIN_SEND_SECONDS:
            break
        event_id = f"evt_{item.position}_{ident[4:]}"
        body = json.dumps({"eventId": event_id, "name": kind.name, "timestamp": item.timestamp, "data": item.data,
                           "cursor": str(item.position)}, separators=(",", ":"), ensure_ascii=False).encode()
        try:
            status = _attempt(sender, url, ident, keys, event_id, body, min(left, TIMEOUT_SECONDS), live)
        except (Busy, Ended):
            break
        accepted = status is not None and 200 <= status < 300
        values = {"cursor": item.position, "attempts": 0, "retry_after": None}
        if not accepted and status not in (410, 413):  # those two are never retried
            attempts += 1
            if attempts < GIVE_UP_AFTER:
                _save(db, ident, attempts=attempts, retry_after=_now() + min(RETRY_AFTER * 2 ** (attempts - 1), RETRY_AT_MOST))
                break
        if not accepted:
            values["skipped"] = True  # dropped for good: the next refresh says so (truncated)
        sent += accepted
        attempts = 0
        _save(db, ident, **values)
    else:
        if head is not None and len(pending) < BATCH and head > (pending[-1].position if pending else position):
            _save(db, ident, cursor=head)
    return sent


class Ended(Exception):
    """The subscription or its connection ended while its events were going out."""


def _attempt(sender, url, ident, keys, event_id, body, timeout, live: Callable[[], bool]) -> int | None:
    """One delivery, with one quick retry for a failure that may pass."""
    status = None
    for again in (False, True):
        if not live():
            raise Ended
        try:
            status, _ = sender.post(url, ident, keys, event_id, body, timeout / 2)
        except Busy:
            raise
        except (httpx.HTTPError, Refused) as exc:
            status = None
            log.info("event delivery failed: %s", type(exc).__name__)  # never the address: it can carry a secret
        if status is not None and (status < 500 and status != 429):
            break
    return status


def _save(db: Session, ident: str, **values) -> None:
    db.execute(update(EventSubscription).where(EventSubscription.id == ident).values(**values))
    db.commit()
