"""The remote MCP server against the REAL FastAPI backend, queue tasks and FFmpeg, all in
process. Only the social platform (yt-dlp's network side) is replaced by a local sample clip.

    pip install -r requirements-dev.txt -r tests_mcp/requirements.txt
    python -m pytest tests_mcp -c tests_mcp/pytest.ini
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import secrets
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from pydantic import SecretStr

from tests.conftest import FFMPEG, HAS_FFMPEG, needs_ffmpeg, sample_media, settings  # noqa: F401

URL = "https://linkdownloader.org"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
KEY = "handoff-key-for-tests-only-" * 2
PASS = "correct horse battery staple"
POST = "https://x.com/janedoe/status/1790000000000000000"


class ThreadQueue:
    """Runs jobs in worker threads, so callers see queued -> running -> completed like in production."""

    def __init__(self):
        self.pool, self.jobs = ThreadPoolExecutor(2), []

    def enqueue(self, job_id, timeout, priority=False):
        from app.jobs.tasks import run_job
        self.jobs.append(job_id)
        self.pool.submit(run_job, job_id)
        return f"t-{job_id}"

    def ping(self):
        return True

    def depth(self):
        return 0


@pytest.fixture
def backend(settings, monkeypatch, sample_media):  # noqa: F811
    from app.db import create_all
    from app.jobs import tasks
    from app.main import create_app
    from app.media.formats import summarize_info
    from app.security.ratelimit import RateLimiter
    from tests.test_formats import load

    settings.require_login = False
    settings.mcp_handoff_key = SecretStr(KEY)
    settings.mcp_handoff_origin = URL
    platform = {"calls": [], "clip": "mp4", "delay": 0.0}

    def fake(request, timeout, on_event=None, settings=None):
        import time
        platform["calls"].append(request)
        time.sleep(platform["delay"])
        if "missing" in request["url"]:
            from app.media.errors import MediaError
            raise MediaError("unavailable", "This video is private or was removed.")
        workdir = Path(request["workdir"])
        workdir.mkdir(parents=True, exist_ok=True)
        info = {**load("twitter.json"), "timestamp": 1715600000, "webpage_url": request["url"]}
        if request["mode"] == "analyze":
            return {"summary": summarize_info(info), "thumbnail": None, "warnings": []}
        shutil.copy(sample_media[platform["clip"]], workdir / "video.mp4")
        return {"filepath": str(workdir / "video.mp4"), "summary": summarize_info(info), "warnings": []}

    monkeypatch.setattr(tasks, "run_ytdlp", fake)
    queue = ThreadQueue()
    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(None))
    create_all()
    app.state.platform = platform
    yield app
    queue.pool.shutdown(wait=True)


class App:
    """An AI app (Claude by default) talking to the server as it would over the internet."""

    def __init__(self, service, http, redirect=CLAUDE):
        self.service, self.http, self.redirect = service, http, redirect
        self.client_id = self.access = self.refresh = None
        self._n = 0

    async def register(self, **extra):
        r = await self.http.post("/mcp/oauth/register", json={
            "client_name": "Claude", "redirect_uris": [self.redirect], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], **extra})
        if r.status_code == 201:
            self.client_id = r.json()["client_id"]
        return r

    def authorize_url(self, **override):
        self.verifier = secrets.token_urlsafe(48)
        self.state = secrets.token_urlsafe(16)
        q = {"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect, "state": self.state,
             "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("="),
             "code_challenge_method": "S256", "scope": "media", "resource": f"{URL}/mcp", **override}
        return "/mcp/oauth/authorize?" + urlencode({k: v for k, v in q.items() if v is not None})

    async def open_signin(self, **override):
        r = await self.http.get(self.authorize_url(**override))
        assert r.status_code == 302, r.text
        page = await self.http.get(r.headers["location"])
        assert page.status_code == 200, page.text
        return page, dict(re.findall(r'name="(request|csrf)" value="([^"]+)"', page.text))

    async def approve(self, fields, username="webby", passphrase=PASS, action="approve", **headers):
        return await self.http.post("/mcp/oauth/signin", headers=headers, data={
            **fields, "username": username, "passphrase": passphrase, "action": action})

    async def exchange(self, code, **override):
        return await self.http.post("/mcp/oauth/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect,
            "client_id": self.client_id, "code_verifier": self.verifier, "resource": f"{URL}/mcp", **override})

    async def renew(self, token=None):
        return await self.http.post("/mcp/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": token or self.refresh, "client_id": self.client_id})

    async def connect(self, username="webby", passphrase=PASS):
        """The whole sign-in, start to finish."""
        assert (await self.register()).status_code == 201
        _page, fields = await self.open_signin()
        r = await self.approve(fields, username, passphrase)
        assert r.status_code == 303, r.text
        q = parse_qs(urlsplit(r.headers["location"]).query)
        assert q["state"] == [self.state] and q["iss"] == [URL]
        r = await self.exchange(q["code"][0])
        assert r.status_code == 200, r.text
        self.access, self.refresh = r.json()["access_token"], r.json()["refresh_token"]
        return self

    async def rpc(self, method, params=None, token=None, headers=None):
        self._n += 1
        token = self.access if token is None else token
        return await self.http.post("/mcp", json={"jsonrpc": "2.0", "id": self._n, "method": method, "params": params or {}},
                                    headers={"Accept": "application/json, text/event-stream",
                                             "MCP-Protocol-Version": "2025-11-25",
                                             **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})

    async def call(self, name, **args):
        r = await self.rpc("tools/call", {"name": name, "arguments": args})
        assert r.status_code == 200, (r.status_code, r.text)
        result = r.json()["result"]
        if result.get("isError"):
            raise ToolFailed(result["content"][0]["text"])
        return result["structuredContent"]


class ToolFailed(Exception):
    pass


@pytest.fixture
def world(tmp_path, backend):
    """`async with world() as app:` gives a running server and an app that hasn't connected yet."""
    from mcp_bridge.remote import Config, Service

    @contextlib.asynccontextmanager
    async def start(cimd_transport=None, accounts=("webby",), **config):
        service = Service(Config(state_dir=tmp_path / "mcp", handoff_key=KEY, **config),
                          backend_transport=httpx.ASGITransport(app=backend), cimd_transport=cimd_transport)
        for name in accounts:
            with contextlib.suppress(ValueError):  # already there after a simulated restart
                service.store.create_account(name, PASS)
        async with service.app.router.lifespan_context(service.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service.app), base_url=URL) as http:
                yield App(service, http)
    return start


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 90))


from tests.conftest import admin, anon_client, app, client, queue  # noqa: E402,F401  (login-mode backend fixtures)
