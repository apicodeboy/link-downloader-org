"""The tools, end to end through sign-in, the real backend, its queue tasks and FFmpeg."""
import asyncio
import hashlib
import logging
import subprocess
import time
from urllib.parse import urlsplit

import httpx
import pytest

from tests_mcp.conftest import FFMPEG, KEY, POST, URL, App, ToolFailed, needs_ffmpeg, run

SIX = {"health", "analyze_video", "job_status", "download_video", "media_info", "create_upload_handoff"}
ADDED = {"list_supported_platforms", "get_metadata", "get_caption", "download_audio", "batch_download", "batch_status"}


def test_protocol_versions_and_tool_list(world):
    async def go():
        async with world() as app:
            await app.connect()
            for version in ("2025-03-26", "2025-06-18", "2025-11-25"):
                r = await app.rpc("initialize", {"protocolVersion": version, "capabilities": {},
                                                 "clientInfo": {"name": "t", "version": "1"}},
                                  headers={"MCP-Protocol-Version": version})
                assert r.json()["result"]["protocolVersion"] == version
                assert "tools" in r.json()["result"]["capabilities"] and r.headers["content-type"] == "application/json"
            tools = {t["name"]: t for t in (await app.rpc("tools/list")).json()["result"]["tools"]}
            assert set(tools) == SIX | ADDED
            for t in tools.values():
                assert t["description"] and t["inputSchema"]["type"] == "object" and t["outputSchema"]["type"] == "object"
                assert t["_meta"]["securitySchemes"] == [{"type": "oauth2", "scopes": ["media"]}]
            assert tools["health"]["annotations"]["readOnlyHint"] is True
            assert tools["download_video"]["annotations"]["readOnlyHint"] is False
            # The original arguments still work.
            props = tools["download_video"]["inputSchema"]["properties"]
            assert {"analysis_job_id", "format_id", "authorized"} <= set(props)
    run(go())


def test_http_layer_refuses_what_it_should(world):
    async def go():
        async with world() as app:
            await app.connect()
            auth = {"Authorization": f"Bearer {app.access}", "Accept": "application/json, text/event-stream"}
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            assert (await app.http.get("/mcp", headers=auth)).status_code == 405
            assert (await app.http.post("/mcp", headers={**auth, "Host": "evil.example"}, json=body)).status_code == 400
            assert (await app.http.post("/mcp", headers={**auth, "Origin": "https://evil.example"}, json=body)).status_code == 403
            assert (await app.http.post("/mcp", headers={**auth, "Origin": "https://claude.ai"}, json=body)).status_code == 200
            assert (await app.http.post("/mcp", headers=auth, content=b"x" * 70000)).status_code in (413, 415)
            big = {**body, "params": {"x": "y" * 70000}}
            assert (await app.http.post("/mcp", headers=auth, json=big)).status_code == 413
            r = await app.http.post("/mcp", headers={**auth, "Content-Type": "application/json"}, content=b"{nope")
            assert r.status_code == 400 and r.json()["error"]["code"] == -32700
            r = await app.rpc("no/such/method")
            assert r.json()["error"]["code"] == -32601
            with pytest.raises(ToolFailed):
                await app.call("no_such_tool")
    run(go())


@needs_ffmpeg
def test_link_to_file_to_metricool_link(world, backend):
    """The whole intended workflow: link -> analyze -> real MP4 -> audio check -> direct link."""
    async def go():
        async with world() as app:
            await app.connect()
            h = await app.call("health")
            assert h == {"status": "ok", "checks": {"database": True, "queue": True, "ffmpeg": True}, "handoff_available": True}
            m = await app.call("download_video", url=POST, authorized=True)
            assert m["status"] == "completed" and m["file_format"] == "mp4" and m["has_audio"] is True
            assert (m["width"], m["height"]) == (640, 360) and 1.5 < m["duration_seconds"] < 2.5
            assert m["audio_codec"] == "aac" and m["file_size_bytes"] > 1000 and m["expires_at"]
            assert m["platform"] == "twitter" and m["caption"].startswith("Sunrise over the bay 🌅\n\n")
            assert m["published_at"] == "2024-05-13T11:33:20Z"
            assert m["source_page_url"] == POST
            # Nothing calls the web page a download, and no media link appears until it is asked for.
            assert "download_url" not in m and "/api/mcp-handoff/" not in str(m)
            assert await app.call("media_info", media_file_id=m["media_file_id"]) == {**m, "progress": None, "stage": None}

            link = await app.call("create_upload_handoff", media_file_id=m["media_file_id"], authorized=True)
            assert link["file_format"] == "mp4" and link["has_audio"] is True
            assert link["download_url"].startswith(f"{URL}/api/mcp-handoff/")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=backend), base_url=URL) as anyone:
                r = await anyone.get(urlsplit(link["download_url"]).path)  # no cookie, as Metricool would
                assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
                assert len(r.content) == link["file_size_bytes"] and r.content[4:8] == b"ftyp"
                assert (await anyone.head(urlsplit(link["download_url"]).path)).status_code == 200
    run(go())


@needs_ffmpeg
def test_original_step_by_step_flow(world):
    async def go():
        async with world() as app:
            await app.connect()
            a = await app.call("analyze_video", url=POST, authorized=True)
            assert a["status"] == "completed" and a["formats"][0]["format_id"] == "best"
            c = await app.call("get_caption", analysis_job_id=a["job_id"])  # no second fetch
            assert c["caption"] == a["caption"] and c["hashtags"] == ["#sunrise", "#Café", "#日本"]
            assert (await app.call("get_metadata", analysis_job_id=a["job_id"]))["published_at"] == a["published_at"]
            d = await app.call("download_video", analysis_job_id=a["job_id"], format_id="best", authorized=True, wait_seconds=0)
            assert d["status"] in ("queued", "downloading", "processing", "completed")
            done = (await app.call("job_status", job_id=d["job_id"], wait_seconds=30))["result"]
            assert done["status"] == "completed" and done["media_file_id"]
            with pytest.raises(ToolFailed, match="invalid_format"):
                await app.call("download_video", analysis_job_id=a["job_id"], format_id="nope", authorized=True)
    run(go())


@needs_ffmpeg
def test_audio_only(world, backend):
    async def go():
        async with world() as app:
            await app.connect()
            m = await app.call("download_video", url=POST, authorized=True)
            a = await app.call("download_audio", media_file_id=m["media_file_id"], authorized=True)
            assert a["file_format"] == "m4a" and a["has_audio"] is True and a["width"] is None
            assert a["caption"] == m["caption"] and a["source_page_url"] == POST
            link = await app.call("create_upload_handoff", media_file_id=a["media_file_id"], authorized=True)
            assert link["file_format"] == "m4a"
    run(go())


@needs_ffmpeg
def test_silent_video_is_reported_not_hidden(world, backend):
    async def go():
        backend.state.platform["clip"] = "silent"
        async with world() as app:
            await app.connect()
            m = await app.call("download_video", url=POST, authorized=True)
            assert m["status"] == "completed" and m["has_audio"] is False
            with pytest.raises(ToolFailed, match="no_audio"):
                await app.call("create_upload_handoff", media_file_id=m["media_file_id"], authorized=True)
    run(go())


def test_permission_must_be_stated(world, backend):
    async def go():
        async with world() as app:
            await app.connect()
            some = "0" * 32
            for name, args in (("analyze_video", {"url": POST}), ("get_metadata", {"url": POST}), ("get_caption", {"url": POST}),
                               ("download_video", {"url": POST}), ("download_video", {"analysis_job_id": some}),
                               ("download_audio", {"media_file_id": some}), ("create_upload_handoff", {"media_file_id": some}),
                               ("batch_download", {"urls": [POST]})):
                with pytest.raises(ToolFailed, match="authorization_required"):
                    await app.call(name, **args)
            assert backend.state.platform["calls"] == []
    run(go())


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8010/api/admin/status", "http://localhost/", "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/", "http://2130706433/", "http://0x7f000001/", "file:///etc/passwd", "ftp://x.com/a", "gopher://x.com/",
    "https://x.com@127.0.0.1/", "https://x.com:22/a", "https://metadata.google.internal/", "https://x.com.evil.example/a",
    "https://evil.example/?u=https://x.com/", "https://x.com\\@127.0.0.1/", "not a link", "--exec=id", "https://x.com/a\nb"])
def test_dangerous_links_never_reach_the_downloader(world, backend, url):
    async def go():
        async with world() as app:
            await app.connect()
            for name in ("analyze_video", "download_video"):
                with pytest.raises(ToolFailed, match=r"\[(ip_literal|blocked_host|invalid_scheme|invalid_url|invalid_port|unsupported_site)\]"):
                    await app.call(name, url=url, authorized=True)
            assert backend.state.platform["calls"] == []
    run(go())


@pytest.mark.parametrize("bad", ["../../etc/passwd", "a" * 31, "A" * 32, "x/../y", "0" * 32 + "/file", "0" * 32 + "?a=1"])
def test_ids_cannot_reach_other_routes(world, bad):
    async def go():
        async with world() as app:
            await app.connect()
            for name, arg in (("job_status", "job_id"), ("media_info", "media_file_id"), ("get_caption", "analysis_job_id")):
                with pytest.raises(ToolFailed, match="invalid_id"):
                    await app.call(name, **{arg: bad})
    run(go())


@needs_ffmpeg
def test_accounts_cannot_see_each_other(world):
    async def go():
        async with world(accounts=("webby", "guest2")) as a:
            await a.connect("webby")
            b = App(a.service, a.http)
            await b.connect("guest2")
            m = await a.call("download_video", url=POST, authorized=True)
            batch = await a.call("batch_download", urls=[POST], authorized=True)
            for name, args in (("job_status", {"job_id": m["job_id"]}), ("media_info", {"media_file_id": m["media_file_id"]}),
                               ("create_upload_handoff", {"media_file_id": m["media_file_id"], "authorized": True}),
                               ("download_audio", {"media_file_id": m["media_file_id"], "authorized": True}),
                               ("get_caption", {"analysis_job_id": m["analysis_job_id"]}),
                               ("batch_status", {"batch_id": batch["batch_id"]})):
                with pytest.raises(ToolFailed, match="not_found"):
                    await b.call(name, **args)
            sessions = list((a.service.config.state_dir / "sessions").iterdir())
            assert len(sessions) == 2 and len({p.read_text() for p in sessions}) == 2
            assert all(p.stat().st_mode & 0o777 == 0o600 for p in sessions)
    run(go())


def test_platform_failures_are_explained(world):
    async def go():
        async with world() as app:
            await app.connect()
            with pytest.raises(ToolFailed, match=r"\[unavailable\] This video is private or was removed"):
                await app.call("download_video", url="https://x.com/a/status/missing", authorized=True)
            a = await app.call("analyze_video", url="https://x.com/a/status/missing", authorized=True)
            assert a["status"] == "failed" and a["error"].startswith("unavailable:")
    run(go())


def test_platform_list_comes_from_the_site(world):
    async def go():
        async with world() as app:
            await app.connect()
            p = await app.call("list_supported_platforms")
            assert p["platforms"] == ["X / Twitter", "Instagram", "Facebook", "TikTok", "YouTube", "Reddit"]
            assert p["max_file_size_mb"] == 300 and p["files_kept_minutes"] == 60
    run(go())


def test_quota_and_call_limit(world):
    async def go():
        async with world(daily_analyses=2, daily_downloads=1) as app:
            await app.connect()
            await app.call("analyze_video", url=POST, authorized=True)
            await app.call("analyze_video", url=POST, authorized=True)
            with pytest.raises(ToolFailed, match="quota_reached"):
                await app.call("analyze_video", url=POST, authorized=True)
        async with world(calls_per_minute=3, accounts=("other",)) as app:
            await app.connect("other")
            codes = []
            for _ in range(5):
                try:
                    await app.call("list_supported_platforms")
                    codes.append("ok")
                except ToolFailed as e:
                    assert "[rate_limited]" in str(e) and "Try again in" in str(e)
                    codes.append("limited")
            assert codes == ["ok"] * 3 + ["limited"] * 2
    run(go())


@needs_ffmpeg
def test_batch_mixes_successes_and_failures(world):
    async def go():
        async with world() as app:
            await app.connect()
            urls = [f"https://x.com/a/status/{n}" for n in range(1, 5)] + ["https://x.com/a/status/missing", "http://10.0.0.1/"]
            b = await app.call("batch_download", urls=[*urls, urls[0]], authorized=True)
            assert b["total"] == 6 and b["finished"] is False
            with pytest.raises(ToolFailed, match="batch_running"):
                await app.call("batch_download", urls=[POST], authorized=True)
            while not b["finished"]:
                b = await app.call("batch_status", batch_id=b["batch_id"], wait_seconds=20)
            assert (b["completed"], b["failed"]) == (4, 2)
            assert all(i["media_file_id"] and i["has_audio"] for i in b["items"][:4])
            assert b["items"][4]["error"].startswith("unavailable") and b["items"][5]["error"].startswith("ip_literal")
            with pytest.raises(ToolFailed):
                await app.call("batch_download", urls=[POST] * 11, authorized=True)
    run(go())


@needs_ffmpeg
def test_batch_continues_after_a_restart(world, backend):
    async def go():
        backend.state.platform["delay"] = 0.4
        async with world() as app:
            await app.connect()
            b = await app.call("batch_download", urls=[f"https://x.com/a/status/{n}" for n in range(1, 6)], authorized=True)
            await asyncio.sleep(0.8)
        async with world() as again:
            again.access = app.access
            while not b["finished"]:
                b = await again.call("batch_status", batch_id=b["batch_id"], wait_seconds=20)
            assert b["completed"] == 5
    run(go())


@needs_ffmpeg
def test_many_calls_at_once(world, backend):
    async def go():
        backend.state.platform["delay"] = 1.0
        async with world() as app:
            await app.connect()
            slow = asyncio.create_task(app.call("download_video", url=POST, authorized=True))
            await asyncio.sleep(0.2)
            start = time.monotonic()
            await asyncio.gather(*(app.call("list_supported_platforms") for _ in range(20)))
            assert time.monotonic() - start < 1.5  # a slow download doesn't hold up anything else
            assert (await slow)["status"] == "completed"
    run(go())


@needs_ffmpeg
def test_expired_files_are_gone(world, settings):
    from app.db import session_scope
    from app.jobs.cleanup import cleanup_expired
    from app.models import MediaFile, utcnow

    async def go():
        async with world() as app:
            await app.connect()
            m = await app.call("download_video", url=POST, authorized=True)
            with session_scope() as db:
                db.get(MediaFile, m["media_file_id"]).expires_at = utcnow()
            assert cleanup_expired(settings)["files_deleted"] >= 1
            assert not list(settings.media_dir.rglob("*.mp4"))
            i = await app.call("media_info", media_file_id=m["media_file_id"])
            assert i["status"] == "expired" and "expired" in i["next_step"]
            with pytest.raises(ToolFailed, match="expired"):
                await app.call("create_upload_handoff", media_file_id=m["media_file_id"], authorized=True)
    run(go())


@needs_ffmpeg
def test_logs_hold_no_secrets(world, caplog):
    async def go():
        with caplog.at_level(logging.INFO):
            async with world() as app:
                await app.connect()
                m = await app.call("download_video", url=POST, authorized=True)
                link = await app.call("create_upload_handoff", media_file_id=m["media_file_id"], authorized=True)
                await app.renew()
        ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("linkdownloader") or r.name.startswith("mcp"))
        assert "tool=download_video outcome=ok" in ours
        for secret in (app.access, app.refresh, KEY, link["download_url"].rsplit("/", 1)[1], POST, "Sunrise", m["media_file_id"]):
            assert secret not in ours
    run(go())


def test_expired_downloader_session_is_replaced_quietly(world):
    """The website's guest sessions end after 30 days. The connection to Claude must not."""
    from app.db import session_scope
    from app.models import UserSession

    async def go():
        async with world() as app:
            await app.connect()
            first = await app.call("analyze_video", url=POST, authorized=True)
            session = next((app.service.config.state_dir / "sessions").iterdir())
            before = session.read_text()
            with session_scope() as db:
                db.query(UserSession).delete()
            assert (await app.call("analyze_video", url=POST, authorized=True))["status"] == "completed"
            assert session.read_text() != before
            with pytest.raises(ToolFailed, match="not_found"):  # a new identity can't reach the old one's jobs
                await app.call("job_status", job_id=first["job_id"])
    run(go())


def test_backend_down_is_a_clean_error(world, monkeypatch):
    async def go():
        async with world() as app:
            await app.connect()

            async def refuse(*_a, **_k):
                raise httpx.ConnectError("no")
            monkeypatch.setattr(httpx.AsyncClient, "request", refuse, raising=True)
            r = await app.http.send(app.http.build_request("POST", "/mcp", headers={
                "Authorization": f"Bearer {app.access}", "Accept": "application/json"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "health", "arguments": {}}}))
            result = r.json()["result"]
            assert result["isError"] and "backend_unavailable" in result["content"][0]["text"]
    run(go())


def test_backend_address_must_be_loopback():
    from mcp_bridge.client import Backend, BridgeError
    from mcp_bridge.remote import Config
    for bad in ("http://10.0.0.5:8010", "https://127.0.0.1:8010", "http://127.0.0.1", "http://a@127.0.0.1:8010",
                "http://localhost:8010", "http://127.0.0.1:8010/x"):
        with pytest.raises(BridgeError):
            Backend(bad, "/tmp/none")
    for bad in ("http://linkdownloader.org", "https://linkdownloader.org/x", "linkdownloader.org"):
        with pytest.raises(ValueError):
            Config(public_url=bad)


def test_admin_session_is_never_used(tmp_path, app, client):
    """If the session file somehow held the owner's admin cookie, the bridge must refuse it."""
    from mcp_bridge.client import Backend, BridgeError
    cookie = client.cookies["vd_session"]
    state = tmp_path / "session"
    state.write_text(cookie)

    async def go():
        b = Backend("http://127.0.0.1:8010", state, transport=httpx.ASGITransport(app=app))
        with pytest.raises(BridgeError, match="own guest identity"):
            await b.request("POST", "/api/media/analyze", {"url": POST})
        with pytest.raises(BridgeError, match="Invalid backend route"):
            await b.request("GET", "/api/admin/status")
    run(go())
