"""What can be subscribed to over MCP Events (vault.events), and how each event type's changes are read.

Each type reads a table that already exists and the cursor is its row id, so nothing is queued and a delivery that failed is read
again. Payloads carry ids and facts, never a list, a name the person typed or a file name.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from . import catalog_queries, oauth_server
from . import provenance as prov
from .api.schemas import MAX_ID
from .models import EVENT_WRITES_LOCK, Card, Deck, DeckVersion, Entry, Import, LegalityChange

BATCH = 20  # events read at a time
WRITERS_WAIT = "2s"  # for writers in flight (a long import): past it, what is pending goes out after a later change


def iso(value: datetime) -> str:
    value = oauth_server._aware(value)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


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
    return [Occurrence(i.id, iso(i.created_at), {"change_id": i.id, "kind": i.kind, "copies": i.copies}) for i in rows]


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
    return [Occurrence(v.id, iso(v.created_at), {"deck_id": v.deck_id, "version_id": v.id, "change": v.source}) for v in rows]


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
