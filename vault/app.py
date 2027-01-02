"""FastAPI application."""

from __future__ import annotations

import logging
import os

import hashlib
import hmac
from pathlib import Path

from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from . import auth as auth_module
from . import observability
from . import event_delivery, file_fetch, intake, oauth_clients, oauth_routes, oauth_server, outbound, passkeys, recent_signin, reviewer_routes, rules_live, tokens, uploads, webhook_sender
from .api import buckets_api, buy_api, catalog_api, deck_api, ideas_api, independence_api, mcp, meta, metadata_api, reset_api, tags_api, v1
from .api.hal import problem
from .config import Settings
from .db import Database
from .email import make_sender
from .models import User
from .native import NativeVerifier

PUBLIC_DIR = Path(__file__).resolve().parent.parent / "public"

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ACCOUNT_COOKIE = "vault_account"  # see account_marker
# Called cross-site by design: OAuth providers (Apple POSTs) and Meta's deletion callback.
# The OAuth token, registration and revocation endpoints take no cookies (a code or token is the credential),
# so browser-based MCP clients may call them; the consent form (POST /oauth/authorize) stays same-origin only.
CROSS_SITE_ALLOWED = ("/api/auth/callback/google", "/api/auth/callback/microsoft", "/api/auth/callback/apple",
                      "/api/auth/callback/facebook", "/api/facebook/data-deletion", "/oauth/token", "/oauth/register",
                      "/oauth/revoke")  # exact paths (#348): a prefix would also exempt whatever a proxy might decode into it
# POSTs a read-only token may call: they only compute an answer, revoke the token itself, or (POST /api/v1/uploads) make a link
# for a file that then waits for the person to confirm it. Matched by method and path: only a POST at exactly these paths.
READ_ONLY_POSTS = {"/api/v1/decks/parse", "/api/v1/imports/preview", "/api/v1/decks/simulate", "/api/v1/decks/coverage", "/api/v1/auth/revoke", "/api/v1/cards/lookup",
                   # computations on a decklist the caller sends: nothing is stored
                   "/api/v1/decks/stats", "/api/v1/decks/legality", "/api/v1/decks/upgrades",
                   "/api/v1/decks/validate-changes", "/api/v1/decks/shopping-list", "/api/v1/decks/combos",
                   "/api/v1/decks/roles",
                   # a one-time link for a file that then waits for the person's confirmation: nothing is imported or changed
                   # (vault/uploads.py; the apply, /uploads/{id}/apply, is not here and needs the write scope)
                   "/api/v1/uploads",
                   # a file the chat app hands over by address: fetched and staged for the person, not imported (vault/intake.py)
                   "/api/v1/uploads/from-file",
                   # ends the caller's own app connection (an OAuth grant), whatever its scopes (vault/api/catalog_api.py, sign_out)
                   "/api/v1/agent/sign-out"}


# read-only POSTs that end a connection: its event endpoints are told (vault.events)
REVOCATIONS = ("/api/v1/auth/revoke", "/api/v1/agent/sign-out")


def is_write(method: str, path: str) -> bool:
    """Whether a request needs the write scope: an unsafe method, unless it is a POST at exactly one of READ_ONLY_POSTS (method-aware:
    a PUT, PATCH or DELETE at one of those paths, a trailing slash or any other path is still a write)."""
    return method in UNSAFE_METHODS and not (method == "POST" and path in READ_ONLY_POSTS)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def create_app(settings: Settings | None = None, *, serve_static: bool = True, transport=None, resolver=None) -> FastAPI:
    """``transport`` replaces the network for every outbound call: sign-in providers, Archidekt
    (tests pass the twin universe's). Without one, ``VAULT_TWINS_URL`` routes calls to the twin
    server; otherwise they go to the real services. ``resolver`` replaces DNS for fetching OAuth
    client metadata documents (tests)."""
    settings = settings or Settings()
    settings.check()
    transport = transport or outbound.transport(settings)
    observability.configure()
    db = Database(settings.database_url)
    db.start()  # migrates; a database that is still waking is retried by the first request that needs it
    auth = auth_module.Auth(settings, transport=transport)
    verifier = NativeVerifier(settings, transport=transport)
    fetcher = oauth_clients.ClientFetcher(transport, resolver)
    resource = oauth_server.resource_uri(settings.base_url)
    resource_metadata = f"{settings.base_url}/.well-known/oauth-protected-resource{urlsplit(resource).path}"

    app = FastAPI(
        title="The Vault API", version="1",
        description=(v1.__doc__ or "") + "\n\nCard data and images: Scryfall. Unofficial Fan Content "
                    "permitted under the Fan Content Policy. Not approved/endorsed by Wizards.",
        docs_url="/api/docs", openapi_url="/api/openapi.json",
    )
    app.state.db = db
    app.state.settings = settings
    app.state.client_fetcher = fetcher
    app.state.file_fetcher = file_fetch.FileFetcher(settings.file_intake_hosts, transport, resolver)  # a file a chat app hands over (vault.intake)
    app.state.webhooks = webhook_sender.Sender(transport, resolver)  # MCP events (vault.events)
    app.state.email_sender = make_sender(settings, transport)  # None without RESEND_API_KEY: the e-mailed code is then not offered

    @app.exception_handler(StarletteHTTPException)
    async def http_problem(request: Request, exc: StarletteHTTPException):
        extra = {"code": exc.code, **exc.extra} if isinstance(exc, recent_signin.CodedError) else {}  # a stable code the web app acts on
        res = problem(exc.status_code, str(exc.detail), **extra)
        for k, v in (exc.headers or {}).items():
            res.headers[k] = v
        return res

    def unavailable(request: Request, detail: str, *, status: int = 503, retry: int = 5) -> JSONResponse:
        """A failure that is the Vault's and passes: say so, say when to come back, and carry the request id. On the MCP
        endpoint the body is a JSON-RPC error (an MCP client reads that, not a problem document)."""
        rid = request.scope.get("state", {}).get("request_id", "")
        headers = {"X-Request-Id": rid, **({"Retry-After": str(retry)} if status == 503 else {})}
        if request.url.path == mcp.PATH:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32603, "message": detail, "data": {"retryAfterSeconds": retry, "requestId": rid}}},
                status_code=status, headers=headers)
        res = problem(status, detail, request_id=rid, retry_after_seconds=retry)
        res.headers.update(headers)
        return res

    @app.exception_handler(SATimeoutError)
    async def busy(request: Request, exc: SATimeoutError):
        """Every database connection of this instance was busy for the whole wait: say so (and when to retry)."""
        observability.log_unhandled(request, exc)
        return unavailable(request, "The Vault is busy right now. Try again in a few seconds.")

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def database_unreachable(request: Request, exc: Exception):
        """The database refused or dropped the connection even after the retries (Neon waking from suspend, its connection
        limit, a network blip): a 503 that says to try again, never a 500."""
        observability.log_unhandled(request, exc)
        return unavailable(request, "The Vault could not reach its database just now. Try again in a few seconds.")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        """Anything nobody planned for: logged under the request id (class, route, duration, pool: no message, no data) and
        answered with a document that tells the caller to try again and which request to quote."""
        if isinstance(exc, ClientDisconnect):  # the caller gave up before it was answered: nobody to answer, but worth a line
            observability.log_client_gone(request)
            return Response(status_code=499)
        rid = observability.log_unhandled(request, exc)
        detail = f"Something went wrong on the Vault's side. Try again in a few seconds; if it keeps happening, quote request {rid}."
        if request.url.path == mcp.PATH:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": detail, "data": {
                "retryAfterSeconds": 5, "requestId": rid}}}, status_code=500, headers={"X-Request-Id": rid})
        res = problem(500, detail, title="Internal server error", request_id=rid, retry_after_seconds=5)
        res.headers["X-Request-Id"] = rid
        return res

    @app.exception_handler(RequestValidationError)
    async def validation_problem(request: Request, exc: RequestValidationError):
        return problem(422, "The request is not valid", errors=[
            {"loc": list(e.get("loc", [])), "msg": e.get("msg")} for e in exc.errors()])
    # Vercel caps a function response at 4.5 MB; the collection JSON compresses ~10x.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="vault_session",
        max_age=30 * 24 * 3600,
        # Apple POSTs the OAuth callback cross-site, so production needs SameSite=None (+Secure).
        same_site="none" if settings.secure_cookies else "lax",
        https_only=settings.secure_cookies,
    )

    account_marker_key = hashlib.sha256(b"vault-account-marker:" + settings.session_secret.encode()).digest()

    @app.middleware("http")
    async def account_marker(request: Request, call_next):
        """A readable cookie naming the signed-in account by an opaque keyed hash (not the id).
        The web app keys its offline copy by it, so after the account changes, by any route,
        an offline browser never shows the previous account's collection."""
        response = await call_next(request)
        session = request.scope.get("session") or {}
        uid = session.get("uid")
        # The account's session key is in it too: an account recreated with a reused id (a restored
        # database) gets a new marker, and so does every browser after "sign out everywhere".
        account = f"{uid}:{session.get('sk', '')}".encode()
        marker = hmac.new(account_marker_key, account, hashlib.sha256).hexdigest()[:32] if uid else None
        current = request.cookies.get(ACCOUNT_COOKIE)
        if marker and marker != current:
            response.set_cookie(ACCOUNT_COOKIE, marker, max_age=30 * 24 * 3600, path="/", samesite="lax",
                                secure=settings.secure_cookies, httponly=False)
        elif not marker and current and "session" in request.scope:
            response.delete_cookie(ACCOUNT_COOKIE, path="/", samesite="lax", secure=settings.secure_cookies)
        return response

    allowed_origin = _origin(settings.base_url)
    # Local development with twins: the twin Apple page POSTs the sign-in back from the twin server.
    cross_site_origins = {_origin(settings.twins_url)} if settings.twins_url else set()

    @app.middleware("http")
    async def reject_cross_site_writes(request: Request, call_next):
        """CSRF protection. The session cookie is SameSite=None in production (Apple's
        form_post callback needs it), so browsers would attach it to a form another site
        submits to us. Browsers always send Origin on such requests: refuse foreign ones."""
        origin = request.headers.get("origin")
        if (
            request.method in UNSAFE_METHODS
            and origin
            and _origin(origin) != allowed_origin
            and request.url.path not in CROSS_SITE_ALLOWED
            and _origin(origin) not in cross_site_origins
        ):
            return problem(403, "Cross-site request refused")
        return await call_next(request)

    def get_db():
        db.ensure_migrated()
        yield from db.session()

    def send_events(user_id: int) -> None:
        try:
            with db.sessions() as session:
                event_delivery.dispatch(session, app.state.webhooks, settings.session_secret, user_id)
        except Exception as exc:  # noqa: BLE001  (a delivery problem must never fail the change that was made)
            logging.getLogger("vault.events").warning("event dispatch failed: %s", type(exc).__name__)

    @app.middleware("http")
    async def deliver_events_after_changes(request: Request, call_next):
        """MCP events have no background worker: after a change that succeeded, what it made pending is sent (vault.events).
        An MCP tool's change is its in-process API call, so the MCP endpoint itself is left out."""
        response = await call_next(request)
        user_id = getattr(request.state, "user_id", None)
        if user_id and request.url.path != mcp.PATH and response.status_code < 300 and (
                is_write(request.method, request.url.path) or request.url.path in REVOCATIONS):
            await run_in_threadpool(send_events, user_id)
        return response

    def optional_user(request: Request, session: Session = Depends(get_db)) -> User | None:
        """The caller: a bearer token (native apps, or a personal access token for agents) or
        the web session cookie. ``request.state.scopes`` says what the caller may do."""
        header = request.headers.get("authorization", "")
        request.state.scopes = {"read", "write", "account"}
        if header[:7].lower() == "bearer ":
            bearer = header[7:].strip()
            if oauth_server.is_access_token(bearer):
                # An OAuth access token is for the MCP server only (RFC 8707): /api/mcp and the calls
                # it makes in-process for its tools. Anywhere else it is as good as unknown.
                mcp_request = request.url.path == mcp.PATH or (
                    getattr(request.state, "via_mcp", False) and request.url.path.startswith(mcp.V1 + "/"))
                found = oauth_server.authenticate(session, bearer, resource) if mcp_request else None
                user, request.state.scopes = found if found else (None, set())
            elif tokens.is_pat(bearer):
                found = tokens.authenticate_pat(session, bearer)
                user, request.state.scopes = found if found else (None, set())
            else:
                user = tokens.authenticate(session, bearer)
            if user is not None:
                request.state.bearer = bearer
                request.state.user_id = user.id
            return user
        user = auth_module.session_user(session, request)
        if user is not None and "rv" in request.session:
            request.state.scopes = {"read", "write"}  # a reviewer's demo account has no account-level powers (#345)
        if user is not None:
            request.state.user_id = user.id
        return user

    def mcp_user(request: Request) -> User | None:
        """``optional_user`` for the MCP endpoint, with a session of its own that is closed before the endpoint runs: the
        request then holds no connection while its tool calls make theirs (a call used to hold one and need two or three
        more, which starved the pool under parallel use, #169)."""
        db.ensure_migrated()
        with db.sessions() as session:
            return optional_user(request, session)

    def current_user(request: Request, user: User | None = Depends(optional_user)) -> User:
        if user is None:
            bearer = request.headers.get("authorization", "")[:7].lower() == "bearer "
            raise HTTPException(401, "Invalid or expired access token" if bearer else "Sign in required",
                                headers={"WWW-Authenticate": (
                                    'Bearer error="invalid_token", ' if bearer else "Bearer ") + f'resource_metadata="{resource_metadata}"'})
        scopes = request.state.scopes
        writes = is_write(request.method, request.url.path)
        if writes and "write" not in scopes:
            raise HTTPException(403, "This access token is read-only. Create one with the write scope to make changes.",
                                headers={"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="write", '
                                                         f'resource_metadata="{resource_metadata}"'})
        if not writes and "read" not in scopes:
            raise HTTPException(403, "This access token can't read. Create one with the read scope.",
                                headers={"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="read", '
                                                         f'resource_metadata="{resource_metadata}"'})
        return user

    def account_user(request: Request, user: User = Depends(current_user)) -> User:
        """Account-level actions (creating tokens, deleting the account) need the person, signed in
        on the web or in the app. Personal access tokens can't do them."""
        if "account" not in request.state.scopes:
            raise HTTPException(403, "Access tokens (personal tokens and connected apps) can't manage the account. Use the web or iOS app.")
        return user

    def fresh_user(request: Request, user: User = Depends(account_user), session: Session = Depends(get_db)) -> User:
        """``account_user`` who also signed in recently (#347): the serious account actions. 403 ``recent_sign_in_required`` otherwise."""
        recent_signin.require_recent(session, request, settings)
        return user

    app.include_router(auth_module.build_router(auth, get_db))
    app.include_router(recent_signin.build_router(settings, get_db, account_user))
    app.include_router(independence_api.build_router(get_db, current_user))  # before v1: /decks/overlap is not a /decks/{deck_id}
    app.include_router(ideas_api.build_router(get_db, current_user, transport))  # the deck ideas lab (#163)
    app.include_router(v1.build_router(get_db, current_user, optional_user, settings, verifier,
                                       lambda: auth.offered, transport, account_user, fresh_user))
    app.state.rules_live = rules_live.LiveRules(transport=transport)  # the rules, read live from Wizards: nothing stored
    app.include_router(catalog_api.build_router(get_db, optional_user, current_user, settings, app.state.rules_live))
    app.include_router(deck_api.build_router(get_db, current_user, settings, transport))
    app.include_router(buckets_api.build_router(get_db, current_user))
    app.include_router(reset_api.build_router(get_db, current_user, settings))
    app.include_router(tags_api.build_router(get_db, current_user))
    app.include_router(buy_api.build_router(get_db, current_user, account_user))  # where to buy (#212)
    app.include_router(metadata_api.build_router(get_db, current_user))
    app.include_router(passkeys.build_router(settings, get_db, auth_module.sign_in, account_user, fresh_user))
    app.include_router(reviewer_routes.build_router(settings, get_db, auth_module.sign_in))
    app.include_router(mcp.build_router(mcp_user, resource_metadata))
    app.include_router(oauth_routes.build_router(get_db, settings, fetcher, auth))
    app.include_router(uploads.build_router(get_db, current_user, settings))
    app.include_router(intake.build_router(get_db, current_user, settings))  # a file dropped in the chat (vault-0n9.3)
    app.include_router(meta.build_router(get_db, settings))

    app.add_middleware(observability.Observe)  # added last, so outermost: it sees every answer and gives every request its id

    @app.get("/api/health")
    def health() -> dict:
        # Which deployment answers (its own *.vercel.app host) and the commit it was built from (Vercel
        # sets both; the repository is public), so public-site.yml can tell the new deployment from the
        # old one while the domain moves over, even when both were built from the same commit.
        return {"ok": True, "commit": os.environ.get("VERCEL_GIT_COMMIT_SHA") or None,
                "deployment": os.environ.get("VERCEL_URL") or None}

    # Local development: serve the front end too. On Vercel, public/ is served by the CDN.
    if serve_static and PUBLIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=PUBLIC_DIR, html=True), name="web")
    return app
