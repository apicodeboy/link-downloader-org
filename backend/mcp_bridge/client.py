"""Session-preserving, least-privilege client for the existing loopback FastAPI API.

One `Backend` object is one downloader identity: its own guest session, stored in its own
0600 file. The bridge never holds an administrator session, and the rest of the bridge can
only reach the short list of routes in `_ROUTES`.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}")
_HEX = "[0-9a-f]{32}"
# Every backend route the bridge may call. Anything else is refused before a request is made.
_ROUTES = [(m, re.compile(p)) for m, p in (
    ("GET", r"/api/health"), ("GET", r"/api/site"),
    ("POST", r"/api/media/analyze"), ("POST", r"/api/media/download"),
    ("GET", rf"/api/jobs/{_HEX}"), ("GET", rf"/api/media/{_HEX}"),
    ("GET", r"/api/mcp-handoff/status"), ("POST", rf"/api/mcp-handoff/{_HEX}"),
    ("POST", rf"/api/mcp-handoff/{_HEX}/audio"),
)]
_PUBLIC = {"/api/health", "/api/site"}
_IDENTITY_MAX_AGE = 600  # re-check the guest identity at least this often (seconds)


class BridgeError(RuntimeError):
    """A failure that is safe to show to the AI client. Never put secrets or URLs in it."""

    def __init__(self, message: str, code: str = "bridge_error", status: int | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.message, self.code, self.status, self.retry_after = message, code, status, retry_after


def file_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise BridgeError("Invalid job or media ID.", "invalid_id")
    return value


def check_loopback(base: str) -> str:
    p = urlsplit(base)
    if (p.scheme != "http" or p.hostname not in {"127.0.0.1", "::1"}
            or not p.port or p.path not in ("", "/") or p.username
            or p.password or p.query or p.fragment):
        raise BridgeError("The backend must be a fixed loopback HTTP address.", "configuration")
    return base.rstrip("/")


class Backend:
    def __init__(self, base: str, state: Path, cookie_name: str = "vd_session", bridge_key: str = "",
                 transport: httpx.AsyncBaseTransport | None = None):
        self.base = check_loopback(base)
        self.state = Path(state)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cookie_name):
            raise BridgeError("Invalid session cookie name.", "configuration")
        self.cookie_name = cookie_name
        self._bridge_key = bridge_key if len(bridge_key.encode()) >= 32 else ""
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._identity: tuple[str, str, float] | None = None  # cookie, csrf, checked_at

    @property
    def has_bridge_key(self) -> bool:
        return bool(self._bridge_key)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            # trust_env=False: never send loopback traffic through a proxy from the environment.
            self._http = httpx.AsyncClient(
                base_url=self.base, trust_env=False, follow_redirects=False, transport=self._transport,
                timeout=httpx.Timeout(20, connect=5), limits=httpx.Limits(max_connections=20))
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        try:
            obj = response.json()
        except ValueError:
            raise BridgeError(f"The downloader returned HTTP {response.status_code} without JSON.",
                              "backend_error", response.status_code) from None
        if not isinstance(obj, dict):
            raise BridgeError("Unexpected downloader response.", "backend_error", response.status_code)
        if response.is_error or response.is_redirect:
            detail = obj.get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            message = detail.get("message") if isinstance(detail, dict) else None
            retry = response.headers.get("retry-after", "")
            raise BridgeError(message or f"The downloader returned HTTP {response.status_code}.",
                              code or "backend_error", response.status_code,
                              int(retry) if retry.isdigit() else None)
        return obj

    async def _send(self, method: str, path: str, **kw) -> httpx.Response:
        # Cookies are sent explicitly per request; the shared client must never remember any.
        client = self._client()
        client.cookies.clear()
        try:
            return await client.request(method, path, **kw)
        except httpx.TimeoutException:
            raise BridgeError("The downloader did not answer in time. Try again.", "backend_timeout") from None
        except httpx.HTTPError:
            raise BridgeError("The downloader is not reachable right now.", "backend_unavailable") from None

    async def _get_identity(self, stale: str | None = None) -> tuple[str, str]:
        """Return (cookie, csrf). `stale` is a cookie the backend has just refused."""
        async with self._lock:
            if self._identity and self._identity[0] != stale and time.monotonic() - self._identity[2] < _IDENTITY_MAX_AGE:
                return self._identity[0], self._identity[1]
            self.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.state, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "r+", encoding="utf-8") as store:
                os.fchmod(store.fileno(), 0o600)
                await asyncio.to_thread(fcntl.flock, store, fcntl.LOCK_EX)
                raw = store.read(4096).strip()
                if raw and not _TOKEN.fullmatch(raw):
                    raise BridgeError("Invalid stored session. Reset the state file on the server.", "configuration")
                headers = {"Cookie": f"{self.cookie_name}={raw}"} if raw else {}
                response = await self._send("GET", "/api/auth/me", headers=headers)
                identity = self._json(response)
                # Never use an administrator browser session or password.
                if (identity.get("user") or {}).get("role") != "guest":
                    raise BridgeError("The bridge requires its own guest identity.", "configuration")
                fresh = response.cookies.get(self.cookie_name) or raw
                csrf = identity.get("csrf_token")
                if not fresh or not _TOKEN.fullmatch(fresh) or not isinstance(csrf, str) or not csrf:
                    raise BridgeError("The downloader did not return a usable guest session.", "backend_error")
                if fresh != raw:
                    store.seek(0)
                    store.write(fresh)
                    store.truncate()
                    store.flush()
                    os.fsync(store.fileno())
            self._identity = (fresh, csrf, time.monotonic())
            return fresh, csrf

    async def request(self, method: str, path: str, body: dict | None = None, *, bridge: bool = False) -> dict:
        # All callers use fixed internal routes, never an arbitrary destination.
        if not any(m == method and rx.fullmatch(path) for m, rx in _ROUTES):
            raise BridgeError("Invalid backend route.", "invalid_route")
        if path in _PUBLIC:
            return self._json(await self._send(method, path))
        if bridge and not self._bridge_key:
            raise BridgeError("File handoff is not configured on this server.", "handoff_disabled")
        cookie, csrf = await self._get_identity()
        for attempt in (1, 2):
            headers = {"Cookie": f"{self.cookie_name}={cookie}", "X-CSRF-Token": csrf}
            if bridge:
                headers["X-LinkDownloader-Bridge-Key"] = self._bridge_key
            response = await self._send(method, path, headers=headers, json=body)
            try:
                return self._json(response)
            except BridgeError as exc:
                if attempt == 1 and exc.code in ("not_authenticated", "csrf_failed"):
                    cookie, csrf = await self._get_identity(stale=cookie)  # expired: refresh once
                    continue
                raise
        raise AssertionError("unreachable")

    async def health(self) -> dict:
        return await self.request("GET", "/api/health")
