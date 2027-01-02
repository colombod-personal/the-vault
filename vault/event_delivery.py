"""Sending MCP events (vault.events) to their webhooks: what is pending, retries, and the notice that a subscription is over.

There is no background worker: what is pending is sent after a request that changed something (``dispatch``), and on every
subscribe or refresh.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import oauth_server
from .event_types import BATCH, TYPES, EventType, Occurrence
from .file_fetch import Refused
from .models import AccessToken, EventSubscription, OAuthGrant, utcnow
from .webhook_sender import TIMEOUT_SECONDS, NotSent, Sender

log = logging.getLogger("vault.events")

BUDGET_SECONDS = 8.0  # for one person's dispatch: a slow receiver must not hold a write request for long
MIN_SEND_SECONDS = 1.0  # less of the budget than this left: don't start a send that would be counted as the receiver's failure
STOP_AFTER = 3  # failures in a row in one dispatch: the endpoint is down, the rest waits
GIVE_UP_AFTER = 5  # attempts at one event, spaced out by RETRY_AFTER (7.5 minutes in all), before it is abandoned
RETRY_AFTER = timedelta(seconds=30)  # doubled after each failure
NOT_FOUND, FORBIDDEN = -32023, -32024  # the extension's error codes, in the notice that a subscription is over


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


def box(server_secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"vault-event-secrets:" + server_secret.encode()).digest()))


def unseal(server_secret: str, sealed: bytes) -> bytes | None:
    try:
        return box(server_secret).decrypt(sealed)
    except InvalidToken:
        return None


def _keys(server_secret: str, row: EventSubscription) -> list[bytes]:
    """The keys to sign with: the one before too, for a while after a change."""
    old = row.previous_secret if row.previous_until and oauth_server._aware(row.previous_until) > utcnow() else None
    return [key for sealed in (row.secret, old) if sealed and (key := unseal(server_secret, sealed))]


def dispatch(db: Session, sender: Sender, server_secret: str, user_id: int) -> int:
    """Send what is pending on this person's live subscriptions. Returns how many were accepted. Delivery is at least once:
    two requests at once may both send an event, with the same ``webhook-id``, which the receiver drops."""
    started, sent, now = time.monotonic(), 0, utcnow()
    idents = list(db.scalars(select(EventSubscription.id).where(EventSubscription.user_id == user_id,
                                                                EventSubscription.expires_at > now)
                             .order_by(EventSubscription.created_at)))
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
    row = db.get(EventSubscription, ident)
    if row is None:
        return 0
    url, sealed, position, failed = row.url, row.secret, row.cursor, dict(row.failed)
    keys, kind = _keys(server_secret, row), TYPES.get(row.name)
    # Access is rechecked at delivery: a revoked app or token, or a type that is gone, ends the subscription.
    if not keys or kind is None or not Credential(row.credential_kind, row.credential_id).alive(db, user_id):
        db.commit()
        if not keys or _terminate(sender, url, ident, keys, kind is None, user_id):
            # only as it was read: a refresh with a new connection meanwhile seals the secret again, and keeps it
            db.execute(delete(EventSubscription).where(EventSubscription.id == ident, EventSubscription.secret == sealed))
            db.commit()
        return 0
    head = kind.head(db, user_id) if kind.passes else None  # read first: what is added meanwhile stays ahead
    due, lost = _due_again(db, kind, user_id, row.arguments, failed)
    waiting = sum(at > time.time() for _, at, _ in failed.values())
    take = waiting < STOP_AFTER  # as many as that waiting for their next try: the endpoint is down
    fresh = kind.after(db, user_id, row.arguments, position) if take else []
    db.commit()  # no lock and no connection held while the endpoint answers
    for at in lost:
        _settle(db, ident, at, skipped=True)

    sent = in_a_row = 0
    for item in due + fresh:
        left = BUDGET_SECONDS - (time.monotonic() - started)
        if left < MIN_SEND_SECONDS or in_a_row >= STOP_AFTER or not _live(db, user_id, ident):
            break
        tries, _, before = failed.pop(str(item.position), (0, 0, position))
        position = max(position, item.position)
        # one message is one event on one subscription: the same id on every retry, and not made from the eventId
        message_id = "msg_" + hmac.new(server_secret.encode(), f"{ident}:{item.position}".encode(), "sha256").hexdigest()[:32]
        try:
            status, _ = sender.post(url, ident, keys, message_id, _envelope(kind, item, watermark(position, failed)),
                                    min(left, TIMEOUT_SECONDS), owner=user_id)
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
            failed[str(item.position)] = [tries + 1, time.time() + RETRY_AFTER.total_seconds() * 2 ** tries, before]
            _settle(db, ident, item.position, retry=failed[str(item.position)])
        if status is None:
            break  # no answer: the time left is for the other subscriptions
    else:
        if head is not None and take and len(fresh) < BATCH:
            _settle(db, ident, head, only_cursor=True)
    return sent


def _due_again(db: Session, kind: EventType, user_id: int, arguments: dict, failed: dict) -> tuple[list[Occurrence], list[int]]:
    """The failed events whose next try is due, and those whose row is gone (taken out of ``failed``)."""
    due, lost = [], []
    for at in sorted(int(p) for p, (_, when, _) in failed.items() if when <= time.time()):
        again = kind.after(db, user_id, arguments, at - 1)
        if again and again[0].position == at:
            due.append(again[0])
        else:
            lost.append(at)
            del failed[str(at)]
    return due, lost


def _live(db: Session, user_id: int, ident: str) -> bool:
    """Asked before every POST: unsubscribing or disconnecting while a batch goes out stops the rest of it."""
    db.expire_all()
    row = db.get(EventSubscription, ident)
    on = (row is not None and oauth_server._aware(row.expires_at) > utcnow()
          and Credential(row.credential_kind, row.credential_id).alive(db, user_id))
    db.commit()
    return on


def _envelope(kind: EventType, item: Occurrence, cursor: int) -> bytes:
    return json.dumps({"eventId": f"evt_{kind.name}_{item.position}", "name": kind.name, "timestamp": item.timestamp,
                       "data": item.data, "cursor": str(cursor)}, separators=(",", ":"), ensure_ascii=False).encode()


def watermark(position: int, failed: dict) -> int:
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
