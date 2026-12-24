"""Opt-in, short-lived, file-scoped delivery to an authorized upload provider.

Everything here is off (404) until MCP_HANDOFF_KEY and MCP_HANDOFF_ORIGIN are set, and every
endpoint except the signed delivery link also needs the private bridge key."""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ..audit import audit
from ..config import get_settings
from ..db import get_db
from ..deps import api_error, current_user, rate_limited, require_csrf
from ..media.errors import MediaError
from ..media.storage import check_disk_capacity, resolve_stored
from ..limits import limits_for
from ..models import FileKind, JobKind, MediaFile, MediaJob, User
from ..serializers import job_out
from .media import _base_options, _check_pending, _enqueue

router = APIRouter(prefix="/api/mcp-handoff", tags=["mcp-handoff"],
                   dependencies=[Depends(rate_limited("mcp_handoff", "rate_limit_per_minute"))])
TTL_SECONDS = 600
_ID = re.compile(r"[0-9a-f]{32}")
_SIG = re.compile(r"[0-9a-f]{64}")
# The only file kinds that may leave through a signed link, with their exact MIME type.
_DELIVERABLE = {FileKind.VIDEO: "video/mp4", FileKind.PROCESSED: "video/mp4", FileKind.AUDIO: "audio/mp4"}


def _enabled() -> tuple[bytes, str]:
    s = get_settings()
    key = s.mcp_handoff_key.get_secret_value().encode()
    origin = s.mcp_handoff_origin.rstrip("/")
    p = urlsplit(origin)
    if (len(key) < 32 or p.scheme != "https" or not p.hostname
            or p.username or p.password or p.path or p.query or p.fragment):
        raise api_error(404, "handoff_disabled", "MCP handoff is disabled.")
    return key, origin


def _sign(key: bytes, file_id: str, expires: int) -> str:
    return hmac.new(key, f"linkdownloader:mp4:v1:{file_id}:{expires}".encode(),
                    hashlib.sha256).hexdigest()


def _media(db: Session, file_id: str, owner: int | None = None) -> MediaFile:
    if not _ID.fullmatch(file_id):
        raise api_error(404, "not_found", "File not found.")
    mf = db.get(MediaFile, file_id)
    if (mf is None or (owner is not None and mf.user_id != owner)
            or mf.mime_type != _DELIVERABLE.get(mf.kind, "")):
        raise api_error(404, "not_found", "File not found.")
    if not mf.available:
        raise api_error(410, "expired", "The file has expired.")
    if not mf.acodec:
        raise api_error(409, "no_audio", "The completed file has no audio track.")
    return mf


def _bridge(bridge_key: str = Header(default="", alias="X-LinkDownloader-Bridge-Key")) -> tuple[bytes, str]:
    """Only the private MCP bridge, which shares MCP_HANDOFF_KEY with this server, may continue."""
    key, origin = _enabled()
    if not hmac.compare_digest(bridge_key.encode(), key):
        raise api_error(403, "forbidden", "Private bridge authorization is required.")
    return key, origin


@router.get("/status")
def bridge_status(_user: User = Depends(current_user), _b=Depends(_bridge)):
    """Lets the bridge confirm that both sides hold the same key. Reveals nothing else."""
    return {"handoff": True, "audio": True, "ttl_seconds": TTL_SECONDS}


@router.post("/{file_id}/audio", status_code=202)
def extract_audio(file_id: str, request: Request, user: User = Depends(current_user),
                  _csrf=Depends(require_csrf), _b=Depends(_bridge), db: Session = Depends(get_db)):
    """Queue an audio-only (M4A) copy of a video this identity already downloaded."""
    mf = _media(db, file_id, user.id)
    if mf.kind == FileKind.AUDIO:
        raise api_error(400, "invalid_file", "This file is already audio only.")
    limits = limits_for(user.role)
    _check_pending(db, user, limits)
    try:
        check_disk_capacity()
    except MediaError as exc:
        raise api_error(507, exc.code, exc.message) from None
    source_job = db.get(MediaJob, mf.job_id) if mf.job_id else None
    job = MediaJob(user_id=user.id, kind=JobKind.AUDIO, input_file_id=mf.id, options=_base_options(limits),
                   parent_job_id=source_job.id if source_job else None,
                   source_url=source_job.source_url if source_job else None,
                   platform=source_job.platform if source_job else None, stage="Waiting in queue")
    db.add(job)
    db.commit()
    _enqueue(request, db, job, get_settings().process_timeout_seconds, limits.priority)
    audit(db, request, "mcp_audio", user_id=user.id, target_type="job", target_id=job.id, input=mf.id)
    return job_out(job)


@router.post("/{file_id}")
def issue(file_id: str, request: Request, user: User = Depends(current_user),
          _csrf=Depends(require_csrf), db: Session = Depends(get_db),
          bridge: tuple[bytes, str] = Depends(_bridge)):
    key, origin = bridge
    mf = _media(db, file_id, user.id)
    now = int(time.time())
    expires = min(now + TTL_SECONDS, int(mf.expires_at.timestamp())) if mf.expires_at else now + TTL_SECONDS
    if expires <= now:
        raise api_error(410, "expired", "The file has expired.")
    sig = _sign(key, file_id, expires)
    audit(db, request, "mcp_handoff_issued", user_id=user.id, target_type="file", target_id=file_id)
    return {"url": f"{origin}/api/mcp-handoff/{file_id}/{expires}/{sig}",
            "expires_at_unix": expires, "size_bytes": mf.size_bytes,
            "filename": mf.filename, "mime_type": mf.mime_type, "has_audio": True}


@router.get("/{file_id}/{expires}/{signature}")
@router.head("/{file_id}/{expires}/{signature}")
def deliver(file_id: str, expires: int, signature: str, db: Session = Depends(get_db)):
    key, _origin = _enabled()
    now = int(time.time())
    if (not _ID.fullmatch(file_id) or not _SIG.fullmatch(signature)
            or expires <= now or expires > now + TTL_SECONDS
            or not hmac.compare_digest(signature, _sign(key, file_id, expires))):
        raise api_error(404, "not_found", "File not found or handoff expired.")
    mf = _media(db, file_id)
    try:
        path = resolve_stored(get_settings().media_dir, mf.path)
    except MediaError:
        raise api_error(404, "not_found", "File not found.") from None
    if not path.is_file():
        raise api_error(410, "expired", "The file is no longer on the server.")
    return FileResponse(path, media_type=mf.mime_type, filename=mf.filename,
                        headers={"Cache-Control": "private, no-store",
                                 "Referrer-Policy": "no-referrer",
                                 "X-Content-Type-Options": "nosniff"})
