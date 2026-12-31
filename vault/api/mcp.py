"""The Vault as an MCP server, so people can point their own AI agents at their collection.

``POST /api/mcp`` speaks the Model Context Protocol over Streamable HTTP. It is stateless:
no server-side sessions and no server-sent events. Each JSON-RPC request gets one JSON answer, which
suits serverless hosting. (The one thing a client says at ``initialize`` that later answers depend on, whether it
supports MCP Apps, comes back in a signed ``Mcp-Session-Id``: see ``mcp_session.py``.) Authenticate with ``Authorization: Bearer <token>``: a personal
access token from Account → Agents & API (or ``POST /api/v1/me/tokens``).

Every tool is a thin wrapper around a ``/api/v1`` endpoint, called in-process with the
caller's credentials. Tenancy, sharing, scopes, paging and validation are therefore
enforced in one place. With a read-only token, write tools aren't listed, and calling one
fails with the API's 403; the exceptions are ``start_collection_upload`` (it only makes a link) and ``sign_out`` (it ends the
caller's own connection), both ``Tool.any_scope``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable
from urllib.parse import parse_qs, parse_qsl, quote, urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .. import analytics, card_roles, config, deck_ideas, events, experts, mcp_skills, observability
from ..deck_tools import FORMATS
from ..models import User
from . import mcp_modern, mcp_profile, mcp_session, mcp_ui
from .mcp_catalog import GROUNDING, PROMPTS, catalog_tools, provenance_blocks, render_prompt
from .schemas import MAX_ID

log = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
V1 = "/api/v1"
PATH = "/api/mcp"
MAX_BATCH = 20  # calls in one JSON-RPC batch

# What a host reads when it connects. Claude Code keeps the first 4,096 characters and OpenAI asks for the first 512 to stand on
# their own, so this is short: the rules that protect the person's data and keep answers grounded come first (and the compact
# client's note below is added to it, so the two together stay under 4,096). The full grounding text, GROUNDING, travels with every
# prompt and is the text the skills and the council brief are checked against; tests/test_instructions_budget.py keeps the budget.
INSTRUCTIONS = """\
The Vault holds one person's Magic: The Gathering collection, decks and what others shared with them. Rules that protect them:
- A tool that changes something first returns a preview: show it, and run the change only once the person has said yes to that
  preview. Never pick a printing for them (choose_printing: ask).
- Never answer a rules or card question from memory: look it up, quote only text a tool returned, and call verify_citation before
  you present a quote as an official rule, ruling or card text.
- Look rules up with get_card_oracle, get_rulings, find_rules_term, search_rules and get_rule; say which rule number and edition you
  used; for a recent rules update call rules_changes and say which two editions you compared. If the sources do not settle a
  question, say you are not sure and point to the official rules or a judge.
- Every result has `provenance`: pass it on. Say the material is Scryfall's or Wizards' (repeat the Fan Content notice when you show
  rules or card text) and that `computed` figures were worked out by the Vault. Never present source material as the Vault's own. The
  Vault is an unofficial fan project, not endorsed by Wizards of the Coast, Scryfall, Archidekt, Commander Spellbook or 17Lands.
- Ask before saving a deck from a link. Tags and notes an assistant writes are recorded as that app's: never present them as the
  person's own.
- reset_collection: call it without a confirmation first, give the person the numbers and the export link, and send the confirmation
  only when they clearly asked for that exact reset. To sign out, call sign_out without confirm, say which account it ends, and send
  confirm true only once the person said yes. A deck deleted with delete_deck is kept 30 days: restore_deleted brings it back.
How to work:
- Call whoami first, then get_collection_summary; search_cards finds printings (it pages with next_cursor). Prices are dated USD
  market prices from Scryfall, not a store's price today.
- Report each number exactly as a tool returned it, with its name. The Vault has no power score: never call a deck weak or strong.
  simulate_draws does not check colours; its numbers are a hint, not a promise.
- Lead every deck answer with the deck: name, format, commander(s), card count, colour identity. Call validate_deck_changes before you
  present changes and present them only if valid is true. For deck reviews, rules disputes and synergy questions call council_brief and
  follow it. Find a named deck with list_decks before asking for a link.
- Shops: you have no shop's price or stock. Never say which shop is cheapest, never call a price "current", never say anything goes
  into a cart; give the dated Scryfall price.
- A collection file the person attached goes to the Vault's file tool at once (it stages; nothing is imported): show what would change,
  ask for one yes, then import with the upload id and content_hash of that preview. Give export links (list_export_formats).
- Show card pictures only through the Vault's views (get_card_oracle, show_owned_printings, update_owned_cards); never write a picture
  link into an answer. Without a view, name the card and link its Scryfall page.
- Limited statistics (get_limited_card_stats) are 17Lands' data from Magic Arena, CC BY 4.0, not paper Magic: say "According to data
  from 17Lands (set, format, date)", repeat the answer's `attribution`, follow each card's `sample`, never turn a rate into a grade.
More rules arrive with the answers (`provenance`, `attribution`, `next`) and in the prompts.
"""


@dataclass
class Tool:
    name: str
    description: str
    properties: dict = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    method: str | Callable[[dict], str] = "GET"  # a function for preview-then-confirm tools
    path: Callable[[dict], str] = lambda a: V1
    query: tuple[str, ...] = ()
    body: Callable[[dict], Any] | None = None
    write: bool = False
    destructive: bool = False  # deletes or revokes something: hosts should ask the person first
    title: str = ""
    # Where third-party data in the answer comes from: "scryfall" / "archidekt" (the server adds a provenance
    # block), "catalog" / "computed" (the API already includes one), or () for the person's own data only.
    provenance: tuple[str, ...] = ()
    ui: str = ""  # the MCP Apps view (vault/api/mcp_ui.py) a host may show next to this tool's result
    # A write tool that a read-only connection still sees and may call, because what it does imports and changes nothing the
    # person has: start_collection_upload makes a link (good for one hour) for a file that then waits for the person's confirmation
    # (its REST route is in vault.app.READ_ONLY_POSTS; confirm_staged_upload stays write-scoped), and sign_out ends only the
    # caller's own OAuth connection, which any connection may do (its REST route is in READ_ONLY_POSTS too). They keep ``write``
    # so the annotations stay honest: neither is read-only.
    any_scope: bool = False
    # Host-specific metadata for tools/list (``_meta``): import_collection_file declares ``openai/fileParams`` here, which is how
    # ChatGPT knows a parameter takes the file the person attached (and passes it as {download_url, file_id, ...}).
    meta: dict = field(default_factory=dict)
    # Arguments the endpoint judges, not the schema check: what a host sends for a file it cannot hand over (a string, a path,
    # nothing) must reach the tool to be answered in one plain sentence instead of "arguments.file must be an object".
    loose: tuple[str, ...] = ()

    def listed_for(self, scopes: set[str]) -> bool:
        """Whether a connection with these scopes sees this tool in tools/list."""
        return not self.write or self.any_scope or "write" in scopes

    def display_title(self) -> str:
        return self.title or self.name.replace("_", " ").capitalize()

    def schema(self, ui: bool = True) -> dict:
        out = {
            "name": self.name, "title": self.display_title(),
            "description": self.description,
            "inputSchema": {"type": "object", "properties": self.properties, "required": self.required,
                            "additionalProperties": False},
            # annotations.title too: the Claude directory portal reads the title there (2026-10-10, #241)
            "annotations": {"title": self.display_title(), "readOnlyHint": not self.write, "destructiveHint": self.destructive,
                            "openWorldHint": False},
        }
        meta = dict(self.meta)
        if self.ui and ui:  # MCP Apps: hosts that support it show the view; others ignore this and show the text answer
            meta["ui"] = {"resourceUri": mcp_ui.uri(self.ui), "visibility": ["model", "app"]}
        if meta:
            out["_meta"] = meta
        return out

    def checked_schema(self) -> dict:
        """The input schema a call is checked against: ``schema()`` with the ``loose`` arguments left to the endpoint (their schema
        is blanked and they are not required here). The host is shown them as required, but a call without one must still reach
        the endpoint and get its one plain sentence, never a schema error."""
        schema = self.schema()["inputSchema"]
        if self.loose:
            schema = {**schema, "properties": {k: ({} if k in self.loose else v) for k, v in schema["properties"].items()},
                      "required": [k for k in schema["required"] if k not in self.loose]}
        return schema


# How a re-import answers its three-way update (vault.merge): shared by import_collection_csv and confirm_staged_upload.
MERGE_ARGS = {
    "conflicts": {"type": "string", "enum": ["vault", "app"], "default": "vault",
                  "description": "For cards changed both in the person's app and in the Vault since the last import: `vault` "
                                 "keeps the Vault's edit (the default), `app` takes the app's value, for all of them"},
    "use_app_value": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 500,
                      "description": "Conflict ids from the preview to take the app's value for, whatever conflicts says"},
    "replace_everything": {"type": "boolean", "default": False,
                           "description": "Replace the whole collection with the file and discard edits made in the Vault "
                                          "(the preview says how many)"},
}
MERGE_QUERY = tuple(MERGE_ARGS)

JSON_TYPES = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
              "array": (list,), "object": (dict,), "null": (type(None),)}


def _invalid(schema: dict, value: Any, where: str) -> str | None:
    """Why ``value`` doesn't match ``schema``, or None. Tool schemas are otherwise only
    descriptive, and paths and API bodies are built from these values. Covers the keywords the
    tools use: type, enum, bounds, lengths, pattern, format (date), items, properties, required,
    additionalProperties, anyOf."""
    kind = schema.get("type")
    if kind in JSON_TYPES:
        if (isinstance(value, bool) and kind != "boolean") or not isinstance(value, JSON_TYPES[kind]):
            return f"{where} must be {'an' if kind[0] in 'aeiou' else 'a'} {kind}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{where} must be one of {schema['enum']}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{where} must be at least {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{where} must be at most {schema['maximum']}"
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            return f"{where} has the wrong length"
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return f"{where} is not in the right form"
        if schema.get("format") == "date" and not _is_date(value):
            return f"{where} must be a date (YYYY-MM-DD)"
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            return f"{where} has the wrong number of items"
        for i, item in enumerate(value):
            if "items" in schema and (why := _invalid(schema["items"], item, f"{where}[{i}]")):
                return why
    if "anyOf" in schema and all(_invalid(option, value, where) for option in schema["anyOf"]):
        return f"{where} doesn't match any allowed form"
    if isinstance(value, dict) and ("properties" in schema or "required" in schema):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if value.get(name) in (None, ""):
                return f"{where}.{name} is required"
        for name, item in value.items():
            if name not in properties:
                if schema.get("additionalProperties", True) is False:
                    return f"{where}.{name} is not allowed"
            elif item is not None and (why := _invalid(properties[name], item, f"{where}.{name}")):
                return why
    return None


def _is_date(value: str) -> bool:
    try:
        return len(value) == 10 and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _base(args: dict) -> str:
    # An explicit share_id always means the shared collection (never "your own" by accident).
    shared = args.get("share_id")
    return f"{V1}/shared/{int(shared)}/collection" if shared is not None else f"{V1}/collection"


ID = {"type": "integer", "minimum": 1, "maximum": MAX_ID}
# Into one bucket (#124): the file is compared with that bucket's copies and replaces only them.
IMPORT_BUCKET = {"bucket_id": {**ID, "description": "Import into this bucket only (from list_buckets): the file is compared with that "
                                                    "bucket's copies and replaces only them; every other bucket, its tags and its notes "
                                                    "stay as they are, and the file's cards land in this bucket whatever folder the "
                                                    "file names. Omit for the whole collection (the default)"}}
# The file object ChatGPT hands a tool whose _meta["openai/fileParams"] names the parameter (developers.openai.com/plugins/reference,
# "Define file inputs"): all four properties declared, download_url and file_id required.
FILE_ARG = {"type": "object", "required": ["download_url", "file_id"],
            "description": "The file the person attached to the chat: the attachment itself.",
            "properties": {"download_url": {"type": "string", "description": "A temporary download address"},
                           "file_id": {"type": "string", "description": "The app's file id"},
                           "mime_type": {"type": "string"}, "file_name": {"type": "string"}}}
# A file sent as text in ordered parts, for a coding app that has the file's path but no file object (vault.file_parts, vault.intake).
PART_ARGS = {"text": {"type": "string", "description": "Part text"},
             "part": {"type": "integer", "description": "Its number, from 1"},
             "parts": {"type": "integer", "description": "Number of parts"},
             "lines": {"type": "integer", "description": "Line feeds in the file"},
             "chars": {"type": "integer", "description": "UTF-16 length of the file"},
             "sum": {"type": "integer", "description": "CRC-32 of the text"}}
SHARE = {"share_id": {**ID, "description": "Read a collection someone shared with you (from list_shared_with_me) instead of your own"}}
DECKLIST = {"type": "string", "maxLength": 50_000}  # as the API's TextIn and DeckIn
CONFIRM = {"type": "boolean", "description": "true only after the person agreed to this exact change"}
TAG_PATTERN = "^[a-z0-9:-]{1,40}$"
TAG = {"type": "string", "pattern": TAG_PATTERN, "description": "A tag: 1 to 40 lower case letters, digits, '-' and ':' "
                                                                "(trade, commander-staple, deck:sliver)"}
# The filters the analytics tools take (#130): the same two search_cards has, on the person's own collection only.
SCOPE = {"bucket": {"type": "integer", "minimum": 1, "maximum": MAX_ID,
                    "description": "Only the copies in this bucket (from list_buckets): 'what is my trade binder worth?'. "
                                   "Copies, value and cost of all buckets add up to the whole collection; distinct counts "
                                   "(cards, printings, sets) are not additive, because a printing in two buckets counts in each. "
                                   "Not on a shared collection"},
         "tag": {"type": "string", "pattern": TAG_PATTERN, "maxLength": 40,
                 "description": "Only cards the person tagged with this (from list_tags): every printing of a tagged card counts, once. "
                                "An unknown tag gives an empty answer. Not on a shared collection"}}
SCOPE_QUERY = ("bucket", "tag")
CARD_IDS = {"type": "array", "minItems": 1, "maxItems": 200, "items": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"},
            "description": "Card ids from search_cards (a tag is on the card, so every printing of it gives the same tag)"}
OWNED_LINES = {"type": "array", "minItems": 1, "maxItems": 50, "items": {
    "type": "object", "required": ["action", "name", "quantity"], "additionalProperties": False, "properties": {
        "action": {"type": "string", "enum": ["add", "remove", "set"], "description": "add, remove or set copies"},
        "name": {"type": "string", "minLength": 1, "maxLength": 300},
        "quantity": {"type": "integer", "minimum": 0, "maximum": 999},
        "set": {"type": "string", "maxLength": 20, "description": "Set code (with number)"},
        "number": {"type": "string", "maxLength": 30, "description": "Collector number (with set)"},
        "finish": {"type": "string", "enum": ["nonfoil", "foil", "etched"]},
        "printing_unknown": {"type": "boolean", "description": "The person does not know the printing (adds only)"},
        "printings_page": {"type": "integer", "minimum": 1, "maximum": 20,
                           "description": "The next page of printings, when the answer says there are more"}}}}
# null clears them on update_deck (as on the API), so it is advertised as allowed.
SOURCE_URL = {"anyOf": [{"type": "string", "maxLength": 500}, {"type": "null"}],
              "description": "Where the deck came from (an http or https link); null clears it"}
SOURCE_AUTHOR = {"anyOf": [{"type": "string", "maxLength": 200}, {"type": "null"}],
                 "description": "Who made the deck at its source (e.g. the Archidekt author), kept for the credit; "
                                "null clears it"}
DECK_FORMAT = {"anyOf": [{"type": "string", "enum": list(FORMATS)}, {"type": "null"}],
               "description": "The deck's format; null clears it (it is then read from the list)"}
SET_SORTS = ["-value", "value", "-quantity", "quantity", "-unique", "unique", "name", "code", "release", "-release"]
PAGING = {
    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25, "description": "Items per page"},
    "cursor": {"type": "string", "description": "next_cursor from the previous page"},
}

TOOLS = [
    Tool("get_collection_summary", "Totals for the collection: copies, printings, sets, market value, amount paid, "
         "prices date, and breakdowns by condition and printing. Takes `bucket` or `tag` for one bucket's or one tag's totals.",
         {**SCOPE, **SHARE}, path=_base, query=SCOPE_QUERY),
    Tool("search_cards", "Finds printings in the collection. Each item has name, set, collector number, finish, "
         "condition, language, quantity, price (market/low/mid), value, paid, acquisition dates and Scryfall card data "
         "(type, colours, mana cost, rarity, text, image with artist credit). Paged.",
         {"query": {"type": "string", "description": "Text in the card or set name"},
          "set": {"type": "string", "description": "Set code, e.g. 'mh3'"},
          "name": {"type": "string", "description": "Exact card name (front face for double-faced cards)"},
          "finish": {"type": "string", "enum": ["nonfoil", "foil", "etched"]},
          "condition": {"type": "string", "enum": ["mint", "near_mint", "excellent", "good", "light_played", "played", "poor"]},
          "printing": {"type": "string", "maxLength": 40, "description": "Printing label, e.g. 'Foil', 'Normal', 'Etched'"},
          "type": {"type": "string", "enum": list(analytics.TYPES),
                   "description": "Main type, the same one list_card_names and the breakdowns use (a card has one: an Artifact Creature is a "
                                  "Creature). Printings whose card data is not stored yet are left out"},
          "mana_value": {"anyOf": [{"type": "integer", "minimum": 0, "maximum": 7},
                                   {"type": "string", "enum": list(analytics.MANA_VALUES)}],
                         "description": "Mana value bucket, the same ones the breakdowns use: 0 to 7, or '8+' (a fraction counts down). "
                                        "Printings whose card data is not stored yet are left out"},
          "sort": {"type": "string", "enum": ["name", "-name", "-value", "value", "-quantity", "set", "-acquired", "acquired",
                                              "mana_value", "-mana_value", "-unit_value", "unit_value"],
                   "default": "name",
                   "description": "'-unit_value' = the price of one copy, highest first ('unit_value' the reverse); "
                                  "'-value' = the printing's total (price times copies owned), highest first, so 2 copies at $10 "
                                  "rank above 1 copy at $15 ('value' the reverse); printings with no price are last in both unit_value orders. "
                                  "'-acquired' = most recently bought first, "
                                  "'acquired' = first bought first, 'mana_value' = cheapest to cast first "
                                  "('-mana_value' the reverse; cards without data last)"},
          "bucket": {"type": "integer", "minimum": 1, "maximum": MAX_ID,
                     "description": "Only the copies in this bucket (a place copies live in, from list_buckets): 'what is in my trade "
                                    "binder?'. Not on a shared collection"},
          "tag": {"type": "string", "pattern": TAG_PATTERN, "maxLength": 40,
                  "description": "Only cards the person tagged with this (from list_tags): 'show my trade cards'. Every item "
                                 "also lists its `tags`. Not on a shared collection"},
          "role": {"type": "array", "minItems": 1, "maxItems": len(card_roles.POINTS), "items": {"type": "string", "enum": list(card_roles.POINTS)},
                   "description": "Only cards that do this (card_roles lists the roles): the Vault's own reading of the Oracle text, not an "
                                  "official classification. Every printing of a card with the role counts; with several, the card needs all of them "
                                  "unless role_match is any"},
          "role_match": {"type": "string", "enum": list(card_roles.MATCH), "default": "all", "description": "With several roles: all or any"},
          **PAGING, **SHARE},
         path=lambda a: _base(a) + "/cards",
         query=("q", "set", "name", "finish", "condition", "printing", "type", "mana_value", "bucket", "tag", "role", "role_match", "sort", "limit", "cursor")),
    Tool("list_tags", "The person's own labels on cards (trade, commander-staple, deck:sliver ...), each with how many cards have it and "
         "how many of those assignments were written by the person, by an assistant or by the system. A tag is on the card "
         "(every printing), survives imports and stays when the last copy leaves. A tag's cards are listed by search_cards with that `tag`.",
         {"query": {"type": "string", "maxLength": 40, "description": "Text in the tag's name"}, **PAGING},
         path=lambda a: f"{V1}/collection/tags", query=("q", "limit", "cursor")),
    Tool("tag_cards", "Puts a tag on cards (the tag exists while a card has it; there is nothing to create first). Takes card ids "
         "(from search_cards). A tag written here is recorded as written by this app, not by the person, and is shown that way. "
         "More than 25 cards comes back as a preview (applied false) and is applied only when sent again with confirm true. "
         "A card can have 50 tags and a person 500 different ones; a copy the Vault could not match to a card can't take a tag.",
         {"tag": TAG, "card_ids": CARD_IDS, "confirm": CONFIRM}, ["tag", "card_ids"],
         method="POST", path=lambda a: f"{V1}/collection/tags/{a['tag']}/cards",
         body=lambda a: {"card_ids": a["card_ids"], **({"confirm": True} if a.get("confirm") is True else {})}, write=True),
    Tool("untag_cards", "Takes a tag off cards; the cards and their other tags stay, and a tag nobody has any more is gone. More "
         "than 25 cards comes back as a preview (applied false) and is applied only when sent again with confirm true.",
         {"tag": TAG, "card_ids": CARD_IDS, "confirm": CONFIRM}, ["tag", "card_ids"],
         method="POST", path=lambda a: f"{V1}/collection/tags/{a['tag']}/cards/remove",
         body=lambda a: {"card_ids": a["card_ids"], **({"confirm": True} if a.get("confirm") is True else {})},
         write=True, destructive=True),
    Tool("rename_tag", "Renames a tag on every card that has it; a card that already has the new name keeps one tag.",
         {"tag": TAG, "name": {"type": "string", "pattern": TAG_PATTERN, "minLength": 1, "maxLength": 40, "description": "The new name"}},
         ["tag", "name"], method="PATCH", path=lambda a: f"{V1}/collection/tags/{a['tag']}",
         body=lambda a: {"name": a["name"]}, write=True),
    Tool("delete_tag", "Removes a tag from every card that has it (the cards stay). With confirm false or absent it returns the "
         "tag (how many cards have it, how many are owned, which apps wrote it) and changes nothing; with confirm true it deletes "
         "it.",
         {"tag": TAG, "confirm": CONFIRM}, ["tag"],
         method=lambda a: "DELETE" if a.get("confirm") is True else "GET",
         path=lambda a: f"{V1}/collection/tags/{a['tag']}", write=True, destructive=True),
    Tool("get_card_metadata", "What the person and their assistants keep on a card (free-form notes, saved searches, scores ...), by "
         "namespace: `user` is the person's own, `ai.<app>` is each assistant's, `system` is the Vault's. `written` says who wrote each "
         "namespace last and when; `you_write` is the one set_card_metadata changes. On the card, so every printing has the same.",
         {"card_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$", "description": "The id from search_cards"}}, ["card_id"],
         path=lambda a: f"{V1}/collection/cards/{a['card_id']}/metadata"),
    Tool("set_card_metadata", "Replaces your own namespace of a card's metadata with `data` (a JSON object; {} removes it). Other writers' "
         "namespaces and the person's are never changed. Your namespace is named after this app and shown as written by it: it is "
         "not the person's own note. At most 8 KB in all for the card (every namespace together) and 6 levels deep; over that is refused.",
         {"card_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$", "description": "The id from search_cards"},
          "data": {"type": "object", "description": "Your namespace, replaced as a whole"}}, ["card_id", "data"],
         method="PUT", path=lambda a: f"{V1}/collection/cards/{a['card_id']}/metadata", body=lambda a: {"data": a["data"]}, write=True),
    Tool("get_bucket_metadata", "What the person and their assistants keep on a bucket, by namespace (`user`, `ai.<app>`, `system`), "
         "with who wrote each and when.", {"bucket_id": ID}, ["bucket_id"],
         path=lambda a: f"{V1}/collection/buckets/{int(a['bucket_id'])}/metadata"),
    Tool("set_bucket_metadata", "Replaces your own namespace of a bucket's metadata with `data` (a JSON object; {} removes it); other "
         "writers' namespaces are never changed. At most 8 KB in all for the bucket and 6 levels deep.",
         {"bucket_id": ID, "data": {"type": "object", "description": "Your namespace, replaced as a whole"}}, ["bucket_id", "data"],
         method="PUT", path=lambda a: f"{V1}/collection/buckets/{int(a['bucket_id'])}/metadata", body=lambda a: {"data": a["data"]},
         write=True),
    Tool("list_buckets", "The places the person's copies live in: one per folder of their files (a binder, a deck box, a trade "
         "box) and 'Unsorted', plus any they made. Each has its name, kind (default, folder or made), copies and rows; the "
         "buckets' copies add up to the whole collection. A bucket's copies are listed by search_cards with its id as `bucket`.",
         dict(PAGING), path=lambda a: f"{V1}/collection/buckets", query=("limit", "cursor")),
    Tool("create_bucket", "Makes an empty bucket (a named place for copies). Names are unique per person, ignoring case; at most "
         "100 can be made by hand. Moving copies into it is a separate step.",
         {"name": {"type": "string", "minLength": 1, "maxLength": 200, "description": "The bucket's name"}}, ["name"],
         method="POST", path=lambda a: f"{V1}/collection/buckets", body=lambda a: {"name": a["name"]}, write=True),
    Tool("rename_bucket", "Renames a bucket or moves it in the list. The name is the Vault's label only: the folder written in "
         "the person's files, and so every export, is not changed.",
         {"bucket_id": ID, "name": {"type": "string", "minLength": 1, "maxLength": 200},
          "position": {"type": "integer", "minimum": 0, "maximum": 100000, "description": "Where it sits in the list"}}, ["bucket_id"],
         method="PATCH", path=lambda a: f"{V1}/collection/buckets/{int(a['bucket_id'])}",
         body=lambda a: {k: a[k] for k in ("name", "position") if a.get(k) is not None}, write=True),
    Tool("move_cards", "Moves copies from one bucket to another: a stack is split when only part of it moves, the moved rows take "
         "the target bucket's name as their folder (so the person's next export shows it) and it is recorded as a change in "
         "the history (there is no undo; moving the copies back reverses it). Takes card ids (from search_cards with `bucket`). "
         "More than 10 copies comes back as a preview (applied false) and is applied only when sent again with confirm true.",
         {"bucket_id": ID, "to_bucket_id": ID,
          "lines": {"type": "array", "minItems": 1, "maxItems": 50,
                    "items": {"type": "object", "additionalProperties": False, "required": ["card_id", "quantity"],
                              "properties": {"card_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$",
                                                         "description": "The id from search_cards"},
                                             "quantity": {"type": "integer", "minimum": 1, "maximum": 100000}}}},
          "confirm": CONFIRM}, ["bucket_id", "to_bucket_id", "lines"],
         method="POST", path=lambda a: f"{V1}/collection/buckets/{int(a['bucket_id'])}/move",
         body=lambda a: {"to": a["to_bucket_id"], "lines": a["lines"], **({"confirm": True} if a.get("confirm") is True else {})},
         write=True),
    Tool("delete_bucket", "Deletes an empty bucket. With confirm false or absent it returns the bucket (how many copies it holds) "
         "and changes nothing; with confirm true it deletes it. A bucket that still holds copies is refused (409) until they are "
         "moved out.",
         {"bucket_id": ID, "confirm": CONFIRM}, ["bucket_id"],
         method=lambda a: "DELETE" if a.get("confirm") is True else "GET",
         path=lambda a: f"{V1}/collection/buckets/{int(a['bucket_id'])}", write=True, destructive=True),
    Tool("reset_collection", "Resets the collection: empties the whole inventory, or one bucket (bucket_id). Buckets, tags, "
         "notes (shown as not owned) and the import history stay. Without a confirmation it returns what would be removed (rows, copies, printings, market "
         "value, how many copies were added in the Vault only, the tags and notes affected), a link to the export of that scope "
         "and a confirmation, and changes nothing. With that confirmation it resets, records it in the import history and keeps a "
         "snapshot for 7 days (undo_collection_reset), which lasts only while nothing else changes the collection. Clearing tags, "
         "notes or the import history, and resetting without an undo, are not offered here: the person does those in the web app.",
         {"bucket_id": {**ID, "description": "Reset this bucket only (from list_buckets); omit for the whole inventory"},
          "confirmation": {"type": "string", "minLength": 8, "maxLength": 600, "description": "From this tool's preview for the same "
                           "arguments"}}, [],
         method="POST", path=lambda a: f"{V1}/collection/reset",
         body=lambda a: {k: a[k] for k in ("bucket_id", "confirmation") if a.get(k) is not None},
         write=True, destructive=True),
    Tool("undo_collection_reset", "Puts back what the latest reset removed (the copies with their buckets, folders and baselines, and "
         "the tags, notes and history the reset cleared), within 7 days of the reset and while nothing else has changed the "
         "collection or the reset scope. Without confirm it returns what it would restore; with confirm true it restores it and "
         "records the undo in the import history. Also tells when there is nothing to undo.",
         {"confirm": CONFIRM}, [], method="POST", path=lambda a: f"{V1}/collection/reset/undo",
         body=lambda a: {"confirm": a.get("confirm") is True}, write=True, destructive=True),
    Tool("get_card", "One printing in detail: every copy (condition, language, folder, price paid, date), "
         "Scryfall card data (type, text, image with artist credit) and 90 days of prices.",
         {"card_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$", "description": "The id from search_cards"},
          **SHARE}, ["card_id"], path=lambda a: _base(a) + f"/cards/{quote(a['card_id'], safe='')}"),
    Tool("list_sets", "Market value, copies, printings and colour mix (copies by colour identity) per set. Paged.",
         {"query": {"type": "string", "maxLength": 200, "description": "Text in the set's code or name"},
          "sort": {"type": "string", "enum": SET_SORTS, "default": "-value",
                   "description": "'-value' = most valuable first; 'unique' = distinct printings; "
                                  "'release' = by release date"},
          **SCOPE, **PAGING, **SHARE},
         path=lambda a: _base(a) + "/sets", query=("q", "sort", "limit", "cursor") + SCOPE_QUERY),
    Tool("get_collection_stats", "Highlights: most valuable printings, biggest price gains and losses, and the "
         "cards owned in the most copies (with how many printings of each).",
         {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8, "description": "Items per list"},
          **SCOPE, **SHARE},
         path=lambda a: _base(a) + "/stats", query=("limit",) + SCOPE_QUERY),
    Tool("get_collection_breakdowns", "Copies, printings and market value by colour identity (W, U, B, R, G, "
         "multicolour, colourless), main card type, mana value (0-7, 8+), rarity, and colour x type. Printings "
         "without card data yet count as 'unknown'. Takes `bucket` or `tag`.", {**SCOPE, **SHARE},
         path=lambda a: _base(a) + "/breakdowns", query=SCOPE_QUERY),
    Tool("get_valuation", "Month by month (by purchase date): copies bought, their market value today, what was "
         "paid, running totals and gain; the month that added the most value; the last 12 months' change. Takes `bucket` or `tag`.",
         {**SCOPE, **SHARE}, path=lambda a: _base(a) + "/valuation", query=SCOPE_QUERY),
    Tool("list_card_names", "The collection rolled up by card name: copies, market value, unit price, printings, "
         "sets, colour, main type, mana value, rarity and an image with its artist credit. Paged; the first page "
         "sorted by -value is the top N.",
         {"sort": {"type": "string", "enum": ["-value", "value", "-quantity", "quantity", "name", "-name"],
                   "default": "-value"},
          "colors": {"type": "string", "pattern": "^[WUBRGMCwubrgmc](,[WUBRGMCwubrgmc])*$",
                     "description": "Comma-separated W,U,B,R,G,M,C; a multicolour card matches any of its colours"},
          "type": {"type": "string", "maxLength": 20, "description": "Main type, e.g. 'Creature'"},
          "min_value": {"type": "number", "minimum": 0, "description": "Only names worth at least this (USD)"},
          **SCOPE, **PAGING, **SHARE},
         path=lambda a: _base(a) + "/names", query=("sort", "colors", "type", "min_value", "limit", "cursor") + SCOPE_QUERY),
    Tool("refresh_prices", "Fetches fresh card data and today's prices from Scryfall for the person's own "
         "printings, up to 300 per call, and recomputes today's collection value. Each call returns a cursor and "
         "how many remain; passing the cursor continues until remaining is 0.",
         {"cursor": {"type": "string", "maxLength": 36, "description": "cursor from the previous call"},
          "force": {"type": "boolean", "default": False,
                    "description": "Also refresh printings that already have today's price"}},
         method="POST", path=lambda a: f"{V1}/collection/refresh",
         body=lambda a: {"cursor": a.get("cursor"), "force": bool(a.get("force", False))}, write=True),
    Tool("get_value_history", "The collection's market value (and cost) day by day. Paged. With `bucket` or `tag` each day prices "
         "the copies held now in that selection at that day's prices (the Vault records only whole-collection totals).",
         {"since": {"type": "string", "format": "date", "description": "YYYY-MM-DD"}, **SCOPE, **PAGING, **SHARE},
         path=lambda a: _base(a) + "/history", query=("since", "limit", "cursor") + SCOPE_QUERY),
    Tool("list_spare_copies", "The cards the person owns more copies of than their saved decks need at the same time (spare "
         "copies), dearest first, each with copies owned, needed, spare, the market value of the spare copies, how many saved decks "
         "contain it and the printings that are spare (a bounded preview, each with its price, condition, how many are marked for "
         "trade and its Scryfall link). `summary` totals every spare card, whatever the page. Spare means beyond the saved decks, "
         "not worthless to the person; with no saved deck nothing is spare (`status` says so). `name` pages one card's spare "
         "printings. Basic lands are left out. Only the person's own collection.",
         {"name": {"type": "string", "minLength": 1, "maxLength": 300,
                   "description": "A card name: list that card's spare printing rows instead of the cards"}, **PAGING},
         path=lambda a: f"{V1}/collection/spare" + ("/printings" if a.get("name") else ""),
         query=("name", "limit", "cursor")),
    Tool("get_collection_pnl", "Profit and loss by holding, over the copies whose price paid and current market price are both "
         "known: the winners (most profitable first) or the losers (biggest loss first), paged. `summary` (the same on every page) "
         "has the biggest gain and loss, the net gain, and how many copies were counted (`covered_copies`) and how many were not "
         "(`unknown_cost_copies`: no price paid recorded; `unpriced_market_copies`: no current price), so the figures cover only "
         "`covered_copies`. Only the person's own collection.",
         {"side": {"type": "string", "enum": ["winners", "losers"], "default": "winners"}, **PAGING},
         path=lambda a: f"{V1}/collection/pnl", query=("side", "limit", "cursor")),
    Tool("get_acquisition_timeline", "How many copies were bought each month. Takes `bucket` or `tag`.", {**SCOPE, **SHARE},
         path=lambda a: _base(a) + "/timeline", query=SCOPE_QUERY),
    Tool("check_decklist", "Which cards of a decklist the person owns, partly owns or is missing. Accepts "
         "Archidekt, Moxfield, Arena and MTGO text formats.",
         {"text": {**DECKLIST, "description": "The decklist, one card per line, e.g. '1 Sol Ring'"}}, ["text"],
         method="POST", path=lambda a: f"{V1}/decks/coverage", body=lambda a: {"text": a["text"]}),
    Tool("parse_decklist", "Parses a decklist into cards with quantity, set, collector number, finish and section.",
         {"text": DECKLIST}, ["text"], method="POST", path=lambda a: f"{V1}/decks/parse",
         body=lambda a: {"text": a["text"]}),
    Tool("lookup_cards", "Card data (type, text, colours, artist, image links) and current prices for up to 75 "
         "printings, by Scryfall id, set + collector number, or name. Works for any card, owned or not.",
         {"identifiers": {"type": "array", "minItems": 1, "maxItems": 75, "items": {"type": "object", "properties": {
             # the API's CardIdentifier limits
             "id": {"type": "string", "maxLength": 36}, "set": {"type": "string", "maxLength": 20},
             "collector_number": {"type": "string", "maxLength": 30}, "name": {"type": "string", "maxLength": 300}},
             "additionalProperties": False,
             # one of: a Scryfall id, a name (optionally with a set), or a set and collector number
             "anyOf": [{"required": ["id"]}, {"required": ["name"]}, {"required": ["set", "collector_number"]}]}}},
         ["identifiers"],
         method="POST", path=lambda a: f"{V1}/cards/lookup", body=lambda a: {"identifiers": a["identifiers"]}),
    Tool("list_decks", "The person's saved decks at a glance: each deck's name, `overview` (format, commander(s), card count, the "
         "commanders' colour identity) and where it came from (archidekt, moxfield, link, pasted); no card lines (get_deck "
         "has them). `format_from` says whether the format was set on the deck or read from the list. `query` (words from the "
         "deck's name, 'sliver swarm') finds a deck by name: best match first, and when nothing matches `closest` lists near "
         "names.",
         {**PAGING, "query": {"type": "string", "maxLength": 200, "description": "Words from the deck's name"}},
         path=lambda a: f"{V1}/decks?brief=true", query=("limit", "cursor", "q")),  # no card text: get_deck has it
    Tool("get_deck_overlap", "Whether the person's saved decks can all be built at the same time from the copies they own, and "
         "what to buy or move if not. Counts copies by card name (any printing owned counts; basic lands are left out). `cards`: cards "
         "in more than one deck with `need_for_all`, `have` and `short`. `decks`: per deck what it `need`s, the contested cards "
         "it `holds` and `lacking` (each missing copy is `not_owned`, to buy, or `held_by_other_deck`, to move), `stands_alone` (complete under the allocation), `independent` (also holds no contested card) and "
         "`cost_to_complete`. A card is contested when two or more decks use it and the person owns some copies, but fewer than the "
         "decks need together; a card owned zero times is not contested (every deck that needs it lacks it). Contested copies go to "
         "the decks in the `allocation` order (the deck closest to complete first, or `priority`, deck ids in order); `allocation` "
         "names the rule used. `summary` has the decks needing a purchase and the cost to finish every deck, each card counted once. "
         "`list` pages the full lists instead of the overview: `decks`, `contested` (each card with its `move` and `buy` options) or "
         "`purchases` (cheapest first; `format` text is the paste-ready list, one page per call, the pages together the whole list). Prices are "
         "Scryfall's cheapest, dated `prices_date`.",
         {"priority": {"type": "array", "maxItems": 200, "items": ID,
                       "description": "Deck ids (from list_decks), in the order they take contested copies; the others follow"},
          "list": {"type": "string", "enum": ["decks", "contested", "purchases"],
                   "description": "Page one full list (paged with next_cursor as cursor) instead of the overview"},
          "format": {"type": "string", "enum": ["json", "text"], "default": "json",
                     "description": "text: the purchases as a paste-ready list ('2 The World Tree' per line), one page per call"},
          **PAGING},
         path=lambda a: f"{V1}/decks/overlap" + (f"/{a['list']}" if a.get("list") else "/purchases" if a.get("format") == "text" else ""),
         query=("priority", "limit", "cursor", "format")),
    Tool("get_deck_ideas", "The deck ideas lab for one saved deck: what the person's collection covers of it, what is missing, what "
         "another deck holds. `deck` names the deck first; `summary` counts every copy (`covered` of `copies`; `missing` cards need "
         "`not_owned` copies bought, `borrowed` cards have `held_by_other_deck` copies another deck holds). `lanes` group the "
         "deck's cards by role (ramp, draw, removal, sweeper, counterspell, tutor, recursion, sacrifice_outlet, then other and "
         "lands): every copy is in exactly one lane, a card's other roles are its `tags`, and the lanes add up to the deck's "
         "card count. Each card has `have`, `need`, `gets`, `not_owned`, `held_by_other_deck`, a `status` (owned, partial, missing) "
         "and `borrowed` with `borrowed_from` (the deck holding the copy it lacks); `move` appears only when a donor copy exists "
         "and `buy` (Scryfall's cheapest price, dated) only for copies to buy. Counts follow the allocation of get_deck_overlap. "
         "Roles are the eight coarse roles, a community's opinion. Each lane pages on its own (`lane`, `cursor`); "
         "`include_combos` adds the deck's combos from Commander Spellbook (the deck's card names are sent to them). Read-only; "
         "only the person's own decks.",
         {"deck_id": ID, "lane": {"type": "string", "enum": list(deck_ideas.LANES),
                                  "description": "Only this lane, paged with next_cursor as cursor"},
          "include_combos": {"type": "boolean", "default": False,
                             "description": "Also ask Commander Spellbook for the deck's combos (sends the deck's card names to them)"},
          **PAGING}, ["deck_id"],
         path=lambda a: f"{V1}/decks/{int(a['deck_id'])}/ideas", query=("lane", "include_combos", "limit", "cursor")),
    Tool("get_card_alternatives", "Cards the person owns that do the same job as a card in one of their saved decks, best first. The jobs "
         "are the Vault's own 22 roles (a mana rock, a token doubler, a free counterspell, bounce, card draw once or every turn ...), found by "
         "written rules over the Oracle text: the Vault's own, not Scryfall's community tags, and every role names the rule that found it "
         "(`roles`, `rule`). Two tiers, never merged: `same_job` (the candidate has the card's main job and, where it matters, "
         "repeats or is free in the same way) before `similar` (it shares another job or a neighbouring one; `different` says what "
         "differs; `tiers` counts both over the whole list). Each candidate says what it `lacks` (jobs of the asked-for card it does "
         "not do), what it adds (`extra`), why (`why`, built from the roles: it is a suggestion, never 'the same card'), and carries "
         "both Oracle texts (`oracle_text`, Wizards of the Coast's via Scryfall). Candidates are inside the deck's colour "
         "identity, legal in the format, and have copies left under the format's copy limit (an owned Sol Ring is not offered for a "
         "Commander deck that already runs one); `filtered_out` and `filtered_note` count the owned cards that do this job but were not "
         "offered, and why. A free copy comes first in a tier, then a card another deck holds (`borrowed_from`, with a `move` option only "
         "when a donor copy exists, and the `buy` price of a copy, dated), then more shared jobs, then the mana value difference "
         "(ranked and shown, never a filter). `card` names the card the answer is about, with its `status` in the deck, its `roles` and "
         "its own `buy` price. `format` defaults to the format set on the deck, else commander. With nothing to offer, `reason` and "
         "`message` say why: `no_role` means the Vault knows no role for the card, which is not the same as the person owning nothing "
         "like it. Read-only: it changes no deck.",
         {"deck_id": ID, "card": {"type": "string", "minLength": 1, "maxLength": 300, "description": "The card to find a stand-in for"},
          "format": {"type": "string", "enum": list(FORMATS), "description": "The format whose legality and copy limit apply"},
          **PAGING}, ["deck_id", "card"],
         path=lambda a: f"{V1}/decks/{int(a['deck_id'])}/ideas/alternatives", query=("card", "format", "limit", "cursor")),
    Tool("card_roles", "What cards do, as short lists of roles: the Vault's own reading of the Oracle text in 22 roles (a mana rock, a token "
         "doubler, a counterspell, card draw once or every turn, removal, a board wipe, protection ...). Takes one of `card` (that card's roles), "
         "`role` (the person's cards that have the role or roles) or `deck_id` (what a saved deck does: every role with the deck's cards that have "
         "it, and empty roles shown so a gap is visible); with none, every role with how many of the person's cards have it. The roles are "
         "the Vault's reading of the card text, not an official classification and not Scryfall's community tags; every answer's "
         "`label` says so. Each role has a short `point` (\"Doubles tokens\"), is `core` (the card exists to do it) or `incidental` (it does it on the "
         "side), and names the rule that found it (`rule`, `why`: what the rule matches and what it gets wrong); a rule can miss or overreach, so "
         "no role found means no role known, not that the card does nothing. With `card`, Scryfall Tagger tags come apart as `community_tags` "
         "(a community's opinion). `role` with several roles needs all of them unless `match` is any. Reading only.",
         {"card": {"type": "string", "minLength": 1, "maxLength": 300, "description": "A card's name: its roles"},
          "role": {"type": "array", "minItems": 1, "maxItems": len(card_roles.POINTS), "items": {"type": "string", "enum": list(card_roles.POINTS)},
                   "description": "The person's cards that have these roles (one row per card, with the copies owned); paged"},
          "match": {"type": "string", "enum": list(card_roles.MATCH), "default": "all",
                    "description": "With several roles: `all` (the card has every one, the default) or `any`"},
          "deck_id": {**ID, "description": "A saved deck's id (list_decks): what that deck does"},
          **PAGING, **SHARE},
         path=lambda a: (f"{V1}/catalog/cards/roles?name={quote(a['card'])}" if a.get("card") else f"{V1}/decks/roles" if a.get("deck_id") is not None
                         else _base(a) + ("/roles/cards" if a.get("role") else "/roles")),
         method=lambda a: "POST" if not a.get("card") and a.get("deck_id") is not None else "GET",
         body=lambda a: {"deck_id": a["deck_id"]} if not a.get("card") and a.get("deck_id") is not None else None,
         query=("role", "match", "limit", "cursor"), title="What cards do (roles)", provenance=("computed",)),
    Tool("get_deck", "A saved deck: its name, `overview` (format, commander(s), card count, colour identity), a `summary` "
         "of how much of it the person owns (copies needed, owned, missing, cost to finish), the cards not fully owned "
         "(the dearest 40, each with its Scryfall unit price and the `price_date` that price is from: the cheapest priced paper printing of the card, or the printing the list names, "
         "as `shopping_list` gives), and the decklist. For a "
         "deck from Archidekt, `credit` gives its link, author and `fetched_at` (when the list was last taken from the link). "
         "`last_change` says what changed between the deck's previous saved version and its current list (cards added, cut or "
         "changed in count, when, and from what); it is absent while the deck has one version. "
         "all_cards adds every card's ownership with the printings owned (about 80 KB for 100 cards).",
         {"deck_id": ID, "all_cards": {"type": "boolean", "default": False,
                                       "description": "Every card's ownership and owned printings (large)"}}, ["deck_id"],
         path=lambda a: f"{V1}/decks/{int(a['deck_id'])}?detail={'cards' if a.get('all_cards') else 'summary'}"),
    Tool("save_deck", "Saves a decklist to the person's decks.",
         {"name": {"type": "string"}, "text": DECKLIST, "source_url": SOURCE_URL, "source_author": SOURCE_AUTHOR,
          "format": DECK_FORMAT},
         ["name", "text"], method="POST", path=lambda a: f"{V1}/decks",
         body=lambda a: {"name": a["name"], "text": a["text"], "source_url": a.get("source_url"),
                         "source_author": a.get("source_author"), "format": a.get("format")}, write=True),
    Tool("update_deck", "Replaces a saved deck's name and text (and its source link, author and format, if given). Name and text "
         "are required, so a change of format alone takes the deck's current name and text (as get_deck returns them) with the "
         "new format.",
         {"deck_id": ID, "name": {"type": "string"}, "text": DECKLIST, "source_url": SOURCE_URL,
          "source_author": SOURCE_AUTHOR, "format": DECK_FORMAT},
         ["deck_id", "name", "text"], method="PUT", path=lambda a: f"{V1}/decks/{int(a['deck_id'])}",
         body=lambda a: {"name": a["name"], "text": a["text"],
                         **{k: a[k] for k in ("source_url", "source_author", "format") if k in a}}, write=True),
    Tool("import_deck_from_link", "Saves a public Archidekt deck to the person's decks from its link. The server reads the deck, "
         "keeps its sections (commander, main, sideboard, maybeboard), its format and its author's credit. A link already saved "
         "is left unchanged unless update is true. Archidekt links only; the deck remains Archidekt's, with its credit and link.",
         {"url": {"type": "string", "minLength": 8, "maxLength": 500, "description": "An Archidekt deck link"},
          "name": {"type": "string", "maxLength": 200, "description": "Name to save it under (default: its name on Archidekt)"},
          "update": {"type": "boolean", "default": False, "description": "For a deck already saved: a preview of how it differs from Archidekt's current list"},
          "confirm": {"type": "boolean", "description": "With update: replace the saved list with the previewed one"},
          "fingerprint": {"type": "string", "maxLength": 64, "description": "From the update preview"}},
         ["url"], method="POST", path=lambda a: f"{V1}/decks/import-link",
         body=lambda a: {k: a[k] for k in ("url", "name", "update", "confirm", "fingerprint") if a.get(k) is not None},
         write=True, provenance=("archidekt",)),
    Tool("refresh_deck", "Compares a saved deck with its stored Archidekt link. With confirm false or absent it returns the "
         "changes per section and card (added, removed, counts), the source's name and author, and a fingerprint, and "
         "changes nothing. With confirm true and that fingerprint it replaces the saved list with the source's; a "
         "different list on Archidekt returns an error. Decks from Moxfield or other sites, or with no link, return an "
         "error that says to paste a fresh export instead.",
         {"deck_id": ID, "confirm": CONFIRM, "fingerprint": {"type": "string", "maxLength": 64, "description": "From the preview"}},
         ["deck_id"], method="POST", path=lambda a: f"{V1}/decks/{int(a['deck_id'])}/refresh",
         body=lambda a: {k: a[k] for k in ("confirm", "fingerprint") if a.get(k) is not None},
         write=True, destructive=True, provenance=("archidekt",)),
    Tool("get_archidekt_deck", "A public deck from Archidekt by its id (the number in archidekt.com/decks/<id>). "
         "One deck per request; the deck is not saved in the Vault (saved decks are in list_decks). "
         "Returns the deck's name, author, format and commander(s) (`overview`), card counts, the list with its "
         "sections and Archidekt's own bracket tag; not Archidekt's per-card shop prices. "
         "The deck is Archidekt's, with its author and link for the credit. Read-only: nothing here can "
         "change Archidekt, so any change to the deck is made by the person on Archidekt.",
         {"deck_id": ID}, ["deck_id"], path=lambda a: f"{V1}/archidekt/decks/{int(a['deck_id'])}"),
    Tool("list_imports", "Past collection imports, newest first, with what changed each time.", dict(PAGING),
         path=lambda a: f"{V1}/imports", query=("limit", "cursor")),
    Tool("import_collection_csv", "Imports a collection file and records what changed: it applies what changed in the "
         "person's app since their last import and keeps edits made in the Vault (for example through update_owned_cards). "
         "Dragon Shield, Moxfield and generic CSV exports are detected automatically. With confirm false or absent it "
         "returns what would change, what comes from the app, which Vault edits are kept and the conflicts (cards changed "
         "on both sides; each keeps the Vault's edit unless answered otherwise), and changes nothing; with confirm true it "
         "imports the file. replace_everything makes the file replace the whole collection instead. With bucket_id the file "
         "is compared with that bucket only and replaces only it; the answer names the bucket and totals what is left alone.",
         {"csv": {"type": "string", "description": "The CSV file's content"},
          "filename": {"type": "string", "default": "agent-import.csv"}, "confirm": CONFIRM, **IMPORT_BUCKET, **MERGE_ARGS}, ["csv"],
         method="POST", path=lambda a: f"{V1}/imports" if a.get("confirm") is True else f"{V1}/imports/preview",
         query=MERGE_QUERY + ("bucket_id",), write=True, destructive=True),
    Tool("start_collection_upload", "The fallback for a collection file that import_collection_file cannot take (an app that can neither "
         "hand over the attached file nor read its path to send it in parts, or a file that is not in the chat): a link, good for one hour, for the "
         "person to upload the file in their browser. It is not single-use: "
         "it works until it expires, and a second upload replaces the first file. A file the person attached in the chat goes "
         "to import_collection_file first. Nothing is imported: the file waits until "
         "they confirm. The uploaded file is then read by get_staged_upload. Any connection may make the link, read-only ones "
         "included, because it changes nothing in the person's collection or decks; importing the uploaded file is "
         "confirm_staged_upload, which needs the write permission. A person has at most 5 open links: asking for a sixth makes the "
         "oldest link that holds no file stop working (the answer names its id); a link that holds an uploaded file is never "
         "replaced, and when all five hold one the call is refused and lists them. There is no list or cancel yet, so use the link "
         "already given in this chat when there is one; the server takes a file of "
         f"up to {config.size_text(config.import_max_bytes())}, but on mtgvault.cards the hosting platform caps "
         "a request at about 4 MB, so a bigger file is refused before the Vault sees it. "
         "With bucket_id the upload goes into that bucket only, fixed "
         "when the link is made; without it the upload page lets the person pick one of their buckets, or the whole collection.",
         {"bucket_id": IMPORT_BUCKET["bucket_id"]}, method="POST", path=lambda a: f"{V1}/uploads", query=("bucket_id",), write=True,
         any_scope=True),
    Tool("import_collection_file", "Brings in the collection file the person attached to the chat and returns what importing it would change "
         "(what comes from their app, which Vault edits are kept, the conflicts) with the upload's id and `content_hash`. It changes "
         "nothing in the collection: the import is confirm_staged_upload. Any connection may use it, read-only ones included. "
         "Given `file`, the Vault fetches it from the chat app and stages it. A coding app that gives no file object but the file's "
         "local path sends the file's text in ordered parts instead: `text` (a part), `part` (its number from 1), `parts` (how many), "
         "`lines` (the file's line feeds), `chars` (its length in UTF-16 code units) and `sum` (CRC-32 of the whole text's UTF-16 code units); a call with neither returns the "
         "exact steps in `next`. The preview comes when every part is here and checked; each answer names the parts still missing. "
         "If the app can hand the file over by neither route the answer says so in a sentence.",
         {"file": FILE_ARG, "bucket_id": IMPORT_BUCKET["bucket_id"], **PART_ARGS}, required=["file"], method="POST",
         path=lambda a: f"{V1}/uploads/from-file",
         body=lambda a: {k: a[k] for k in ("file", "bucket_id", *PART_ARGS) if a.get(k) is not None}, write=True, any_scope=True,
         meta={"openai/fileParams": ["file"]}, loose=("file",)),
    Tool("get_staged_upload", "A file the person uploaded through start_collection_upload: still waiting, or what "
         "importing it would change (what comes from their app, which Vault edits are kept, the conflicts) and how its rows "
         "matched: `matching_line` says it in one line and `matched_by` counts the rows by method. Every row is kept as "
         "written; a row the catalog does not hold is listed in `unmatched` with its `why`, and nothing in it is for the person to do. Names the bucket the upload goes into, if any, and "
         "what it leaves alone. It changes nothing, and any connection may read it (read-only ones too); the person uploads "
         "the file on the link first, so it is `waiting` until they have.",
         {"upload_id": ID, **MERGE_ARGS}, ["upload_id"], path=lambda a: f"{V1}/uploads/{int(a['upload_id'])}",
         query=MERGE_QUERY),
    Tool("confirm_staged_upload", "Imports a file uploaded through start_collection_upload: applies what changed in the "
         "person's app since their last import and keeps edits made in the Vault. With confirm false or absent it returns "
         "the preview (including the conflicts and its `content_hash`) and changes nothing; with confirm true and that preview's "
         "`content_hash` it imports it, and only the file that was previewed. "
         "replace_everything makes the file replace the whole collection instead. An upload bound to a bucket (the bucket_id "
         "of start_collection_upload, or the one the person picked on the upload page) is compared with and replaces that bucket "
         "only: the preview names it; bucket_id here is a check that it is the bucket the upload is bound to.",
         {"upload_id": ID, "confirm": CONFIRM, **MERGE_ARGS,
          "bucket_id": {**ID, "description": "The bucket the upload is bound to (the preview names it); refused if it is another"},
          "content_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "From the preview; needed with confirm true"}},
         ["upload_id"],
         method=lambda a: "POST" if a.get("confirm") is True else "GET",
         path=lambda a: f"{V1}/uploads/{int(a['upload_id'])}" + ("/apply" if a.get("confirm") is True else ""),
         query=MERGE_QUERY + ("bucket_id", "content_hash"), write=True, destructive=True),
    Tool("show_owned_printings", "Pictures of the printings of one card the person owns (set, number, finish, copies, "
         "Scryfall image with artist credit), most copies first: which printings they have, to match a card in their hand. "
         "Hosts with MCP Apps show the pictures; the answer also carries them as a list.",
         {"name": {"type": "string", "minLength": 1, "maxLength": 300, "description": "The card's name"}}, ["name"],
         path=lambda a: f"{V1}/collection/printings", query=("name",), ui="printings"),
    Tool("update_owned_cards", "Previews small edits to the cards the person owns (bought, sold, traded, found): add "
         "or remove copies, or set how many are owned. Changes nothing. Returns each card, its printing, copies before "
         "and after, the value change and, when every line is resolved, a confirmation for confirm_owned_cards_update. "
         "A line whose printing is ambiguous returns status choose_printing with the candidate printings (pictures in "
         "the view; every printing of the card is offered, found live at Scryfall, 20 a page; the line sent again "
         "with printings_page gives the next page); an add may be sent with printing_unknown. Limits: 50 lines, 25 copies removed (or 10% of the "
         "collection) per change; larger changes are imports.",
         {"lines": OWNED_LINES}, ["lines"], method="POST", path=lambda a: f"{V1}/collection/changes/preview",
         body=lambda a: {"lines": a["lines"]}, write=True, ui="printings"),
    Tool("confirm_owned_cards_update", "Applies the change previewed by update_owned_cards, given the same lines and "
         "that preview's confirmation. Returns an error when the lines differ from the preview, the confirmation is "
         "older than 15 minutes, or the collection changed since. The change is recorded in the import history under "
         "this app's name; undo_owned_cards_update reverts it. A confirmation that came from undo_owned_cards_update "
         "is not applied here: only undo_owned_cards_update applies it.",
         {"lines": OWNED_LINES, "confirmation": {"type": "string", "minLength": 8, "maxLength": 400,
                                                 "description": "From the preview the person agreed to"}},
         ["lines", "confirmation"], method="POST", path=lambda a: f"{V1}/collection/changes/apply",
         body=lambda a: {"lines": a["lines"], "confirmation": a["confirmation"]}, write=True, destructive=True),
    Tool("undo_owned_cards_update", "Reverts the most recent change made through an assistant, if nothing else has "
         "changed the collection since. Without a confirmation it returns what the undo would change, and a "
         "confirmation; with that confirmation it applies the undo.",
         {"confirmation": {"type": "string", "minLength": 8, "maxLength": 400,
                           "description": "From this tool's preview, once the person agreed"}},
         method="POST", path=lambda a: f"{V1}/collection/changes/undo",
         body=lambda a: {"confirmation": a.get("confirmation")}, write=True, destructive=True),
    Tool("council_brief", "The expert council for a deck review, a rules dispute or a synergy question: the panel the "
         "council's rules seat for the format and goal (only on-topic format experts; Commander adds the casual table; "
         "every panel has a rules judge and a devil's advocate), each member's full brief, and the chair's procedure. With a "
         "deck_id and no format, the format is read from the saved deck; with a deck_id the brief also carries the deck's "
         "`lookouts` (what in it can turn against its owner, read by the Vault from the card text).",
         {"format": {"type": "string", "maxLength": 40, "description": "commander, limited, pauper, standard, pioneer, two-headed-giant, ..."},
          "goal": {"type": "string", "maxLength": 300, "description": "What the person wants: tune, check, explain, synergies, budget"},
          "deck_id": ID,
          "team_format": {"type": "string", "maxLength": 40, "description": "For Two-Headed Giant: the format the team plays"},
          "budget": {"type": "boolean", "description": "The person has a budget (seats the collection and budget analyst)"}},
         path=lambda a: f"{V1}/council", query=("format", "goal", "deck_id", "team_format", "budget")),
    Tool("expert_brief", "One council expert's brief, to answer a question as that expert (for example the rules judge or "
         "the Commander expert). The ids are listed in council_brief's panel and in the enum here.",
         {"expert": {"type": "string", "enum": sorted(experts.DATA["experts"])}}, ["expert"],
         path=lambda a: f"{V1}/experts/{a['expert']}"),
    Tool("list_export_formats", "Formats the collection can be exported in to move it to another app (Dragon "
         "Shield, Moxfield, Archidekt, generic CSV, text list), each with a download link for the person. The files can be "
         "large.",
         path=lambda a: f"{V1}/collection/exports"),
    Tool("list_shared_with_me", "Collections and decks other people have shared with this person.",
         path=lambda a: f"{V1}/shared"),
    Tool("get_shared_deck", "A deck someone shared, checked against this person's collection.",
         {"share_id": ID}, ["share_id"], path=lambda a: f"{V1}/shared/{int(a['share_id'])}/deck"),
    Tool("get_import", "One collection import: when it ran, the file, and what it added, removed and changed.",
         {"import_id": ID}, ["import_id"], path=lambda a: f"{V1}/imports/{int(a['import_id'])}"),
    Tool("delete_deck", "Deletes one of the person's saved decks. With confirm false or absent it returns the deck "
         "that would be deleted and changes nothing; with confirm true it deletes it. A deleted deck is kept for 30 days: "
         "list_recently_deleted shows it and restore_deleted puts it back, with its saved versions (its shares are not "
         "reopened). When the account's recovery space is full an app's delete is refused and nothing is deleted.",
         {"deck_id": ID, "confirm": CONFIRM}, ["deck_id"],
         method=lambda a: "DELETE" if a.get("confirm") is True else "GET",
         path=lambda a: f"{V1}/decks/{int(a['deck_id'])}", write=True, destructive=True),
    Tool("list_recently_deleted", "What was deleted from the Vault in the last 30 days and can still be put back (decks today): "
         "for each item its id, kind, name, who deleted it (the person, or an app by name), when, until when it can be "
         "restored, and whether it was restored already. The id is what restore_deleted takes. Items past 30 days are gone.",
         dict(PAGING), path=lambda a: f"{V1}/recovery", query=("limit", "cursor"), title="Recently deleted"),
    Tool("restore_deleted", "Puts back an item listed by list_recently_deleted, by its item_id, within 30 days of its deletion. A "
         "deck comes back with its name, list, source link and saved versions; the shares and invites it had are not reopened "
         "(the person shares it again in the Vault). The item stays listed, marked restored, until its 30 days are over, so "
         "the original can be restored again if the restored deck is deleted; while that deck exists a second restore is "
         "refused. Fails when the 30 days are over or the account already has the most decks the Vault keeps. Removing an "
         "item for good is the person's, in the Vault web app.",
         {"item_id": ID}, ["item_id"], method="POST", path=lambda a: f"{V1}/recovery/{int(a['item_id'])}/restore", write=True,
         title="Restore something deleted"),
    Tool("list_my_shares", "What this person has shared (their collection or a deck), with whom, and whether the "
         "invite was accepted. Creating a share is done by the person in the Vault, not by an assistant.",
         dict(PAGING), path=lambda a: f"{V1}/shares", query=("limit", "cursor")),
    Tool("accept_share", "Accepts an invite link someone sent this person (the token after ?invite= in the link), so "
         "their collection or deck appears under list_shared_with_me.",
         {"invite_token": {"type": "string", "minLength": 8, "maxLength": 200, "description": "The invite token"}}, ["invite_token"],
         method="POST", path=lambda a: f"{V1}/shares/accept", body=lambda a: {"token": a["invite_token"]}, write=True),
    Tool("stop_sharing", "Ends a share: the owner revokes it, the recipient leaves it. With confirm false or absent "
         "it returns the person's shares and changes nothing; with confirm true it ends the given share.",
         {"share_id": ID, "confirm": CONFIRM}, ["share_id"],
         method=lambda a: "DELETE" if a.get("confirm") is True else "GET",
         path=lambda a: f"{V1}/shares/{int(a['share_id'])}" if a.get("confirm") is True else f"{V1}/shares",
         write=True, destructive=True),
    Tool("sign_out", "Ends this app's connection to the Vault on this device: its access and refresh tokens are revoked, and the "
         "app's next request asks for a sign-in, where another account can be chosen. With confirm false or absent it returns "
         "the account this connection is signed in to (name and masked email), the app, and what ending it does, and changes "
         "nothing; with confirm true it ends this one connection. The account's other apps and devices, personal access "
         "tokens and web sign-in are not affected. Read-only connections can use it.",
         {"confirm": CONFIRM}, [],
         method=lambda a: "POST" if a.get("confirm") is True else "GET",
         path=lambda a: f"{V1}/agent/sign-out", title="Sign out of the Vault here",
         write=True, destructive=True, any_scope=True),
    Tool("where_to_buy", "Plain links to shops for one card, in the order for the country the person set (shops, then the stores they "
         "typed, the Wizards store locator and Scryfall). Each link opens a shop's own search; the Vault contacts no shop and has "
         "no price, stock or shipping, so none is given and none is the cheapest. Reading only: the person's country and stores are "
         "set by them in the web app.",
         {"card": {"type": "string", "minLength": 1, "maxLength": 300, "description": "The card's name (a double-faced card is searched by its front face)"}},
         ["card"], path=lambda a: f"{V1}/buy/menu", query=("card",), title="Where to buy a card", provenance=("computed",)),
]
TOOLS.extend(catalog_tools(Tool, ID, PAGING))

# Every tool is classified: either its answer carries Scryfall or Archidekt data (so it gets provenance),
# or it holds only the person's own data (tests/test_agents.py fails for a tool that is in neither group).
SCRYFALL_DATA = {"list_decks",  # the commanders' colour identity is Scryfall's Oracle data
                 "get_collection_summary", "search_cards", "get_card", "list_sets", "get_collection_stats",
                 "get_collection_breakdowns", "get_valuation", "get_value_history", "list_card_names", "refresh_prices",
                 "list_spare_copies", "get_collection_pnl",
                 "check_decklist", "lookup_cards", "get_deck", "get_shared_deck",
                 "get_deck_overlap",  # prices (#165): Scryfall's cheapest, dated
                 "get_deck_ideas", "get_card_alternatives",  # roles, colour identity and prices (#163): Scryfall's, dated
                 "update_owned_cards", "show_owned_printings",  # these carry Scryfall's card images
                 "reset_collection"}  # its preview totals the market value (Scryfall's prices) of what a reset removes
OWN_DATA_ONLY = {"list_buckets", "create_bucket", "rename_bucket", "delete_bucket", "move_cards",
                 "undo_collection_reset",
                 "list_tags", "tag_cards", "untag_cards", "rename_tag", "delete_tag",
                 "get_card_metadata", "set_card_metadata", "get_bucket_metadata", "set_bucket_metadata",
                 "get_acquisition_timeline", "parse_decklist", "save_deck", "update_deck", "list_imports",
                 "import_collection_csv", "list_export_formats", "list_shared_with_me", "get_import", "delete_deck",
                 "list_my_shares", "accept_share", "stop_sharing", "sign_out", "start_collection_upload",
                 "import_collection_file", "get_staged_upload", "confirm_staged_upload", "council_brief", "expert_brief",
                 "confirm_owned_cards_update", "undo_owned_cards_update", "list_recently_deleted", "restore_deleted"}
DECK_ANALYSIS = {"deck_stats", "simulate_draws", "deck_legality", "find_upgrades", "validate_deck_changes", "find_combos",
                 "shopping_list"}
for _tool in TOOLS:
    if _tool.name in DECK_ANALYSIS:  # #216: the answer says which deck it is about, before any card
        _tool.description += (" The answer's `deck` block names the deck (its name when saved, format, commander(s), card "
                              "count, colour identity).")
for _tool in TOOLS:
    if not _tool.provenance:
        _tool.provenance = ("scryfall",) if _tool.name in SCRYFALL_DATA else ("archidekt",) if _tool.name == "get_archidekt_deck" else ()
BY_NAME = {t.name: t for t in TOOLS}


# --- file_intake_call: what a chat app really sends for a dropped file (vault-0n9.3) -------------------------------------------
# One log line per import_collection_file call, so any real drop settles from the production log whether an app passes a file
# object, a web address, a path or nothing. It holds shapes only: never a value, an address, a path, a file name, a token, and
# nothing about the person. Every field is cut to a fixed vocabulary or a short bounded form before it is logged: a name a
# caller chose is never logged as it is, whatever it looks like (a name can hold an identifier or a secret).
KEY_VOCABULARY = frozenset({
    "file", "bucket_id", "text", "part", "parts", "lines", "chars", "sum",  # the tool's own (a file sent in parts: vault.file_parts)
    "download_url", "file_id", "mime_type", "file_name",  # ChatGPT's file object
    "url", "uri", "href", "link", "path", "file_path", "name", "filename", "id", "type", "size", "mime", "content_type",
    "content", "data", "text", "base64", "downloadUrl", "fileId", "mimeType", "fileName", "filePath", "contentType"})
MAX_KEYS = 12
PRODUCT_NAMES = frozenset({  # the clients and libraries whose name tells what is calling; any other product is logged as "other"
    "mozilla", "applewebkit", "chrome", "safari", "gecko", "firefox", "edg", "electron", "chatgpt", "openai", "openai-mcp",
    "claude", "claude-user", "anthropic", "codex", "codex-mcp-client", "mcp-remote", "cursor", "vscode", "node", "undici",
    "python-httpx", "httpx", "python-requests", "aiohttp", "curl", "go-http-client", "okhttp", "cfnetwork", "darwin"})
PRODUCT_TOKEN = re.compile(r"([A-Za-z][A-Za-z0-9._-]{0,30})/([0-9]+(?:\.[0-9]+){0,3})", re.ASCII)  # the version: digits and dots only
MAX_PRODUCT_TOKENS = 4
PROTOCOL_VERSION = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)


def _key_names(value: Any) -> list[str]:
    """The sorted key names of an object: a name in the fixed vocabulary as it is, any other as "other"."""
    if not isinstance(value, dict):
        return []
    return sorted({k if isinstance(k, str) and k in KEY_VOCABULARY else "other" for k in value})[:MAX_KEYS]


def _without_comments(text: str) -> str:
    """``text`` without its comments: what is in parentheses, nested ones and backslash-escaped characters inside them
    included, and everything after a comment that is never closed. A stray closing parenthesis is a space."""
    out, depth, escaped = [], 0, False
    for ch in text:
        if escaped:
            escaped = False
        elif depth and ch == "\\":
            escaped = True
        elif ch == "(":
            depth += 1
            out.append(" ")
        elif ch == ")":
            depth = max(depth - 1, 0)
            out.append(" ")
        elif not depth:
            out.append(ch)
    return "".join(out)


def _product_tokens(user_agent: str | None) -> str:
    """The product tokens of a User-Agent (name/version), at most four, and nothing else: no comment in parentheses (that is
    where an operating system, a host name, a user name or a path would be) and no other text. The name of a product that is not
    on the list is logged as "other" (a name can hold a host or a person); a version is digits and dots only. "unknown" when
    no token is left."""
    tokens = []
    for word in _without_comments((user_agent or "")[:500]).split():
        found = PRODUCT_TOKEN.fullmatch(word)
        if found:
            name = found.group(1)
            tokens.append(f"{name if name.lower() in PRODUCT_NAMES else 'other'}/{found.group(2)}")
    return " ".join(tokens[:MAX_PRODUCT_TOKENS]) or "unknown"


def file_intake_call_fields(tool: Tool, args: dict, headers, settings) -> dict:
    """The fields of the ``file_intake_call`` log event for one call of ``import_collection_file``. The hash is of the entry this server
    would serve this client now, by its session id (compact or full, with or without the views): a client that kept an older list across
    a deploy is not seen, so the hash says which definition the server held, and the client's own copy is unknown."""
    sid = headers.get(mcp_session.HEADER)
    compact = mcp_session.compact(settings.session_secret, sid)
    apps_ui = mcp_session.read(settings.session_secret, sid)  # None: this server issued no session id for the request
    views = apps_ui is not False or not settings.mcp_apps_require_capability  # the same rule as tools/list
    served = mcp_profile.compact_schema(tool, views) if compact else tool.schema(ui=views)  # the entry this server serves this client
    digest = hashlib.sha256(json.dumps(served, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()[:12]
    given = args.get("file", ...)
    version = headers.get("mcp-protocol-version")
    return {"tool_definition_sha256": digest, "arg_keys": _key_names(args),
            "file_type": "absent" if given is ... else type(given).__name__, "file_keys": _key_names(given),
            "protocol_version": "absent" if version is None else version if PROTOCOL_VERSION.fullmatch(version) else "other",
            "user_agent": _product_tokens(headers.get("user-agent")), "compact": compact, "apps_ui": apps_ui}


def _rpc_error(id_, code: int, message: str, data: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message, **({"data": data} if data else {})}}


def _result(id_, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _with_cursor(body: Any) -> Any:
    """Pages get a plain next_cursor, easier for an agent than parsing the next link."""
    if isinstance(body, dict) and isinstance(body.get("_links"), dict) and "next" in body["_links"]:
        cursor = parse_qs(urlsplit(body["_links"]["next"]["href"]).query).get("cursor", [None])[0]
        body = {**body, "next_cursor": cursor}
    return body


def _with_retry_hint(status: int, headers, body: Any, request_id: str) -> Any:
    """What an agent needs to carry on after a failed tool call: for a 429 or a 503 when to come back
    (``retry_after_seconds``, from the answer's Retry-After); for any other 5xx that trying again is reasonable, and the
    request id to quote. Other answers are unchanged."""
    if status != 429 and status < 500:
        return body
    if not isinstance(body, dict):
        body = {"detail": str(body)[:300]}
    try:
        after = math.ceil(float(headers.get("retry-after")))
    except (TypeError, ValueError):
        after = body.get("retry_after_seconds") or 5
    out = {**body, "status": status, "retry_after_seconds": max(1, int(after))}
    detail = str(out.get("detail") or out.get("title") or "The Vault could not complete this request.")
    if status >= 500:
        out["request_id"] = request_id
        if "Try again" not in detail:
            detail += f" Try again in {out['retry_after_seconds']} seconds."
        if request_id and request_id not in detail:
            detail += f" (request {request_id})"
    out["detail"] = detail
    return out


def _marked_as_mcp(app):
    """The app, for the in-process calls a tool makes: they are marked, in the request's own scope
    (which no client can write to), as coming from the MCP server. OAuth access tokens are accepted
    only on such calls and on /api/mcp itself."""
    async def marked(scope, receive, send):
        scope.setdefault("state", {})["via_mcp"] = True
        await app(scope, receive, send)

    return marked


def build_router(optional_user, resource_metadata: str = "") -> APIRouter:
    router = APIRouter()

    async def call_api(request: Request, tool: Tool, args: dict, part: int | None) -> tuple[int, Any]:
        forward = ("authorization", "cookie", "idempotency-key")  # a retried tool call must not create twice
        headers = {k.lower(): v for k, v in request.headers.items() if k.lower() in forward}
        if part is not None and "idempotency-key" in headers:  # a batch: one key per call in it
            headers["idempotency-key"] = f"{headers['idempotency-key']}#{part}"
        kwargs: dict[str, Any] = {"headers": headers}
        params = {"q" if k == "query" else k: v for k, v in args.items() if v is not None}
        kwargs["params"] = {k: v for k, v in params.items() if k in tool.query}
        if tool.name in ("search_cards",) or "cursor" in tool.query:  # paged: a small page by default
            kwargs["params"].setdefault("limit", 25)
        if tool.name == "import_collection_csv":
            kwargs["files"] = {"file": (args.get("filename") or "agent-import.csv", args["csv"].encode(), "text/csv")}
        elif tool.body is not None:
            kwargs["json"] = tool.body(args)
        rid = request.scope.get("state", {}).get("request_id", "")
        headers["x-request-id"] = rid  # the in-process call logs under the same id
        # raise_app_exceptions=False: an exception the app turned into an answer (the 500 with a request id, the 503 for a
        # database that cannot be reached) is that answer here too, with its hint, instead of a bare exception.
        transport = httpx.ASGITransport(app=_marked_as_mcp(request.app), raise_app_exceptions=False)
        started = time.perf_counter()
        failure = None
        try:
            async with httpx.AsyncClient(transport=transport, base_url=str(request.base_url).rstrip("/")) as client:
                method = tool.method(args) if callable(tool.method) else tool.method
                path = tool.path(args)
                if "?" in path:  # a fixed query in the path (list_decks' brief=true): kept next to the caller's params
                    path, fixed = path.split("?", 1)
                    kwargs["params"] = {**dict(parse_qsl(fixed)), **kwargs["params"]}
                res = await client.request(method, path, **kwargs)
        except Exception as exc:  # the API failed: this tool call failed, not the whole MCP request (or its batch)
            failure = exc
        took = round((time.perf_counter() - started) * 1000)
        engine = request.app.state.db.engine
        if failure is not None:
            observability.event(logging.ERROR, "mcp_tool_failed", request_id=rid, tool=tool.name, duration_ms=took,
                                pool=observability.pool_state(engine), **observability.describe(failure))
            status, body = 500, {"type": "about:blank", "title": "Internal server error", "status": 500}
            headers_back: Any = {}
        else:
            status, headers_back = res.status_code, res.headers
            try:
                body = res.json()
            except ValueError:
                body = {"text": res.text}
        body = _with_retry_hint(status, headers_back, body, rid)
        observability.event(logging.WARNING if status >= 500 else logging.INFO, "mcp_tool", request_id=rid, tool=tool.name,
                            status=status, duration_ms=took, pool=observability.pool_state(engine))
        return status, body

    @router.post("/api/mcp", tags=["agents"], summary="MCP server (Streamable HTTP, JSON-RPC 2.0) for AI agents")
    async def mcp(request: Request, user: User | None = Depends(optional_user)):
        if user is None:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message":
                 "Authentication required: send Authorization: Bearer <personal access token> "
                 "(create one in the Vault: Account → Agents & API), or connect with OAuth: the server's "
                 "metadata is linked in the WWW-Authenticate header."}},
                status_code=401, headers={"WWW-Authenticate": 'Bearer realm="the-vault"' + (
                    ', error="invalid_token"' if request.headers.get("authorization") else "") + (
                    f', resource_metadata="{resource_metadata}"' if resource_metadata else "")})
        try:
            message = await request.json()
        except ValueError:
            return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)
        if isinstance(message, list):  # JSON-RPC batch (older protocol versions)
            if not message or len(message) > MAX_BATCH:
                why = "an empty batch" if not message else f"a batch holds at most {MAX_BATCH} calls"
                return JSONResponse(_rpc_error(None, -32600, f"Invalid request: {why}"), status_code=400)
            answers = [a for a in [await guarded(request, m, i) for i, m in enumerate(message)] if a is not None]
            return JSONResponse(answers, headers=session_headers(request)) if answers else Response(status_code=202)
        if mcp_modern.is_modern(message, request.headers):  # the 2026-07-28 revision: no handshake, no session id (mcp_modern.py)
            return await modern_answer(request, message)
        answer = await guarded(request, message)
        return JSONResponse(answer, headers=session_headers(request)) if answer is not None else Response(status_code=202)

    def server_identity(request: Request) -> dict:
        return {"name": "the-vault", "title": "The Vault", "version": "1", "websiteUrl": request.app.state.settings.base_url}

    async def modern_answer(request: Request, message: dict) -> Response:
        try:
            request.state.modern = mcp_modern.validate(message, request.headers)
        except mcp_modern.Refusal as no:
            error = {"code": no.code, "message": no.message, **({"data": no.data} if no.data else {})}
            return JSONResponse({"jsonrpc": "2.0", "id": message.get("id"), "error": error}, status_code=no.status)
        answer = await guarded(request, message)
        answer, status = mcp_modern.finish(message["method"], answer, server_identity(request))
        return JSONResponse(answer, status_code=status)

    async def guarded(request: Request, msg: Any, part: int | None = None) -> dict | None:
        """``handle``, with an exception it did not expect turned into a JSON-RPC internal error that says when to retry and
        which request to quote (and is logged under that id), not a bare 500 the client reports as a dead server."""
        try:
            return await handle(request, msg, part)
        except Exception as exc:
            rid = observability.log_unhandled(request, exc)
            return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None, "error": {
                "code": -32603, "message": f"Internal error. Try again in a few seconds; if it keeps happening, quote request {rid}.",
                "data": {"retryAfterSeconds": 5, "requestId": rid}}}

    def change_subscription(request: Request, method: str, params: dict) -> dict:
        state, app_state = request.state, request.app.state
        with app_state.db.sessions() as db:
            user_id = state.user_id
            if method == "events/unsubscribe":
                return events.unsubscribe(db, user_id, params, _invalid)
            if "read" not in state.scopes:
                raise events.EventError(events.FORBIDDEN, "Forbidden: events need the read scope")
            credential = events.credential_of(db, getattr(state, "bearer", ""))
            return events.subscribe(db, app_state.webhooks, app_state.settings.session_secret, user_id, credential,
                                    params, _invalid)

    def session_headers(request: Request) -> dict[str, str]:
        issued = getattr(request.state, "new_session", None)
        return {mcp_session.HEADER: issued} if issued else {}

    @router.get("/api/mcp", include_in_schema=False)
    @router.delete("/api/mcp", include_in_schema=False)
    def mcp_no_stream() -> Response:
        return Response(status_code=405, headers={"Allow": "POST"})

    async def handle(request: Request, msg: Any, part: int | None = None) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
        id_, method, params = msg.get("id"), msg["method"], msg.get("params")
        if "id" not in msg:  # a notification (e.g. notifications/initialized): nothing to answer
            return None
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return _rpc_error(id_, -32602, "Invalid params: params must be an object")
        scopes = request.state.scopes
        if method == "initialize":
            asked = params.get("protocolVersion")
            ui = mcp_session.advertises_ui(params.get("capabilities"))
            info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            # Which hosts say they can show MCP Apps is what the next tools/list depends on; the log shows it per host
            # (name and version only, no person, no token). Control characters are dropped, the length is bounded.
            who = re.sub(r"[^ -~]", "", f"{info.get('name')}/{info.get('version')}")[:60]
            # A host that gives a plugin's tools a size budget (the Codex family) gets the compact list (mcp_profile).
            compact = mcp_profile.is_compact_client(info.get("name"))
            log.info("MCP initialize from %s: MCP Apps extension %s", who, "advertised" if ui else "not advertised")
            log.info("MCP initialize from %s: protocol %s, extensions %s", who, mcp_modern.protocol_of(asked),
                     mcp_modern.extensions_of(params.get("capabilities")))
            if compact:
                log.info("MCP initialize from %s: compact tool list", who)
            request.state.new_session = mcp_session.issue(request.app.state.settings.session_secret, ui, compact)
            return _result(id_, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": mcp_modern.capabilities(modern=False),
                # icons and websiteUrl (MCP 2025-11-25): hosts show the Vault's own gold V instead of a placeholder
                "serverInfo": {"name": "the-vault", "title": "The Vault", "version": "1",
                               "websiteUrl": request.app.state.settings.base_url,
                               "icons": [{"src": f"{request.app.state.settings.base_url}/apple-touch-icon.png",
                                          "mimeType": "image/png", "sizes": ["180x180"]},
                                         {"src": f"{request.app.state.settings.base_url}/favicon.svg",
                                          "mimeType": "image/svg+xml", "sizes": ["any"]}]},
                "instructions": INSTRUCTIONS + (mcp_profile.INSTRUCTIONS_NOTE if compact else ""),
            })
        modern = getattr(request.state, "modern", None)
        if modern is not None and method in ("server/discover", "tools/list"):
            # What the connection is: revision and declared extensions (names only; no person, no token).
            log.info("MCP %s from %s/%s: protocol %s, extensions %s", "discover" if method == "server/discover" else method,
                     mcp_modern.clean(modern.client.get("name")), mcp_modern.clean(modern.client.get("version")),
                     modern.version, mcp_modern.extensions_of(modern.capabilities))
        if method == "server/discover" and modern is not None:
            compact = mcp_profile.is_compact_client(modern.client.get("name"))
            return _result(id_, mcp_modern.discover_result(
                server_identity(request), INSTRUCTIONS + (mcp_profile.INSTRUCTIONS_NOTE if compact else "")))
        if method == "ping":
            return _result(id_, {})
        if method == "tools/list":
            # A client that connected here and said it cannot show MCP Apps gets no view links; one that did, or one we
            # have no session for (an older connection, a client that ignores session ids), gets them, as before.
            settings = request.app.state.settings
            if modern is not None:  # no session id in this era: the request itself says what the client can show and who it is
                views = not settings.mcp_apps_require_capability or mcp_session.advertises_ui(modern.capabilities)
                compact = mcp_profile.is_compact_client(modern.client.get("name"))
            else:
                views = (not settings.mcp_apps_require_capability
                         or mcp_session.read(settings.session_secret, request.headers.get(mcp_session.HEADER)) is not False)
                compact = mcp_session.compact(settings.session_secret, request.headers.get(mcp_session.HEADER))
            if compact:
                return _result(id_, {"tools": mcp_profile.tool_list(BY_NAME, scopes, ui=views)})
            return _result(id_, {"tools": [t.schema(ui=views) for t in TOOLS if t.listed_for(scopes)]})
        if method == "resources/list":  # the MCP Apps views (ui:// pages); there is nothing else to read
            return _result(id_, {"resources": mcp_ui.resources()})
        if method == "resources/templates/list":
            return _result(id_, {"resourceTemplates": []})
        if method == "resources/read":
            found = mcp_ui.read(params.get("uri")) if isinstance(params.get("uri"), str) else None
            found = found or mcp_skills.read(params.get("uri"))
            return _result(id_, found) if found else _rpc_error(id_, -32002, f"Resource not found: {params.get('uri')}")
        if method == "skills/list":
            return _result(id_, {"skills": mcp_skills.listing()})
        if method == "skills/get":
            skill = mcp_skills.entry(params.get("uri"))
            return _result(id_, {"skill": skill}) if skill else _rpc_error(id_, -32602, "Invalid params: unknown skill uri")
        if method == "events/list" and modern is not None:  # the events extension starts at this revision
            return _result(id_, {"events": events.listing()})
        if method in ("events/poll", "events/stream") and modern is not None:
            error = _rpc_error(id_, events.UNSUPPORTED, "Unsupported: only webhook delivery is offered")
            error["error"]["data"] = {"feature": "deliveryMode", "value": method.split("/")[1]}
            return error
        if method in ("events/subscribe", "events/unsubscribe") and modern is not None:
            try:
                return _result(id_, await run_in_threadpool(change_subscription, request, method, params))
            except events.EventError as no:
                error = _rpc_error(id_, no.code, no.message)
                if no.data:
                    error["error"]["data"] = no.data
                return error
        if method == "prompts/list":
            return _result(id_, {"prompts": [{k: p[k] for k in ("name", "title", "description", "arguments")} for p in PROMPTS]})
        if method == "prompts/get":
            prompt = next((p for p in PROMPTS if p["name"] == params.get("name")), None)
            if prompt is None:
                return _rpc_error(id_, -32602, f"Unknown prompt: {params.get('name')}")
            given = params.get("arguments") or {}
            if not isinstance(given, dict):
                return _rpc_error(id_, -32602, "Invalid arguments: must be an object")
            missing = [a["name"] for a in prompt["arguments"] if a["required"] and not given.get(a["name"])]
            if missing:
                return _rpc_error(id_, -32602, f"Missing argument(s): {', '.join(missing)}")
            return _result(id_, {"description": prompt["description"], "messages": [
                {"role": "user", "content": {"type": "text", "text": render_prompt(prompt, given)}}]})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str):
                return _rpc_error(id_, -32602, "Invalid params: name must be the tool's name")
            args = params.get("arguments")
            if args is None:  # omitted: no arguments
                args = {}
            if not isinstance(args, dict):
                return _rpc_error(id_, -32602, "Invalid arguments: must be an object")
            if name in mcp_profile.DISPATCHERS:  # the compact list's tools: look one up, or run another by name
                runner = {t["name"]: t for t in mcp_profile.dispatcher_tools()}[name]
                why = _invalid(runner["inputSchema"], args, "arguments")
                if why:
                    return _rpc_error(id_, -32602, f"Invalid arguments: {why}")
                if name == mcp_profile.LOOKUP:
                    found = mcp_profile.lookup(TOOLS, scopes, args)
                    return _result(id_, {"content": [{"type": "text", "text": json.dumps(found, separators=(",", ":"), default=str)}],
                                         "structuredContent": found, "isError": "error" in found})
                via, name, args = name, args["name"], args.get("arguments") or {}
                # The same path as a direct call from here on: the argument check, the API and the token's scopes decide.
                # What is refused first is presentation policy (mcp_profile.refusal), not the enforcement.
                no = mcp_profile.refusal(BY_NAME.get(name), via, scopes)
                if no:
                    return _rpc_error(id_, -32602, no if BY_NAME.get(name) else f"Unknown tool: {name} ({mcp_profile.LOOKUP} lists them)")
                observability.event(logging.INFO, "mcp_dispatch", tool=name, via=via,
                                    request_id=request.scope.get("state", {}).get("request_id", ""))
            tool = BY_NAME.get(name)
            if tool is None:
                return _rpc_error(id_, -32602, f"Unknown tool: {params.get('name')}")
            if tool.name == "import_collection_file":
                try:  # a log line must never change an answer
                    observability.event(logging.INFO, "file_intake_call",
                                        request_id=request.scope.get("state", {}).get("request_id", ""),
                                        **file_intake_call_fields(tool, args, request.headers, request.app.state.settings))
                except Exception:
                    log.warning("file_intake_call could not be logged")
            why = _invalid(tool.checked_schema(), args, "arguments")
            if why:
                return _rpc_error(id_, -32602, f"Invalid arguments: {why}")
            status, body = await call_api(request, tool, args, part)
            body = _with_cursor(body)
            kinds = tuple(k for k in tool.provenance if k in ("scryfall", "archidekt"))
            if kinds and status < 400 and isinstance(body, dict) and "provenance" not in body:
                body = {**body, "provenance": provenance_blocks(kinds, body)}  # third-party data is always attributed
            text = json.dumps(body, separators=(",", ":"), default=str)
            result = {"content": [{"type": "text", "text": text}], "isError": status >= 400}
            if isinstance(body, dict):
                result["structuredContent"] = body
            return _result(id_, result)
        return _rpc_error(id_, -32601, f"Method not found: {method}")

    return router
