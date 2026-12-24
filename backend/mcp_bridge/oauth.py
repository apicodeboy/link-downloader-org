"""OAuth 2.1 sign-in for the remote MCP server.

The protocol work (request parsing, PKCE S256, redirect and grant checks, error shapes) is
done by the official MCP Python SDK's authorization handlers. This module supplies what the
SDK leaves to the application: where things are stored, which apps may connect, and the
sign-in page on which the account owner approves a connection.

Two ways for an app to identify itself:
* Client ID Metadata Document (preferred by the MCP spec): the client_id is an https URL that
  this server fetches. Only hosts in CIMD_HOSTS are ever contacted, without redirects, so an
  outsider can't use it to make this server send requests elsewhere.
* Dynamic Client Registration (older, still widely used): open to anyone by design, so only
  known callback addresses are accepted, and registering grants no access by itself.
"""
from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, ValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

from .store import Store, digest

log = logging.getLogger("linkdownloader.mcp.oauth")

SCOPE = "media"
PREFIX = "/mcp/oauth"
CODE_TTL, PENDING_TTL = 120, 600
ACCESS_TTL, REFRESH_TTL, REFRESH_GRACE = 3600, 30 * 86400, 60

# How Claude on the web, desktop and phone identifies itself.
CLAUDE_DOCUMENT = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CIMD_HOSTS = {"claude.ai", "claude.com", "chatgpt.com"}
CIMD_FRESH, CIMD_STALE, CIMD_MAX_BYTES = 6 * 3600, 7 * 86400, 64 * 1024
KNOWN_REDIRECTS = [re.compile(p) for p in (
    r"https://claude\.(ai|com)/api/mcp/auth_callback",
    r"https://chatgpt\.com/connector_platform_oauth_redirect",
    r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,128}",
)]
_LOOPBACK = re.compile(r"http://(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?")
_COOKIE = "ld_mcp_signin"


def _no_port(uri: str) -> str:
    p = urlsplit(uri)
    return f"{p.scheme}://{'[::1]' if ':' in (p.hostname or '') else p.hostname}{p.path}"


class Client(OAuthClientInformationFull):
    def validate_scope(self, requested_scope: str | None) -> list[str]:
        # There is one scope. Apps that ask for extras get this one, and the token response says so.
        return [SCOPE]

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        try:
            return super().validate_redirect_uri(redirect_uri)
        except InvalidRedirectUriError:
            # Command-line apps listen on a random local port (RFC 8252 section 7.3).
            if redirect_uri is not None and _LOOPBACK.fullmatch(str(redirect_uri)) and any(
                    _LOOPBACK.fullmatch(str(u)) and _no_port(str(u)) == _no_port(str(redirect_uri))
                    for u in self.redirect_uris or []):
                return redirect_uri
            raise


class Code(AuthorizationCode):
    pass


class Refresh(RefreshToken):
    grant_id: str


class Provider:
    def __init__(self, store: Store, public_url: str, *, allow_loopback: bool = False,
                 extra_redirects: tuple[str, ...] = (), cimd: bool = True,
                 cimd_transport: httpx.AsyncBaseTransport | None = None):
        self.store = store
        self.issuer = public_url
        self.resource = f"{public_url}/mcp"
        self.allow_loopback = allow_loopback
        self.extra_redirects = frozenset(extra_redirects)
        self.cimd = cimd
        self._cimd_transport = cimd_transport
        self._cimd_lock = asyncio.Lock()

    # ---------------------------------------------------------------- clients
    def redirect_allowed(self, uri: str) -> bool:
        return (any(rx.fullmatch(uri) for rx in KNOWN_REDIRECTS) or uri in self.extra_redirects
                or (self.allow_loopback and bool(_LOOPBACK.fullmatch(uri))))

    async def get_client(self, client_id: str) -> Client | None:
        if client_id.startswith("https://"):
            return await self._cimd_client(client_id) if self.cimd else None
        row = self.store.client(client_id[:128])
        return Client.model_validate_json(row["data"]) if row and row["kind"] == "dcr" else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or len(uris) > 10 or not all(self.redirect_allowed(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "This server only accepts known AI app callback addresses.")
        # Every client is public: PKCE protects the exchange, and there is no secret to leak.
        client_info.token_endpoint_auth_method = "none"
        client_info.client_secret = client_info.client_secret_expires_at = None
        client_info.scope = SCOPE
        client_info.client_name = (client_info.client_name or "")[:80] or None
        data = client_info.model_dump_json(exclude_none=True)
        if len(data) > 8192:
            raise RegistrationError("invalid_client_metadata", "The registration is too large.")
        try:
            self.store.save_client(client_info.client_id, "dcr", data)
        except OverflowError:
            raise RegistrationError("invalid_client_metadata", "Too many registrations. Try again tomorrow.") from None

    async def _cimd_client(self, url: str) -> Client | None:
        p = urlsplit(url)
        if (len(url) > 512 or p.hostname not in CIMD_HOSTS or p.netloc != p.hostname or p.path in ("", "/")
                or p.fragment or p.query or ".." in p.path):
            return None
        async with self._cimd_lock:
            row = self.store.client(url)
            age = time.time() - row["created_at"] if row else None
            if row and age < CIMD_FRESH:
                return Client.model_validate_json(row["data"])
            try:
                client = await self._fetch_cimd(url)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("client document fetch failed host=%s reason=%s", p.hostname, type(exc).__name__)
                return Client.model_validate_json(row["data"]) if row and age < CIMD_STALE else None
            self.store.save_client(url, "cimd", client.model_dump_json(exclude_none=True))
            return client

    async def _fetch_cimd(self, url: str) -> Client:
        async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False,
                                     transport=self._cimd_transport) as http:
            async with http.stream("GET", url, headers={"Accept": "application/json"}) as r:
                if r.status_code != 200:
                    raise ValueError(f"HTTP {r.status_code}")
                body = b""
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > CIMD_MAX_BYTES:
                        raise ValueError("document too large")
        doc = json.loads(body)
        if not isinstance(doc, dict) or doc.get("client_id") != url:
            raise ValueError("client_id does not match its address")
        uris = [u for u in doc.get("redirect_uris") or [] if isinstance(u, str) and self.redirect_allowed(u)]
        if not uris:
            raise ValueError("no acceptable redirect address")
        try:
            return Client(client_id=url, client_name=str(doc.get("client_name") or "")[:80] or None, redirect_uris=uris,
                          token_endpoint_auth_method="none", scope=SCOPE,
                          grant_types=["authorization_code", "refresh_token"], response_types=["code"])
        except ValidationError:
            raise ValueError("invalid client document") from None

    # ---------------------------------------------------------------- authorization
    def _check_resource(self, resource: str | None) -> bool:
        if resource is None:
            return True
        p = urlsplit(resource)
        canonical = f"{p.scheme.lower()}://{p.netloc.lower()}{p.path.rstrip('/')}"
        return canonical == self.resource and not p.query and not p.fragment

    async def authorize(self, client: Client, params: AuthorizationParams) -> str:
        if not self._check_resource(params.resource):
            raise AuthorizeError("invalid_target", "This sign-in is for a different server.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "A PKCE S256 code_challenge is required.")
        if params.state and len(params.state) > 2048:
            raise AuthorizeError("invalid_request", "state is too long.")
        request_id = self.store.create_pending(client.client_id, params.model_dump(mode="json"), PENDING_TTL)
        return f"{self.issuer}{PREFIX}/signin?{urlencode({'request': request_id})}"

    async def load_authorization_code(self, client: Client, authorization_code: str) -> Code | None:
        row = self.store.code(authorization_code)
        if row is None or row["client_id"] != client.client_id:
            return None
        if row["used_at"] or row["revoked_at"]:
            self.store.use_code(authorization_code)  # replay: revokes what the first use produced
            return None
        p = json.loads(row["params"])
        return Code(code=authorization_code, scopes=row["scopes"].split(), expires_at=row["expires_at"],
                    client_id=row["client_id"], code_challenge=p["code_challenge"], redirect_uri=p["redirect_uri"],
                    redirect_uri_provided_explicitly=p["redirect_uri_provided_explicitly"],
                    resource=row["resource"], subject=row["account_id"])

    def _tokens(self, grant_id: str, scopes: list[str]) -> OAuthToken:
        access, refresh = self.store.issue_tokens(grant_id, ACCESS_TTL, REFRESH_TTL)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=" ".join(scopes), refresh_token=refresh)

    async def exchange_authorization_code(self, client: Client, authorization_code: Code) -> OAuthToken:
        grant_id = self.store.use_code(authorization_code.code)
        if grant_id is None:
            raise TokenError("invalid_grant", "authorization code does not exist")
        return self._tokens(grant_id, authorization_code.scopes)

    async def load_refresh_token(self, client: Client, refresh_token: str) -> Refresh | None:
        row = self.store.token(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        return Refresh(token=refresh_token, client_id=row["client_id"], scopes=row["scopes"].split(),
                       expires_at=row["expires_at"], resource=row["resource"], subject=row["account_id"],
                       grant_id=row["id"])

    async def exchange_refresh_token(self, client: Client, refresh_token: Refresh, scopes: list[str]) -> OAuthToken:
        if not self.store.rotate_refresh(refresh_token.token, REFRESH_GRACE):
            log.warning("retired refresh token reused; connection revoked account=%s", refresh_token.subject)
            raise TokenError("invalid_grant", "refresh token does not exist")
        return self._tokens(refresh_token.grant_id, scopes)

    # ---------------------------------------------------------------- tokens
    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.token(token, "access")
        if row is None:
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                           expires_at=row["expires_at"], resource=row["resource"], subject=row["account_id"],
                           claims={"iss": self.issuer})

    async def verify_token(self, token: str) -> AccessToken | None:
        return await self.load_access_token(token)

    async def revoke_token(self, token: AccessToken | Refresh) -> None:
        self.store.revoke_by_token(token.token)


def client_ip(request: Request) -> str:
    """The visitor's address. Nginx overwrites X-Real-IP, and nothing else can reach this port."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        return request.headers.get("x-real-ip", "")[:45] or peer
    return peer or "unknown"


_STYLE = """
:root{color-scheme:light dark;--bg:#a9a76b;--card:#fbf8ec;--ink:#1f2a1c;--dim:#5d6654;--line:#d8d3bb;--go:#24452c;--goink:#fbf8ec;--bad:#9b2c1f}
@media(prefers-color-scheme:dark){:root{--bg:#23261a;--card:#1b2117;--ink:#f1eedd;--dim:#a9ae9b;--line:#3a4133;--go:#c9c98a;--goink:#1b2117;--bad:#f0a193}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:16px;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,sans-serif}
main{width:100%;max-width:26rem;background:var(--card);border-radius:20px;padding:28px 24px}
h1{font:600 1.5rem/1.2 ui-serif,Georgia,serif;margin:0 0 .5rem}p{margin:.5rem 0}ul{margin:.5rem 0 1rem;padding-left:1.2rem}.dim{color:var(--dim);font-size:.875rem}
label{display:block;margin:1rem 0 .25rem;font-weight:600}input{width:100%;font:inherit;padding:.75rem;border:1px solid var(--line);border-radius:12px;background:transparent;color:inherit}
button{width:100%;font:inherit;font-weight:600;padding:.85rem;border-radius:12px;border:1px solid var(--line);background:transparent;color:inherit;margin-top:.75rem;cursor:pointer}
button.go{background:var(--go);color:var(--goink);border-color:var(--go);margin-top:1.25rem}.bad{color:var(--bad);font-weight:600}
:focus-visible{outline:3px solid var(--go);outline-offset:2px}
"""


def _page(title: str, body: str, status: int = 200, form_target: str | None = None) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    # Browsers apply form-action to the redirect after the form too, so the app's origin is listed.
    form = f"form-action 'self' {form_target}" if form_target else "form-action 'none'"
    return HTMLResponse(
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width,initial-scale=1"><meta name="robots" content="noindex"><title>{title}</title>'
        f'<style nonce="{nonce}">{_STYLE}</style></head><body><main>{body}</main></body></html>',
        status_code=status, headers={
            "Content-Security-Policy": f"default-src 'none'; style-src 'nonce-{nonce}'; {form}; "
                                       "frame-ancestors 'none'; base-uri 'none'",
            "Cache-Control": "no-store", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin"})


def _app_name(client: Client, redirect_uri: str) -> tuple[str, str]:
    """(who is asking, where they return to). The host is verified; the name is only a claim."""
    host = urlsplit(redirect_uri).hostname or "unknown"
    known = {"claude.ai": "Claude", "claude.com": "Claude", "chatgpt.com": "ChatGPT"}
    if host in ("localhost", "127.0.0.1", "::1"):
        return "An app on your own device", "your own device"
    return known.get(host, host), host


def routes(provider: Provider) -> list[Route]:
    store, issuer = provider.store, provider.issuer
    slots = asyncio.Semaphore(2)  # each passphrase check uses 32 MB on purpose

    def limited(bucket: str, limit: int, window: int, handler):
        async def run(request: Request) -> Response:
            if request.method != "OPTIONS" and (wait := store.hit(f"{bucket}:{client_ip(request)}", limit, window)):
                return JSONResponse({"error": "temporarily_unavailable", "error_description": "Too many requests."}, 429,
                                    headers={"Retry-After": str(wait), "Cache-Control": "no-store"})
            return await handler(request)
        return run

    def cors(handler, methods: list[str]):
        app = RequestBodyLimitMiddleware(request_response(handler), 32 * 1024)
        return CORSMiddleware(app, allow_origins="*", allow_methods=methods,
                              allow_headers=["Content-Type", "MCP-Protocol-Version"])

    async def as_metadata(_request: Request) -> Response:
        return JSONResponse({
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}{PREFIX}/authorize",
            "token_endpoint": f"{issuer}{PREFIX}/token",
            "registration_endpoint": f"{issuer}{PREFIX}/register",
            "revocation_endpoint": f"{issuer}{PREFIX}/revoke",
            "scopes_supported": [SCOPE],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "client_id_metadata_document_supported": provider.cimd,
            "authorization_response_iss_parameter_supported": True,
        }, headers={"Cache-Control": "public, max-age=300"})

    sdk_authorize = AuthorizationHandler(provider)

    async def authorize(request: Request) -> Response:
        response = await sdk_authorize.handle(request)
        location = response.headers.get("location")
        if location and not location.startswith(f"{issuer}{PREFIX}/"):  # an error on its way back to the app
            response.headers["location"] = construct_redirect_uri(location, iss=issuer)
        elif response.status_code == 400:
            return _page("Can't connect", "<h1>This app can't connect</h1><p>LinkDownloader doesn't recognize the app "
                         "or its return address. Start again from the app you want to connect.</p>", 400)
        return response

    async def signin(request: Request) -> Response:
        form = await request.form() if request.method == "POST" else None
        request_id = str((form or request.query_params).get("request") or "")
        found = store.pending(request_id) if 20 < len(request_id) < 100 else None
        client = await provider.get_client(found[0]) if found else None
        if not found or not client:
            return _page("Sign-in expired", "<h1>This sign-in has expired</h1><p>Go back to the app and choose "
                         "Connect again.</p>", 400)
        params = found[1]
        redirect_uri, state = params["redirect_uri"], params.get("state")
        target = urlsplit(redirect_uri)
        name, host = _app_name(client, redirect_uri)
        csrf = digest(f"csrf:{request_id}")
        ip = client_ip(request)

        def show(error: str = "", status: int = 200, username: str = "") -> Response:
            e = html.escape
            note = f'<p class="bad" role="alert">{e(error)}</p>' if error else ""
            page = _page("Connect to LinkDownloader", f'''<h1>Connect {e(name)} to LinkDownloader?</h1>
<p>It will be able to:</p><ul><li>read video details and captions from links you give it</li>
<li>download videos and audio with your LinkDownloader account</li>
<li>create short-lived links to those files</li></ul>
<p class="dim">You will return to <strong>{e(host)}</strong>. Only continue if you just started this from that app.</p>{note}
<form method="post" action="{PREFIX}/signin"><input type="hidden" name="request" value="{e(request_id)}">
<input type="hidden" name="csrf" value="{csrf}">
<label for="u">Account name</label><input id="u" name="username" value="{e(username)}" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" maxlength="64">
<label for="p">Passphrase</label><input id="p" name="passphrase" type="password" autocomplete="current-password" maxlength="256">
<button class="go" name="action" value="approve">Sign in and connect</button>
<button name="action" value="deny" formnovalidate>Cancel</button></form>''', status, f"{target.scheme}://{target.netloc}")
            page.set_cookie(_COOKIE, csrf, max_age=PENDING_TTL, path=PREFIX, httponly=True, samesite="strict",
                            secure=issuer.startswith("https://"))
            return page

        if form is None:
            return show()
        origin = request.headers.get("origin")
        if (not hmac.compare_digest(str(form.get("csrf") or "").encode(), csrf.encode())
                or not hmac.compare_digest(request.cookies.get(_COOKIE, "").encode(), csrf.encode())
                or (origin and origin != issuer)):
            return show("Your browser's session didn't match. Please try once more.", 403)

        def back(**values: str | None) -> Response:
            response = RedirectResponse(construct_redirect_uri(redirect_uri, state=state, iss=issuer, **values), 303,
                                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
            response.delete_cookie(_COOKIE, path=PREFIX)
            return response

        if form.get("action") != "approve":
            store.finish_pending(request_id)
            return back(error="access_denied", error_description="The account owner declined.")

        username = str(form.get("username") or "").strip().lower()[:64]
        keys = [(f"signin-ip:{ip}", 10, 900), (f"signin-user:{username}:{ip}", 5, 900), (f"signin-user:{username}", 40, 3600)]
        if any(store.hit(k, limit, window) for k, limit, window in keys):
            log.warning("sign-in throttled ip=%s", ip)
            return show("Too many attempts. Wait 15 minutes, then try again.", 429, username)
        async with slots:
            account = await asyncio.to_thread(store.verify_login, username, str(form.get("passphrase") or ""))
        if account is None:
            log.warning("sign-in failed ip=%s", ip)
            return show("That account name and passphrase don't match.", 401, username)
        for key, _limit, _window in keys:
            store.forgive(key)
        if not store.finish_pending(request_id):
            return _page("Sign-in expired", "<h1>This sign-in was already used</h1><p>Go back to the app and choose "
                         "Connect again.</p>", 400)
        code = store.create_code(account, client.client_id, name, [SCOPE], provider.resource, params, CODE_TTL)
        log.info("connected account=%s app=%s ip=%s", account, host, ip)
        return back(code=code)

    authenticator = ClientAuthenticator(provider)
    register = RegistrationHandler(provider, ClientRegistrationOptions(
        enabled=True, default_scopes=[SCOPE])).handle
    token = TokenHandler(provider, authenticator).handle
    revoke = RevocationHandler(provider, authenticator).handle

    def body_limited(handler):
        return RequestBodyLimitMiddleware(request_response(handler), 32 * 1024)

    return [
        Route("/.well-known/oauth-authorization-server", cors(as_metadata, ["GET"]), methods=["GET", "OPTIONS"]),
        Route(f"{PREFIX}/authorize", body_limited(limited("authorize", 30, 60, authorize)), methods=["GET", "POST"]),
        Route(f"{PREFIX}/signin", body_limited(limited("signin", 30, 60, signin)), methods=["GET", "POST"]),
        # Claude and ChatGPT reach these from shared server addresses, so the limits are generous.
        Route(f"{PREFIX}/token", cors(limited("token", 120, 60, token), ["POST"]), methods=["POST", "OPTIONS"]),
        Route(f"{PREFIX}/register", cors(limited("register", 20, 3600, register), ["POST"]), methods=["POST", "OPTIONS"]),
        Route(f"{PREFIX}/revoke", cors(limited("revoke", 60, 60, revoke), ["POST"]), methods=["POST", "OPTIONS"]),
    ]
