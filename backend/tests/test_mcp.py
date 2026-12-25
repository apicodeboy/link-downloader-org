"""MCP server (Claude connector): token access, both protocol eras, tools and signed links."""
import json
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import cli
from app.db import session_scope
from app.jobs import tasks
from app.media.errors import MediaError
from app.models import (DownloadHistory, FileKind, JobKind, JobStatus, McpToken, MediaFile, MediaJob, User, utcnow)
from app.routers import mcp
from app.security import mcp_tokens
from tests.conftest import needs_ffmpeg
from tests.test_jobs_api import _completed_analysis
from tests.test_pipeline import fake_ytdlp  # noqa: F401  (fixture)

META = "io.modelcontextprotocol/"
URL = "https://x.com/a/status/1"


def _new_token(user_id: int) -> str:
    with session_scope() as db:
        return mcp_tokens.create_token(db, db.get(User, user_id), "test")[0]


@pytest.fixture
def token(admin):
    return _new_token(admin)


@pytest.fixture
def claude(app, token, monkeypatch):
    monkeypatch.setattr(mcp, "WAIT_SECONDS", 0)
    with TestClient(app, base_url="https://testserver", headers={"Authorization": f"Bearer {token}"}) as c:
        yield c


def rpc(client, method, params=None, headers=None):
    return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                       headers=headers)


def modern(client, method, params=None, version=mcp.MODERN, **headers):
    params = {**(params or {}), "_meta": {f"{META}protocolVersion": version, f"{META}clientCapabilities": {}}}
    h = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if "name" in params:
        h["Mcp-Name"] = params["name"]
    return rpc(client, method, params, {**h, **headers})


def call(client, name, **arguments):
    result = rpc(client, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
    text = result["content"][0]["text"]
    return text if result["isError"] else json.loads(text)


def _video(settings, user_id: int, content=b"video-bytes") -> str:
    analysis = _completed_analysis(user_id)
    with session_scope() as db:
        job = MediaJob(user_id=user_id, kind=JobKind.DOWNLOAD, status=JobStatus.COMPLETED, parent_job_id=analysis)
        db.add(job)
        db.flush()
        (settings.media_dir / f"{job.id}.mp4").write_bytes(content)
        mf = MediaFile(user_id=user_id, job_id=job.id, kind=FileKind.VIDEO, path=f"{job.id}.mp4",
                       filename="clip.mp4", mime_type="video/mp4", size_bytes=len(content), duration=5)
        db.add(mf)
        db.flush()
        job.result = {"media_file_id": mf.id, "filename": "clip.mp4"}
        db.add(DownloadHistory(user_id=user_id, job_id=job.id, media_file_id=mf.id, status="completed", title="Clip"))
        return mf.id


# ------------------------------------------------------------------ access
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer vdmcp_wrong"},
                                     {"X-API-Key": "vdmcp_wrong"}])
def test_requires_a_valid_token(anon_client, token, headers):
    r = rpc(anon_client, "tools/list", headers=headers)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_token_is_not_accepted_in_the_url_and_session_cookie_is_not_enough(client, token):
    assert client.post(f"/api/mcp?token={token}", json={}).status_code == 401


def test_x_api_key_works_and_only_a_hash_is_stored(anon_client, token):
    assert rpc(anon_client, "ping", headers={"X-API-Key": token}).json()["result"] == {}
    with session_scope() as db:
        row = db.query(McpToken).one()
        assert token not in row.token_hash and row.last_used_at is not None


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": "guest"}])
def test_disabled_or_demoted_owner_loses_access(claude, admin, change):
    assert rpc(claude, "ping").status_code == 200
    with session_scope() as db:
        db.query(User).filter_by(id=admin).update(change)
    assert rpc(claude, "ping").status_code == 401


def test_origin_check(claude):
    assert rpc(claude, "ping", headers={"Origin": "https://evil.example"}).status_code == 403
    assert rpc(claude, "ping", headers={"Origin": "https://claude.ai"}).status_code == 200


def test_rate_limits_are_per_user(claude, settings):
    settings.analyze_rate_limit_per_minute = 1
    assert call(claude, "analyze_video", url=URL)["status"] == "queued"
    assert "Too many requests" in call(claude, "analyze_video", url=URL)
    settings.rate_limit_per_minute = 2
    assert rpc(claude, "ping").status_code == 429


# ------------------------------------------------------------------ protocol
def test_legacy_handshake(claude):
    r = rpc(claude, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}).json()["result"]
    assert r["protocolVersion"] == "2025-06-18" and r["serverInfo"]["name"] == "video-downloader"
    assert rpc(claude, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] \
        == "2025-11-25"
    r = claude.post("/api/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202 and r.content == b""
    tools = rpc(claude, "tools/list", headers={"MCP-Protocol-Version": "2025-06-18"}).json()["result"]["tools"]
    assert {t["name"] for t in tools} == set(mcp.TOOLS)
    assert claude.get("/api/mcp").status_code == 405


def test_modern_requests(claude):
    r = modern(claude, "server/discover").json()["result"]
    assert r["resultType"] == "complete" and mcp.MODERN in r["supportedVersions"]
    r = modern(claude, "tools/list").json()["result"]
    assert r["resultType"] == "complete" and r["cacheScope"] == "private" and r["ttlMs"] > 0
    r = modern(claude, "tools/call", {"name": "list_history", "arguments": {}}).json()["result"]
    assert json.loads(r["content"][0]["text"]) == {"items": []}


def test_modern_errors(claude):
    def err(r):
        return r.status_code, r.json()["error"]["code"]

    assert err(modern(claude, "tools/list", version="1900-01-01")) == (400, -32022)
    assert err(modern(claude, "tools/list", **{"Mcp-Method": "tools/call"})) == (400, -32020)
    assert err(modern(claude, "tools/list", **{"MCP-Protocol-Version": "2025-11-25"})) == (400, -32020)
    assert err(modern(claude, "tools/call", {"name": "get_job"}, **{"Mcp-Name": "delete_file"})) == (400, -32020)
    assert err(modern(claude, "initialize")) == (404, -32601)


@pytest.mark.parametrize("body,code", [(b"{", -32700), (b"[]", -32600), (b'{"id":1}', -32600),
                                       (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}', -32602)])
def test_malformed_messages(claude, body, code):
    r = claude.post("/api/mcp", content=body)
    assert r.status_code == 400 and r.json()["error"]["code"] == code


# ------------------------------------------------------------------ tools
def test_analyze_download_flow(claude, admin, queue):
    out = call(claude, "analyze_video", url=URL)
    assert out["finished"] is False and queue.priority == [out["job_id"]]  # the owner's fast lane
    analysis = _completed_analysis(admin)
    out = call(claude, "get_job", job_id=analysis)
    assert out["finished"] and out["formats"][0]["format_id"] == "best"
    out = call(claude, "download_video", analysis_job_id=analysis)
    assert out["kind"] == "download" and out["status"] == "queued"
    assert call(claude, "cancel_job", job_id=out["job_id"])["stage"] == "Cancelled"


def test_waits_for_the_worker(claude, monkeypatch):
    """A job finished by another process while the call waits is returned finished."""
    def worker(_seconds):
        with session_scope() as db:
            db.query(MediaJob).update({MediaJob.status: JobStatus.FAILED, MediaJob.error_message: "Private video"})

    monkeypatch.setattr(mcp, "WAIT_SECONDS", 5)
    monkeypatch.setattr(mcp.time, "sleep", worker)
    out = call(claude, "analyze_video", url=URL)
    assert out["finished"] and out["error"] == "Private video"


def test_problems_are_reported_to_the_model(claude, queue):
    assert call(claude, "analyze_video", url="http://169.254.169.254/latest/meta-data")
    assert "url" in call(claude, "analyze_video")
    assert "Extra inputs" in call(claude, "list_history", user_id=2)
    assert queue.enqueued == []
    assert rpc(claude, "tools/call", {"name": "nope"}).json()["error"]["code"] == -32602


def test_other_users_data_is_out_of_reach(claude, settings):
    with session_scope() as db:
        other = User(username="other", password_hash="!", role="guest")
        db.add(other)
        db.flush()
        uid = other.id
    fid, job = _video(settings, uid), _completed_analysis(uid)
    assert call(claude, "get_file", file_id=fid) == call(claude, "delete_file", file_id=fid) == "File not found."
    assert call(claude, "get_job", job_id=job) == "Job not found."
    assert call(claude, "list_history") == {"items": []}


def test_edit_and_presets(claude, client, admin, settings, queue):
    fid = _video(settings, admin)
    preset = client.post("/api/presets", json={"name": "Reels", "aspect": "9:16"}).json()
    assert call(claude, "list_presets")["items"][0]["id"] == preset["id"]
    out = call(claude, "process_video", file_id=fid, preset_id=preset["id"])
    assert out["kind"] == "process" and queue.enqueued == [out["job_id"]]


# ------------------------------------------------------------------ file links
def test_signed_link_works_without_a_session(app, claude, admin, settings):
    fid = _video(settings, admin)
    assert call(claude, "list_history")["items"][0]["file_id"] == fid
    out = call(claude, "get_file", file_id=fid)
    assert out["source"]["platform"] is None or out["source"]["title"]
    link = out["download_url"]
    assert link.startswith("https://testserver/api/mcp/files/")
    phone = TestClient(app, base_url="https://testserver")
    r = phone.get(link)
    assert r.status_code == 200 and r.content == b"video-bytes"
    assert r.headers["content-disposition"].startswith("attachment")

    # Bound to one file, tamper-proof, and dead once the file is deleted.
    other = _video(settings, admin)
    assert phone.get(link.replace(fid, other)).status_code == 403
    tid, exp, sig = link.split("/")[-2].split(".")
    for bad in (f"{tid}.{int(exp) + 1}.{sig}", f"{tid}.{exp}.é", "x", f"99.{exp}.{sig}", f"²{tid}.{exp}.{sig}"):
        assert phone.get(f"/api/mcp/files/{fid}/{bad}/file.mp4").status_code == 403
    assert fid in call(claude, "delete_file", file_id=fid)["deleted"]
    assert phone.get(link).status_code == 410


def test_link_suits_a_scheduling_service(app, claude, admin, settings):
    """Metricool skips links that expire early, so a link lives exactly as long as its file."""
    fid, expires = _video(settings, admin), utcnow() + timedelta(days=20)
    with session_scope() as db:
        db.get(MediaFile, fid).expires_at = expires
    link = call(claude, "get_file", file_id=fid)["download_url"]
    assert link.endswith("/file.mp4")
    assert int(link.split("/")[-2].split(".")[1]) == int(expires.timestamp())
    r = TestClient(app, base_url="https://testserver").head(link)
    assert r.status_code == 200 and not r.content
    assert r.headers["content-type"] == "video/mp4" and r.headers["content-length"] == "11"


def test_signed_link_expires_and_dies_with_its_token(claude, admin, settings, monkeypatch):
    link = call(claude, "get_file", file_id=_video(settings, admin))["download_url"]
    with monkeypatch.context() as m:
        m.setattr(mcp_tokens.time, "time", lambda: 9e9)
        assert claude.get(link).status_code == 403
    assert claude.get(link).status_code == 200
    with session_scope() as db:
        db.query(McpToken).delete()
    assert claude.get(link).status_code == 403


# ------------------------------------------------------------------ command line
def test_cli_token_lifecycle(anon_client, admin, capsys):
    cli.main(["create-mcp-token", "ADMIN", "--name", "Phone"])
    out = capsys.readouterr().out
    token = re.search(r"vdmcp_\S+", out).group()
    headers = {"Authorization": f"Bearer {token}"}
    assert "https://testserver/api/mcp" in out and rpc(anon_client, "ping", headers=headers).status_code == 200
    cli.main(["list-mcp-tokens"])
    listing = capsys.readouterr().out
    assert "Phone" in listing and token not in listing
    cli.main(["revoke-mcp-token", listing.split()[0]])
    assert rpc(anon_client, "ping", headers=headers).status_code == 401
    with pytest.raises(SystemExit):
        cli.main(["create-mcp-token", "nobody"])


def test_password_reset_revokes_tokens(claude, monkeypatch):
    monkeypatch.setattr(cli, "_read_password", lambda _stdin: "Another-Horse-Battery-9")
    cli.main(["reset-password", "admin"])
    assert rpc(claude, "ping").status_code == 401


def test_migrations_match_the_models(settings):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.db import Base, get_engine, init_engine

    init_engine(settings.database_url)
    cli.main(["init-db"])
    with get_engine().connect() as conn:
        assert "mcp_tokens" in conn.dialect.get_table_names(conn)
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert not [d for d in diff if "mcp_tokens" in str(d)], diff


def test_thumbnail_only_edit_returns_links(claude, admin):
    with session_scope() as db:
        job = MediaJob(user_id=admin, kind=JobKind.PROCESS, status=JobStatus.COMPLETED,
                       result={"media_file_id": None, "thumbnail_file_ids": ["t1", "t2"]})
        db.add(job)
        db.flush()
        job_id = job.id
    out = call(claude, "get_job", job_id=job_id)
    assert "download_url" not in out
    assert [t["file_id"] for t in out["thumbnails"]] == ["t1", "t2"]


# ------------------------------------------------------------------ save_video
def test_pick_format():
    formats = [{"format_id": "best", "height": 1080}, {"format_id": "a", "height": 1080},
               {"format_id": "b", "height": 480}]
    assert [mcp._pick_format(formats, h) for h in (None, 2160, 720, 144)] == ["best", "a", "b", "b"]
    assert mcp._pick_format([{"format_id": "best", "height": None}], 720) == "best"


@needs_ffmpeg
def test_save_video_extracts_and_saves(app, claude, queue, fake_ytdlp, settings):
    queue.run = True
    out = call(claude, "save_video", url="https://x.com/janedoe/status/1", max_height=720)
    assert out["finished"] and out["kind"] == "download" and out["caption"].startswith("Sunrise over the bay")
    assert [c["mode"] for c in fake_ytdlp] == ["analyze", "download"]
    with session_scope() as db:
        assert (settings.media_dir / db.get(MediaFile, out["file_id"]).path).is_file()
    r = TestClient(app, base_url="https://testserver").get(out["download_url"])
    assert r.status_code == 200 and r.content[4:8] == b"ftyp"
    assert call(claude, "list_history")["items"][0]["file_id"] == out["file_id"]


def test_save_video_hands_over_when_the_lookup_is_slow(claude, queue):
    out = call(claude, "save_video", url=URL)
    assert out["kind"] == "analyze" and not out["finished"] and "download_video" in out["next_step"]
    assert queue.enqueued == [out["job_id"]]


def test_save_video_reports_a_failed_lookup(claude, queue, monkeypatch):
    def private(url, s=None):
        raise MediaError("private", "This content is private.")

    monkeypatch.setattr(tasks, "resolve_redirects", private)
    queue.run = True
    out = call(claude, "save_video", url=URL)
    assert out["status"] == "failed" and out["error"] == "This content is private."
    assert len(queue.enqueued) == 1


def test_save_video_respects_the_length_limit(claude, queue, admin, settings, monkeypatch):
    settings.max_duration_seconds = 10  # the fixture video is 31 s
    analysis = _completed_analysis(admin)
    monkeypatch.setattr(mcp, "_start_analysis", lambda ctx, url: analysis)
    assert "longer than" in call(claude, "save_video", url=URL)
    assert queue.enqueued == []
