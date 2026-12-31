"""The 2026-07-28 revision of MCP, next to the older ones (vault-4q3.2): a dual-era server.

A modern request carries the protocol version, the client's identity and its capabilities in ``_meta`` on every request (there is no
``initialize`` and no session id), and on HTTP the headers ``MCP-Protocol-Version``, ``Mcp-Method`` and, for a call, a prompt or a read,
``Mcp-Name``. The server checks the headers against the body, answers ``server/discover``, and adds ``resultType`` (and caching hints on
the lists) to every result. Which era a request belongs to is told by what it carries, never by one header: ``initialize``, a request
without modern ``_meta`` and a batch are the older era's and are served exactly as before (``mcp.py``).

The decision which hosts are offered the MCP Apps views is the same rule in both eras (``mcp_session.advertises_ui`` on what the client
declared); nothing here changes which host gets them (owner's hold, dec-delivery-lead-000003).
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field

VERSION = "2026-07-28"
SUPPORTED = (VERSION,)
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_SERVER = "io.modelcontextprotocol/serverInfo"
# the source of the Mcp-Name header, for the methods that must carry it
NAMED = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri",
         "events/subscribe": "name", "events/unsubscribe": "name", "events/poll": "name", "events/stream": "name"}
# results that carry caching hints (``ttlMs``, ``cacheScope``); everything is behind sign-in and the tool list depends on the token's
# scopes, so the scope is private, and the time short: a deploy can change a list.
CACHEABLE = {"server/discover", "tools/list", "prompts/list", "resources/list", "resources/templates/list", "resources/read",
             "skills/list", "skills/get", "events/list"}
TTL_MS = 60_000
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
SENTINEL = re.compile(r"=\?base64\?(.*)\?=", re.DOTALL)
MAX_EXTENSIONS_LOGGED = 5


@dataclass
class Modern:
    """What a modern request said about its sender."""
    version: str
    client: dict = field(default_factory=dict)
    capabilities: dict = field(default_factory=dict)


class Refusal(Exception):
    def __init__(self, status: int, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.data = status, code, message, data


def _meta(msg: dict) -> object:
    params = msg.get("params")
    return params.get("_meta") if isinstance(params, dict) else None


def is_modern(msg: object, headers) -> bool:
    """Does this request belong to the 2026-07-28 era (or a later one)? A notification, ``initialize`` and anything that carries
    neither modern ``_meta`` nor a modern version header are the older era's."""
    if not isinstance(msg, dict) or "id" not in msg or msg.get("method") == "initialize":
        return False
    if msg.get("method") == "server/discover":
        return True  # a method of this era only
    meta = _meta(msg)
    if isinstance(meta, dict) and META_VERSION in meta:  # only this key makes a body modern: other io.modelcontextprotocol/ keys
        return True  # (such as related-task, 2025-11-25) are older clients' own
    header = headers.get("mcp-protocol-version")
    return bool(header and DATE.fullmatch(header) and header >= VERSION)  # an older client's header is an older date


def _decode(value: str) -> str:
    found = SENTINEL.fullmatch(value)
    if not found:
        return value
    try:
        return base64.b64decode(found.group(1), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise Refusal(400, -32020, "Header mismatch: an Mcp-Name value in the base64 form is not valid base64 of UTF-8 text") from None


def validate(msg: dict, headers) -> Modern:
    """The request's ``_meta`` and headers, or a ``Refusal`` with the status and code the revision names."""
    meta = _meta(msg)
    if not isinstance(meta, dict):
        meta = {}
    if META_VERSION not in meta:
        if msg.get("method") == "server/discover" or META_CAPS in meta or META_CLIENT in meta:
            raise Refusal(400, -32602, f"Invalid params: _meta must carry {META_VERSION} (a string) and {META_CAPS} (an object)")
        raise Refusal(400, -32020, "Header mismatch: the headers name a protocol version of this revision but the request carries no "
                                   f"{META_VERSION} in its _meta")
    version, caps = meta.get(META_VERSION), meta.get(META_CAPS)
    if not isinstance(version, str) or not isinstance(caps, dict):
        raise Refusal(400, -32602, f"Invalid params: _meta must carry {META_VERSION} (a string) and {META_CAPS} (an object)")
    client = meta.get(META_CLIENT) if isinstance(meta.get(META_CLIENT), dict) else {}
    if version not in SUPPORTED:
        raise Refusal(400, -32022, "Unsupported protocol version", {"supported": supported(), "requested": version[:40]})
    method = msg.get("method")
    if headers.get("mcp-protocol-version") != version:
        raise Refusal(400, -32020, f"Header mismatch: MCP-Protocol-Version does not match the {META_VERSION} of the request")
    if headers.get("mcp-method") != method:
        raise Refusal(400, -32020, "Header mismatch: Mcp-Method does not match the method of the request")
    source = NAMED.get(method)
    wanted = msg["params"].get(source) if source else None
    if source and isinstance(wanted, str):
        given = headers.get("mcp-name")
        if given is None or not all(0x20 <= ord(c) <= 0x7E for c in given):
            raise Refusal(400, -32020, "Header mismatch: Mcp-Name is missing or not a plain header value")
        if _decode(given) != wanted:
            raise Refusal(400, -32020, f"Header mismatch: Mcp-Name does not match the {source} of the request")
    return Modern(version, client, caps)


def supported() -> list[str]:
    """Every version this endpoint answers: this revision (per-request metadata) and the older ones (the ``initialize`` handshake)."""
    from .mcp import PROTOCOL_VERSIONS
    return [*SUPPORTED, *PROTOCOL_VERSIONS]


def capabilities(modern: bool = True) -> dict:
    """What the server offers. Skills are SEP-2640's; Events (SEP-3415) is defined for this revision and later only."""
    extensions = {"io.modelcontextprotocol/skills": {}}
    if modern:
        extensions["io.modelcontextprotocol/events"] = {}
    return {"tools": {"listChanged": False}, "prompts": {"listChanged": False},
            "resources": {"listChanged": False, "subscribe": False}, "extensions": extensions}


def discover_result(server_info: dict, instructions: str) -> dict:
    return {"supportedVersions": supported(),
            "capabilities": capabilities(),
            "_meta": {META_SERVER: server_info}, "instructions": instructions}


def finish(method: str, answer: dict | None, server_info: dict) -> tuple[dict | None, int]:
    """A modern answer: the result typed (``resultType``) with caching hints on the lists and the server's identity in ``_meta``;
    the revision's codes for an error (an unknown method is ``404``, a missing resource is invalid params). Returns (answer, status)."""
    if not isinstance(answer, dict):
        return answer, 200
    error = answer.get("error")
    if isinstance(error, dict):
        if error.get("code") == -32601:
            return answer, 404
        if error.get("code") == -32002:  # resource not found: replaced by invalid params in this revision
            answer = {**answer, "error": {**error, "code": -32602}}
        return answer, 200
    result = answer.get("result")
    if not isinstance(result, dict):
        return answer, 200
    result = {"resultType": "complete", **result, "_meta": {**(result.get("_meta") or {}), META_SERVER: server_info}}
    if method in CACHEABLE:
        result.setdefault("ttlMs", TTL_MS)
        result.setdefault("cacheScope", "private")
    return {**answer, "result": result}, 200


def clean(text: object, limit: int = 60) -> str:
    """A client-chosen string for a log line: printable ASCII only, bounded."""
    return re.sub(r"[^ -~]", "", str(text))[:limit]


def extensions_of(capabilities: object) -> str:
    """The extension identifiers a client declared, for the log: a few, cleaned, or ``none``."""
    found = capabilities.get("extensions") if isinstance(capabilities, dict) else None
    names = [clean(k) for k in found if isinstance(k, str)] if isinstance(found, dict) else []
    return ", ".join(n for n in names[:MAX_EXTENSIONS_LOGGED] if n) or "none"


def protocol_of(asked: object) -> str:
    return asked if isinstance(asked, str) and DATE.fullmatch(asked) else "other"
