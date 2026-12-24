"""The remote MCP server: Streamable HTTP behind OAuth, for Claude, ChatGPT and other clients.

It listens on 127.0.0.1 only. Nginx terminates HTTPS and forwards exactly these paths:
    /mcp                                     the MCP endpoint (every request needs a token)
    /mcp/oauth/*                             sign-in, tokens, revocation
    /.well-known/oauth-protected-resource*   tells clients where to sign in
    /.well-known/oauth-authorization-server

    python -m mcp_bridge.remote        run it
    python -m mcp_bridge.admin --help  accounts and connections
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from . import __version__, oauth
from .batch import MAX_LINKS, BatchRunner
from .client import Backend, BridgeError, check_loopback
from .store import Store
from .tools import FETCH, INSTRUCTIONS, READ, Authorized, Batch, Caller, Id, Wait, _require_rights, register

log = logging.getLogger("linkdownloader.mcp")

MAX_BODY = 64 * 1024
# If a caller names an Origin, it must be one of these. Every request still needs a token.
BROWSER_ORIGINS = ["https://claude.ai", "https://claude.com", "https://api.anthropic.com", "https://www.anthropic.com",
                   "https://chatgpt.com"]


@dataclass(frozen=True)
class Config:
    public_url: str = "https://linkdownloader.org"
    port: int = 8011
    backend: str = "http://127.0.0.1:8010"
    cookie_name: str = "vd_session"
    state_dir: Path = Path("/var/lib/linkdownloader-mcp-remote")
    handoff_key: str = ""
    daily_analyses: int = 300
    daily_downloads: int = 60
    calls_per_minute: int = 60
    cimd: bool = True
    allow_loopback_apps: bool = False
    extra_redirect_uris: tuple[str, ...] = ()

    def __post_init__(self):
        p = urlsplit(self.public_url)
        local = p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost")
        if not (p.scheme == "https" or local) or not p.hostname or p.path or p.query or p.fragment or p.username:
            raise ValueError("MCP_PUBLIC_URL must be an https origin such as https://linkdownloader.org")
        check_loopback(self.backend)
        if self.handoff_key and len(self.handoff_key.encode()) < 32:
            raise ValueError("MCP_HANDOFF_KEY must be at least 32 characters")
        if any(not u.startswith("https://") for u in self.extra_redirect_uris):
            raise ValueError("MCP_EXTRA_REDIRECT_URIS may only contain https addresses")

    @classmethod
    def from_env(cls, env=os.environ) -> Config:
        def flag(name: str, default: bool) -> bool:
            return env.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")

        return cls(
            public_url=env.get("MCP_PUBLIC_URL", cls.public_url).rstrip("/"), port=int(env.get("MCP_PORT", cls.port)),
            backend=env.get("LINKDOWNLOADER_LOOPBACK", cls.backend),
            cookie_name=env.get("SESSION_COOKIE_NAME", cls.cookie_name),
            state_dir=Path(env.get("MCP_STATE_DIR", str(cls.state_dir))), handoff_key=env.get("MCP_HANDOFF_KEY", ""),
            daily_analyses=int(env.get("MCP_DAILY_ANALYSES", cls.daily_analyses)),
            daily_downloads=int(env.get("MCP_DAILY_DOWNLOADS", cls.daily_downloads)),
            calls_per_minute=int(env.get("MCP_CALLS_PER_MINUTE", cls.calls_per_minute)),
            cimd=flag("MCP_ENABLE_CIMD", True), allow_loopback_apps=flag("MCP_ALLOW_LOOPBACK_APPS", False),
            extra_redirect_uris=tuple(u.strip() for u in env.get("MCP_EXTRA_REDIRECT_URIS", "").split(",") if u.strip()))


class Service:
    """Everything the running server holds, so tests can build one without a network port."""

    def __init__(self, config: Config, *, backend_transport: httpx.AsyncBaseTransport | None = None,
                 cimd_transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.store = Store(config.state_dir / "mcp.db")
        self.provider = oauth.Provider(self.store, config.public_url, allow_loopback=config.allow_loopback_apps,
                                       extra_redirects=config.extra_redirect_uris, cimd=config.cimd,
                                       cimd_transport=cimd_transport)
        self.batches = BatchRunner(self.store, self.caller_for)
        self._backend_transport = backend_transport
        self._backends: dict[str, Backend] = {}
        self.app = self._build()

    # Each account is its own downloader guest, so the website's own ownership checks keep
    # accounts from seeing each other's jobs and files.
    def caller_for(self, account_id: str) -> Caller:
        c = self.config
        if account_id not in self._backends:
            if len(account_id) != 32 or not account_id.isalnum():
                raise BridgeError("Invalid account.", "configuration")
            self._backends[account_id] = Backend(c.backend, c.state_dir / "sessions" / account_id, c.cookie_name,
                                                 c.handoff_key, transport=self._backend_transport)

        def spend(kind: str) -> None:
            limit = {"analyses": c.daily_analyses, "downloads": c.daily_downloads}[kind]
            if not self.store.spend(account_id, kind, limit):
                raise BridgeError(f"Today's limit of {limit} {kind} is used up. It resets at midnight UTC.", "quota_reached")

        return Caller(self._backends[account_id], account_id, spend)

    async def _caller(self) -> Caller:
        token = get_access_token()
        if token is None or not token.subject:  # unreachable: the HTTP layer already refused it
            raise BridgeError("Sign in first.", "unauthorized")
        if wait := self.store.hit(f"calls:{token.subject}", self.config.calls_per_minute, 60):
            raise BridgeError("Too many calls.", "rate_limited", retry_after=wait)
        return self.caller_for(token.subject)

    def _build(self) -> Starlette:
        url = self.config.public_url
        host = urlsplit(url).netloc
        mcp = MCPServer(
            "LinkDownloader", title="LinkDownloader", version=__version__, instructions=INSTRUCTIONS, website_url=url,
            log_level=None, subscriptions=False, token_verifier=self.provider,
            auth=AuthSettings(issuer_url=url, resource_server_url=f"{url}/mcp", required_scopes=[oauth.SCOPE],
                              scopes_supported=[oauth.SCOPE], validate_token_resource=True))
        tool = register(mcp, self._caller, meta={"securitySchemes": [{"type": "oauth2", "scopes": [oauth.SCOPE]}]})

        @tool("Download several videos", FETCH)
        async def batch_download(
                urls: Annotated[list[str], Field(min_length=1, max_length=MAX_LINKS, description="Links to public posts.")],
                authorized: Authorized = False) -> Batch:
            """Download up to 10 links as MP4 files in the background. Follow progress with batch_status."""
            _require_rights(authorized)
            c = await self._caller()
            return await self.batches.view(c.account_id, self.batches.start(c.account_id, urls), 0)

        @tool("Check a batch", READ)
        async def batch_status(batch_id: Id, wait_seconds: Wait = 0) -> Batch:
            """Check a batch_download, optionally waiting for it to finish."""
            return await self.batches.view((await self._caller()).account_id, batch_id, wait_seconds)

        app = mcp.streamable_http_app(
            streamable_http_path="/mcp", json_response=True, stateless_http=True, max_request_body_size=MAX_BODY,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True, allowed_hosts=[host], allowed_origins=[url, *BROWSER_ORIGINS]))

        async def healthz(_request: Request) -> JSONResponse:  # not forwarded by Nginx
            return JSONResponse({"status": "ok", "version": __version__})

        async def resource_alias(_request: Request) -> RedirectResponse | JSONResponse:
            return JSONResponse({"resource": f"{url}/mcp", "authorization_servers": [url], "scopes_supported": [oauth.SCOPE],
                                 "bearer_methods_supported": ["header"]}, headers={"Access-Control-Allow-Origin": "*"})

        app.router.routes.extend([*oauth.routes(self.provider), Route("/healthz", healthz),
                                  Route("/.well-known/oauth-protected-resource", resource_alias)])
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(url).hostname, "127.0.0.1"], www_redirect=False)
        inner = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(a):
            async with inner(a):
                self.batches.resume()
                janitor = asyncio.create_task(self._housekeeping())
                try:
                    yield
                finally:
                    janitor.cancel()
                    await self.batches.stop()
                    for b in self._backends.values():
                        await b.aclose()
                    self.store.close()

        app.router.lifespan_context = lifespan
        return app

    async def _housekeeping(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.store.cleanup)
            except Exception:
                log.exception("housekeeping failed")
            await asyncio.sleep(3600)


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # These log request addresses or messages, which can contain IDs and parts of links.
    for noisy in ("httpx", "httpcore", "mcp.server.streamable_http", "mcp.server.lowlevel", "mcp.server.mcpserver"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    config = Config.from_env()
    log.info("starting version=%s url=%s/mcp handoff=%s", __version__, config.public_url, bool(config.handoff_key))
    uvicorn.run(Service(config).app, host="127.0.0.1", port=config.port, proxy_headers=False, access_log=False,
                server_header=False, limit_concurrency=64, timeout_keep_alive=30, timeout_graceful_shutdown=20,
                log_config=None)


if __name__ == "__main__":
    main()
