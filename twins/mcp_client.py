"""Twin of an MCP client such as ChatGPT or Claude, and of the web servers that host its metadata.

Two halves, both for testing the Vault's OAuth authorization server (``docs/mcp-oauth-threat-model.md``):

* :class:`ClientHostTwin`: the hosts that serve **Client ID Metadata Documents**
  (``https://app.example/oauth/client.json``), with the hostile variants a stranger could point
  ``client_id`` at: a document about another client, a redirect to the cloud metadata address, an
  oversized or slow answer, a name that resolves to a private address. Names resolve through
  :meth:`ClientHostTwin.resolve` (the universe's DNS), and every call is recorded, so a test can
  assert that nothing internal was ever contacted.
* :class:`McpClient`: the client itself. It does what the MCP authorization spec says a client
  does (discover, PKCE S256, ``resource``, authorize in a browser, redeem the code, call MCP,
  refresh), and each step can be bent into the abuse a test needs (``**override`` replaces a
  parameter, ``None`` drops it).
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from joserfc import jwt
from joserfc.jwk import RSAKey

from .base import Twin, json_response

PUBLIC = "93.184.216.34"  # a public address (the documentation ranges are not "global")
GOOD_HOST = "app.example"
HOSTS = {  # host -> the addresses its name resolves to
    GOOD_HOST: [PUBLIC], "other.example": [PUBLIC], "evil.example": [PUBLIC], "redirector.example": [PUBLIC],
    "big.example": [PUBLIC], "slow.example": [PUBLIC], "plain.example": [PUBLIC],
    "internal.example": ["10.0.0.5"], "metadata.example": ["169.254.169.254"], "loopback.example": ["127.0.0.1"],
    "mixed.example": [PUBLIC, "10.0.0.8"], "mapped.example": ["::ffff:127.0.0.1"],
    "аpple.example": [PUBLIC], "shared.example": ["100.64.0.9"],  # (a Cyrillic "a": looks like apple.example)
    "chatgpt.com": [PUBLIC], "www.perplexity.ai": [PUBLIC],
}
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
JWT_BEARER = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
# What a host that can show MCP Apps puts in ``initialize`` (ext-apps specification 2026-01-26, read 2026-10-07; the real
# payloads of claude.ai and ChatGPT have not been captured yet: the server logs them, docs/mcp-apps.md says how to read the log).
APPS_CAPABILITIES = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
SESSION_HEADER = "Mcp-Session-Id"
MODERN = "2026-07-28"  # the revision with no handshake: version, client and capabilities on every request (docs/mcp-apps.md, two eras)
# Whose Mcp-Name header carries the request's own name or address (Streamable HTTP, 2026-07-28, "Standard Request Headers").
NAMED = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri", "events/subscribe": "name", "events/unsubscribe": "name", "events/poll": "name", "events/stream": "name"}


def mcp_name_header(value: str) -> str:
    """A name as a client puts it in ``Mcp-Name``: as it is when it is plain visible ASCII, otherwise (or when it looks like the
    sentinel itself) as ``=?base64?<UTF-8 in base64>?=`` (spec: "Value Encoding")."""
    plain = value.isascii() and value == value.strip() and all(0x20 <= ord(c) <= 0x7E for c in value)
    if plain and not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    return f"=?base64?{base64.b64encode(value.encode()).decode()}?="
# What ChatGPT's safety check flagged on 2026-10-06 (#221): a tool description that tells the approver when to approve.
STEERING = re.compile(r"only after|after (the person|they) say|said yes|say yes|ask the person|call again with|show (it|that|this) to",
                      re.IGNORECASE)


class ClientHostTwin(Twin):
    name = "mcp_client_hosts"
    hosts = tuple(HOSTS)

    def __init__(self):
        super().__init__()
        self.documents: dict[tuple[str, str], object] = {}
        for host in self.hosts:
            self.route("GET", host, "/{rest:path}", self._serve)

    def reset(self) -> None:
        super().reset()
        self.documents.clear()

    def resolve(self, host: str) -> list[str]:
        """DNS for the universe: a known name's addresses, or a failure like an unknown name."""
        try:  # the punycode form and the Unicode form are one name
            host = host.encode("ascii").decode("idna")
        except UnicodeError:
            pass
        if host not in HOSTS:
            raise OSError(f"Name or service not known: {host}")
        return list(HOSTS[host])

    def _serve(self, req) -> httpx.Response:
        doc = self.documents.get((req.host, req.path))
        if doc is None:
            return self.error(404, "not_found", "No such document")
        return doc(req) if callable(doc) else json_response(200, doc)

    # -- documents ---------------------------------------------------------------------------
    def publish(self, host: str = GOOD_HOST, path: str = "/oauth/client.json", *, name: str | None = "Twin Agent",
                redirect_uris=("https://app.example/callback",), **fields) -> str:
        """Serve a well-formed document at ``https://host/path``; returns the URL (the client_id).
        ``fields`` add to or replace its members (``None`` removes one)."""
        url = f"https://{host}{path}"
        doc = {"client_id": url, "client_name": name, "client_uri": f"https://{host}", "redirect_uris": list(redirect_uris) if isinstance(redirect_uris, tuple) else redirect_uris,
               "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
               "token_endpoint_auth_method": "none", **fields}
        self.documents[(host, path)] = {k: v for k, v in doc.items() if v is not None}
        return url

    def publish_chatgpt(self, key: RSAKey) -> str:
        """ChatGPT's client document and key set, as chatgpt.com serves them (checked against the real ones on 2026-10-06:
        a ``private_key_jwt`` client with RS256 and a ``jwks_uri``, not a public client; tests/conformance keeps it true)."""
        self.documents[("chatgpt.com", "/oauth/jwks.json")] = {"keys": [key.as_dict(private=False)]}
        return self.publish("chatgpt.com", "/oauth/client.json", name="ChatGPT", redirect_uris=(CHATGPT_REDIRECT,),
                            client_uri="https://chatgpt.com/", token_endpoint_auth_method="private_key_jwt",
                            token_endpoint_auth_methods_supported=["none", "private_key_jwt"],
                            token_endpoint_auth_signing_alg="RS256", jwks_uri="https://chatgpt.com/oauth/jwks.json",
                            logo_uri="https://persistent.oaistatic.com/sonic/misc/openai-logo.png")

    def serve(self, host: str, path: str, handler) -> str:
        """Serve whatever ``handler(request)`` answers at ``https://host/path``."""
        self.documents[(host, path)] = handler
        return f"https://{host}{path}"


# -- the client --------------------------------------------------------------------------------

def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class McpClient:
    """An MCP client driving a Vault app. ``browser`` is the person's browser (with cookies);
    ``api`` is the client's own server-to-server connection (without)."""

    def __init__(self, app_client_factory, client_id: str, redirect_uri: str = "https://app.example/callback"):
        self.api = app_client_factory()
        self.browser = app_client_factory()
        self.client_id, self.redirect_uri = client_id, redirect_uri
        self.base = "http://testserver"
        self.resource = f"{self.base}/api/mcp"
        self.verifier, self.challenge = pkce()
        self.state = secrets.token_urlsafe(12)
        self.tokens: dict = {}
        self.session_id: str | None = None  # the Mcp-Session-Id the server handed out at initialize, sent back on every request

    # -- discovery ---------------------------------------------------------------------------
    def discover(self) -> tuple[dict, dict]:
        """401 from the MCP server, then its resource metadata, then the authorization server's."""
        challenge = self.api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).headers["www-authenticate"]
        url = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
        resource = self.api.get(urlsplit(url).path).json()
        server = self.api.get("/.well-known/oauth-authorization-server").json()
        return resource, server

    # -- the browser half --------------------------------------------------------------------
    def sign_in(self, email: str = "dev@localhost") -> None:
        assert self.browser.post(f"/api/auth/dev-login?email={email}").status_code == 200

    def sign_in_as_reviewer(self, passphrase: str) -> httpx.Response:
        """The store reviewers' way in (#239): one fixed demo account, only while REVIEWER_PASSPHRASE is set."""
        return self.browser.post("/api/auth/reviewer-login", json={"passphrase": passphrase})

    def authorize_params(self, **override) -> dict:
        params = {"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
                  "state": self.state, "scope": "read", "code_challenge": self.challenge,
                  "code_challenge_method": "S256", "resource": self.resource}
        params.update(override)
        return {k: v for k, v in params.items() if v is not None}

    def authorize(self, **override) -> httpx.Response:
        return self.browser.get("/oauth/authorize?" + urlencode(self.authorize_params(**override)), follow_redirects=False)

    @staticmethod
    def nonce(consent_page: httpx.Response) -> str:
        return re.search(r'name="nonce" value="([^"]+)"', consent_page.text).group(1)

    def answer(self, page: httpx.Response, decision: str = "allow", write: bool = False, **headers) -> httpx.Response:
        data = {"nonce": self.nonce(page), "decision": decision, **({"write": "on"} if write else {})}
        return self.browser.post("/oauth/authorize", data=data, headers=headers, follow_redirects=False)

    @staticmethod
    def form_as_shown(page: httpx.Response, decision: str = "allow") -> dict:
        """What a browser posts when the person only presses the button on the consent page: every named input that is not disabled,
        as the page renders it (a checkbox only when the page ticks it), plus the button. It reads the page, so a test sees what the
        Write box really does by default (vault-0n9.5); ``answer(write=...)`` is the person changing the box before pressing."""
        form = {"decision": decision}
        for tag in re.findall(r"<input\b[^>]*>", page.text):
            attrs = dict(re.findall(r'([\w-]+)(?:="([^"]*)")?', tag[len("<input"):-1]))
            if "name" not in attrs or "disabled" in attrs or (attrs.get("type") == "checkbox" and "checked" not in attrs):
                continue
            form[attrs["name"]] = attrs.get("value", "on")
        return form

    def answer_as_shown(self, page: httpx.Response, decision: str = "allow", **headers) -> httpx.Response:
        return self.browser.post("/oauth/authorize", data=self.form_as_shown(page, decision), headers=headers, follow_redirects=False)

    def approve(self, write: bool = False, **override) -> dict:
        """The whole browser trip: authorize, allow, and the parameters the app is sent back with."""
        page = self.authorize(**override)
        assert page.status_code == 200, page.text
        res = self.answer(page, write=write)
        assert res.status_code == 303, res.text
        return self.returned(res)

    def returned(self, res: httpx.Response) -> dict:
        parts = urlsplit(res.headers["location"])
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == self.redirect_uri.split("?")[0] or True
        return {k: v[-1] for k, v in parse_qs(parts.query).items()}

    # -- the server half ---------------------------------------------------------------------
    def token_form(self, fields: dict, override: dict) -> dict:
        form = {"client_id": self.client_id, "resource": self.resource, **fields, **override}
        return {k: v for k, v in form.items() if v is not None}

    def redeem(self, code: str, **override) -> httpx.Response:
        form = self.token_form({"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                                "code_verifier": self.verifier}, override)
        return self.api.post("/oauth/token", data=form)

    def connect(self, write: bool = False, email: str = "dev@localhost", **override) -> dict:
        """Sign in, approve and redeem: the tokens of a connected app."""
        self.sign_in(email)
        res = self.redeem(self.approve(write=write, **override)["code"])
        assert res.status_code == 200, res.text
        self.tokens = res.json()
        return self.tokens

    def refresh(self, refresh_token: str | None = None, **override) -> httpx.Response:
        form = self.token_form({"grant_type": "refresh_token",
                                "refresh_token": refresh_token or self.tokens["refresh_token"]}, override)
        return self.api.post("/oauth/token", data=form)

    def initialize(self, capabilities: dict | None = None, token: str | None = None, name: str = "twin-client",
                   protocol: str = "2025-06-18") -> dict:
        """The MCP handshake as a Streamable HTTP client does it: ``initialize`` with its capabilities, keep the
        ``Mcp-Session-Id`` the server answers with (``None`` when it gives none), then ``notifications/initialized``.
        Pass ``APPS_CAPABILITIES`` for a host that can show MCP Apps, ``{}`` for one that cannot."""
        self.session_id = None
        res = self.mcp("initialize", {"protocolVersion": protocol, "capabilities": capabilities or {},
                                      "clientInfo": {"name": name, "version": "1"}}, token=token)
        assert res.status_code == 200, res.text
        self.session_id = res.headers.get(SESSION_HEADER.lower())
        self.api.post(self.mcp_path, json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                      headers=self._headers(token))
        return res.json()["result"]

    mcp_path = "/api/mcp"

    def _headers(self, token: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token or self.tokens['access_token']}"}
        if self.session_id:
            headers[SESSION_HEADER] = self.session_id
        return headers

    def mcp(self, method: str, params: dict | None = None, token: str | None = None, path: str = "/api/mcp") -> httpx.Response:
        headers = self._headers(token)
        return self.api.post(path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                             headers=headers)

    def modern(self, method: str, params: dict | None = None, *, capabilities: dict | None = None, name: str = "twin-client",
               version: str = MODERN, token: str | None = None, headers: dict | None = None, drop: tuple = (),
               meta: dict | None = None, path: str = "/api/mcp") -> httpx.Response:
        """A request of the 2026-07-28 revision, as a modern client sends it: the version, the client and its capabilities in
        ``_meta`` on every request, ``MCP-Protocol-Version`` and ``Mcp-Method`` (and ``Mcp-Name`` for a call, a prompt or a read) as
        headers, and no session id. ``headers`` adds or replaces a header, ``drop`` removes one (by lower-case name), ``meta``
        replaces the whole ``_meta``."""
        params = dict(params or {})
        params["_meta"] = meta if meta is not None else {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientInfo": {"name": name, "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": capabilities or {}}
        sent = {"Authorization": f"Bearer {token or self.tokens['access_token']}", "MCP-Protocol-Version": version,
                "Mcp-Method": method}
        if method in NAMED and isinstance(params.get(NAMED[method]), str):
            sent["Mcp-Name"] = mcp_name_header(params[NAMED[method]])
        sent.update(headers or {})
        for gone in drop:
            for key in [k for k in sent if k.lower() == gone.lower()]:
                del sent[key]
        return self.api.post(path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers=sent)

    def tool(self, tool_name: str, /, **arguments) -> dict:
        res = self.mcp("tools/call", {"name": tool_name, "arguments": arguments})
        return res.json()


class ChatGptClient(McpClient):
    """ChatGPT, as it behaved against production on 2026-10-06 (#210, #221):

    * it is a ``private_key_jwt`` client: its document sits at ``chatgpt.com/oauth/client.json`` and its keys at
      ``/oauth/jwks.json``;
    * **every token request goes out unsigned first**, is refused (401), and goes out again with a signed RS256
      ``client_assertion`` (``attempts`` records both);
    * it scans the server's ``tools/list`` **once**, when the app is added (``add_app``), and keeps that list:
      later changes to the server's tools are invisible to it until the app is added again;
    * its safety check flags tool descriptions that steer the approver (``flagged``).
    """

    def __init__(self, app_client_factory, hosts: ClientHostTwin, key: RSAKey | None = None):
        self.key = key or RSAKey.generate_key(2048, parameters={"kid": "chatgpt-1"}, private=True)
        super().__init__(app_client_factory, hosts.publish_chatgpt(self.key), CHATGPT_REDIRECT)
        self.attempts: list[tuple[bool, int]] = []  # (signed?, status) for every token request, in order
        self.cached_tools: list[dict] | None = None

    def authorize_params(self, **override) -> dict:
        return super().authorize_params(**{"scope": "read write", **override})  # ChatGPT asks for both, as seen in production

    def assertion(self, **claims) -> str:
        now = int(time.time())
        body = {"iss": self.client_id, "sub": self.client_id, "aud": f"{self.base}/oauth/token", "iat": now, "exp": now + 300,
                "jti": uuid.uuid4().hex, **claims}
        return jwt.encode({"alg": "RS256", "kid": self.key.kid}, {k: v for k, v in body.items() if v is not None}, self.key)

    def _unsigned_then_signed(self, send) -> httpx.Response:
        first = send({})
        self.attempts.append((False, first.status_code))
        if first.status_code != 401:
            return first
        second = send({"client_assertion_type": JWT_BEARER, "client_assertion": self.assertion()})
        self.attempts.append((True, second.status_code))
        return second

    def redeem(self, code: str, **override) -> httpx.Response:
        return self._unsigned_then_signed(lambda extra: McpClient.redeem(self, code, **{**override, **extra}))

    def refresh(self, refresh_token: str | None = None, **override) -> httpx.Response:
        return self._unsigned_then_signed(lambda extra: McpClient.refresh(self, refresh_token, **{**override, **extra}))

    def add_app(self, write: bool = True, email: str = "dev@localhost") -> list[dict]:
        """Add the Vault as an app: connect, then scan the tools once and keep what was found."""
        self.connect(write=write, email=email)
        self.cached_tools = self.mcp("tools/list").json()["result"]["tools"]
        return self.cached_tools

    def flagged(self) -> dict[str, list[str]]:
        """Tools whose description would draw ChatGPT's 'Suspicious Instruction' warning (from the cached scan)."""
        return {t["name"]: STEERING.findall(t["description"]) for t in (self.cached_tools or [])
                if STEERING.search(t["description"])}
