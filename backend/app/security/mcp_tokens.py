"""Access tokens for the MCP server (docs/CLAUDE_MCP.md), and the signed links it hands out.

Like sessions, only the SHA-256 of a token is stored. That hash also keys the signatures
on file links, so revoking a token stops its links working too.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import McpToken, User, utcnow

PREFIX = "vdmcp_"
LINK_TTL_SECONDS = 6 * 3600  # for files that never expire


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _usable(row: McpToken | None) -> bool:
    # Checked on every use: a demoted or disabled account loses access immediately.
    return row is not None and row.user.is_active and row.user.role == "admin"


def create_token(db: Session, user: User, name: str) -> tuple[str, McpToken]:
    token = PREFIX + secrets.token_urlsafe(32)
    row = McpToken(user_id=user.id, name=name[:100], token_hash=_hash(token))
    db.add(row)
    db.commit()
    return token, row


def load_token(db: Session, token: str) -> McpToken | None:
    if not token.startswith(PREFIX) or len(token) > 128:
        return None
    row = db.scalar(select(McpToken).where(McpToken.token_hash == _hash(token)))
    if not _usable(row):
        return None
    now = utcnow()
    if row.last_used_at is None or (now - row.last_used_at).total_seconds() > 60:
        row.last_used_at = now
        db.commit()
    return row


def revoke_tokens_for_user(db: Session, user_id: int) -> None:
    db.execute(delete(McpToken).where(McpToken.user_id == user_id))
    db.commit()


def _signature(row: McpToken, file_id: str, expires: int) -> str:
    return hmac.new(row.token_hash.encode(), f"{file_id}.{row.id}.{expires}".encode(), hashlib.sha256).hexdigest()


def sign_file(row: McpToken, file_id: str, expires_at: datetime | None = None) -> str:
    """Link credential for one file: "<token id>.<unix expiry>.<signature>".

    It lasts as long as the file, so a scheduling service can still fetch the video later.
    """
    expires = int(expires_at.timestamp() if expires_at else time.time() + LINK_TTL_SECONDS)
    return f"{row.id}.{expires}.{_signature(row, file_id, expires)}"


def verify_file(db: Session, file_id: str, signed: str) -> User | None:
    """The user a signed link acts for, or None if it is forged, expired or revoked."""
    parts = signed.split(".")
    if len(parts) != 3 or not all(p.isascii() and p.isdigit() and len(p) <= 12 for p in parts[:2]):
        return None
    row, expires = db.get(McpToken, int(parts[0])), int(parts[1])
    if not _usable(row) or expires < time.time():
        return None
    if not hmac.compare_digest(parts[2].encode(), _signature(row, file_id, expires).encode()):
        return None
    return row.user
