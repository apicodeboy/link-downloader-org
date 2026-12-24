"""End-to-end check of a RUNNING remote MCP server, the way an AI app uses it.

The official MCP client discovers the sign-in from the 401, registers, signs in through the
real page (this script plays the browser), lists the tools and runs the whole workflow:
link -> analysis -> MP4 -> audio check -> direct link -> the actual bytes.

    MCP_PASSPHRASE=... python -m tests_mcp.e2e https://linkdownloader.org/mcp webby [video link]

Without a video link it stops before downloading. Only use links you are authorized to
download. Exit code 0 means every step passed.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
import tempfile
import time
import warnings
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx2
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

warnings.filterwarnings("ignore")
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
# Lets a test inside the server reach file links whose public address isn't live yet.
FILE_BASE = os.environ.get("MCP_E2E_FILE_BASE")


class Memory:
    def __init__(self):
        self.tokens = self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


def step(text: str) -> None:
    print(f"  ok  {text}", flush=True)


class Browser:
    """Opens the sign-in page, checks it, fills it in and stops at the redirect back to the app."""

    def __init__(self, username: str, passphrase: str):
        self.username, self.passphrase, self.result = username, passphrase, None

    async def open(self, url: str) -> None:
        async with httpx2.AsyncClient(follow_redirects=True, timeout=30) as web:
            page = await web.get(url)
            assert page.status_code == 200 and "Connect Claude to LinkDownloader?" in page.text, page.text[:300]
            fields = dict(re.findall(r'name="(request|csrf)" value="([^"]+)"', page.text))
            action = urljoin(str(page.url), re.search(r'action="([^"]+)"', page.text)[1])
            done = await web.post(action, follow_redirects=False, headers={"Origin": f"{page.url.scheme}://{page.url.netloc.decode()}"},
                                  data={**fields, "username": self.username, "passphrase": self.passphrase, "action": "approve"})
            assert done.status_code == 303 and done.headers["location"].startswith(CALLBACK), done.status_code
            q = parse_qs(urlsplit(done.headers["location"]).query)
            self.result = AuthorizationCodeResult(code=q["code"][0], state=q["state"][0], iss=q["iss"][0])

    async def callback(self) -> AuthorizationCodeResult:
        return self.result


async def session(url: str, username: str, passphrase: str, mode: str, link: str | None) -> None:
    browser, memory = Browser(username, passphrase), Memory()
    auth = OAuthClientProvider(url, OAuthClientMetadata(client_name="E2E check", redirect_uris=[CALLBACK],
                                                        token_endpoint_auth_method="none"),
                               memory, browser.open, browser.callback)
    async with Client(url, auth=auth, mode=mode, read_timeout_seconds=120) as c:
        step(f"signed in through OAuth discovery; protocol {c.protocol_version}")
        names = sorted(t.name for t in (await c.list_tools()).tools)
        assert len(names) == 12, names
        step(f"{len(names)} tools: {', '.join(names)}")

        async def call(name, **args):
            r = await c.call_tool(name, args)
            if r.is_error:
                raise AssertionError(f"{name}: {r.content[0].text}")
            return r.structured_content

        health = await call("health")
        assert health["status"] == "ok", health
        step(f"health {health}")
        refused = await c.call_tool("analyze_video", {"url": "http://169.254.169.254/latest/meta-data/", "authorized": True})
        assert refused.is_error and "ip_literal" in refused.content[0].text
        step("a link to an internal address is refused")
        if not link:
            return
        started = time.monotonic()
        m = await call("download_video", url=link, authorized=True, wait_seconds=45)
        for _ in range(20):
            if m["kind"] == "analyze" and m["status"] == "completed":
                m = await call("download_video", analysis_job_id=m["job_id"], authorized=True, wait_seconds=45)
            if m["status"] in ("completed", "failed"):
                break
            m = (await call("job_status", job_id=m["job_id"], wait_seconds=45))["result"]
        assert m["status"] == "completed" and m["media_file_id"], m
        step(f"downloaded in {time.monotonic() - started:.1f}s: {m['width']}x{m['height']} {m['duration_seconds']}s "
             f"{m['file_size_bytes']} bytes {m['video_codec']}/{m['audio_codec']} audio={m['has_audio']} "
             f"platform={m['platform']} published={m['published_at']} caption={bool(m['caption'])}")
        if not health["handoff_available"]:
            print("  --  file links are off on this server; stopping here")
            return
        info = await call("create_upload_handoff", media_file_id=m["media_file_id"], authorized=True)
        address = info["download_url"]
        if FILE_BASE:
            address = FILE_BASE.rstrip("/") + urlsplit(address).path
        with tempfile.TemporaryDirectory() as d:
            async with httpx2.AsyncClient(timeout=120) as anyone:
                r = await anyone.get(address)
                assert r.status_code == 200 and r.headers["content-type"] == "video/mp4", r.status_code
                assert len(r.content) == m["file_size_bytes"] and r.content[4:8] == b"ftyp"
                assert (await anyone.get(address[:-1] + ("0" if address[-1] != "0" else "1"))).status_code == 404
            f = Path(d) / "video.mp4"
            f.write_bytes(r.content)
            step(f"direct link returned the real MP4, sha256 {hashlib.sha256(r.content).hexdigest()[:16]}…; a changed link is refused")
            try:
                p = await asyncio.create_subprocess_exec("ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                                                         "-of", "csv=p=0", str(f), stdout=asyncio.subprocess.PIPE)
                kinds = set((await p.communicate())[0].decode().split())
                assert "video" in kinds and ("audio" in kinds) == m["has_audio"], kinds
                step(f"ffprobe confirms the streams: {', '.join(sorted(kinds))}")
            except FileNotFoundError:
                pass
        if m["has_audio"]:
            a = await call("download_audio", media_file_id=m["media_file_id"], authorized=True, wait_seconds=45)
            assert a["status"] == "completed" and a["file_format"] == "m4a", a
            step(f"audio only: {a['file_size_bytes']} bytes {a['audio_codec']}")


async def main() -> int:
    if len(sys.argv) < 3 or not os.environ.get("MCP_PASSPHRASE"):
        print(__doc__)
        return 2
    url, username, link = sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None
    async with httpx2.AsyncClient(timeout=30) as web:
        r = await web.post(url, json={})
        assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"], r.status_code
        step("without a token: 401 with sign-in discovery")
        r = await web.post(url, json={}, headers={"Authorization": "Bearer not-a-real-token"})
        assert r.status_code == 401
        step("with a wrong token: 401")
    print("Newest protocol:")
    await session(url, username, os.environ["MCP_PASSPHRASE"], "auto", link)
    print("Handshake protocol (2025-11-25 and earlier):")
    await session(url, username, os.environ["MCP_PASSPHRASE"], "legacy", None)
    print("PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
