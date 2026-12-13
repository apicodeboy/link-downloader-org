"""Verify opt-in and file-scoped authorization without external downloads."""
from datetime import timedelta
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.db import session_scope
from app.models import MediaFile, utcnow
from app.routers.mcp_handoff import _sign


def _guest(app):
    c = TestClient(app, base_url="https://testserver")
    me = c.get("/api/auth/me").json()
    c.headers["X-CSRF-Token"] = me["csrf_token"]
    return c, me["user"]["id"]


def _file(settings, owner, audio="aac"):
    relative = f"test-{owner}-{audio}.mp4"
    (settings.media_dir / relative).write_bytes(b"fake mp4 bytes")
    with session_scope() as db:
        mf = MediaFile(user_id=owner, kind="video", path=relative, filename="sample.mp4",
                       mime_type="video/mp4", size_bytes=14, acodec=audio,
                       expires_at=utcnow() + timedelta(minutes=20))
        db.add(mf)
        db.flush()
        return mf.id


def test_handoff_is_opt_in_and_preserves_ownership(app, settings):
    settings.require_login = False
    a, owner = _guest(app)
    b, _ = _guest(app)
    fid = _file(settings, owner)
    path = f"/api/mcp-handoff/{fid}"
    assert a.post(path).status_code == 404
    key = "test-" * 12
    settings.mcp_handoff_key = SecretStr(key)
    settings.mcp_handoff_origin = "https://testserver"
    auth = {"X-LinkDownloader-Bridge-Key": key}
    assert a.post(path).status_code == 403
    assert b.post(path, headers=auth).status_code == 404
    r = a.post(path, headers=auth)
    assert r.status_code == 200, r.text
    url = urlsplit(r.json()["url"]).path
    anon = TestClient(app, base_url="https://testserver")
    received = anon.get(url)
    assert received.status_code == 200
    assert received.content == b"fake mp4 bytes"
    head = anon.head(url)
    assert head.status_code == 200 and not head.content
    assert head.headers["content-length"] == "14"
    part = anon.get(url, headers={"Range": "bytes=0-3"})
    assert part.status_code == 206 and part.content == b"fake"
    assert received.headers["cache-control"] == "private, no-store"
    tampered = url[:-1] + ("0" if url[-1] != "0" else "1")
    for method in ("get", "head"):
        assert getattr(anon, method)(tampered).status_code == 404
    assert anon.post(path, headers=auth).status_code == 401
    del a.headers["X-CSRF-Token"]
    assert a.post(path, headers=auth).status_code == 403
    a.headers["X-CSRF-Token"] = a.get("/api/auth/me").json()["csrf_token"]
    import time
    expired = int(time.time()) - 1
    assert anon.get(f"{path}/{expired}/{_sign(key.encode(), fid, expired)}").status_code == 404
    assert anon.get(f"/api/media/{fid}/file").status_code == 401
    silent = _file(settings, owner, None)
    assert a.post(f"/api/mcp-handoff/{silent}", headers=auth).status_code == 409
