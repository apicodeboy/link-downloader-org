"""Session-preserving, least-privilege client for the existing loopback FastAPI API."""
from __future__ import annotations

import fcntl
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}")


class BridgeError(RuntimeError):
    pass


def file_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise BridgeError("Invalid job or media ID.")
    return value


class Client:
    def __init__(self, base: str, state: Path, cookie_name: str = "vd_session"):
        p = urlsplit(base)
        if (p.scheme != "http" or p.hostname not in {"127.0.0.1", "::1"}
                or not p.port or p.path not in ("", "/") or p.username
                or p.password or p.query or p.fragment):
            raise BridgeError("The backend must be a fixed loopback HTTP address.")
        self.base = base.rstrip("/")
        self.state = state
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cookie_name):
            raise BridgeError("Invalid session cookie name.")
        self.cookie_name = cookie_name

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        try:
            obj = response.json()
        except ValueError:
            raise BridgeError(f"Backend returned HTTP {response.status_code} without JSON.") from None
        if not isinstance(obj, dict):
            raise BridgeError("Unexpected backend response.")
        if response.is_error or response.is_redirect:
            detail = obj.get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            message = detail.get("message") if isinstance(detail, dict) else None
            raise BridgeError(f"HTTP {response.status_code}: {code or 'backend_error'}: {message or 'Request failed'}")
        return obj

    def health(self) -> dict:
        with httpx.Client(base_url=self.base, trust_env=False, follow_redirects=False, timeout=15) as h:
            return self._json(h.get("/api/health"))

    def request(self, method: str, path: str, body: dict | None = None,
                bridge_key: str | None = None) -> dict:
        # All callers use fixed internal routes, never an arbitrary destination.
        if not path.startswith("/api/") or path.startswith("//") or "?" in path or "#" in path:
            raise BridgeError("Invalid backend route.")
        self.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.state, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as store:
            os.fchmod(store.fileno(), 0o600)
            fcntl.flock(store, fcntl.LOCK_EX)
            raw = store.read(4096).strip()
            if raw and not _TOKEN.fullmatch(raw):
                raise BridgeError("Invalid stored session. Reset the state file locally.")
            headers = {"Cookie": f"{self.cookie_name}={raw}"} if raw else {}
            with httpx.Client(base_url=self.base, trust_env=False, follow_redirects=False, timeout=20) as h:
                auth = h.get("/api/auth/me", headers=headers)
                identity = self._json(auth)
                # Never use an administrator browser session or password.
                if identity.get("user", {}).get("role") != "guest":
                    raise BridgeError("The bridge requires its own guest identity.")
                fresh = auth.cookies.get(self.cookie_name) or raw
                if not fresh or not _TOKEN.fullmatch(fresh):
                    raise BridgeError("Backend did not return a usable guest session.")
                store.seek(0)
                store.write(fresh)
                store.truncate()
                store.flush()
                os.fsync(store.fileno())
                csrf = identity.get("csrf_token")
                if not isinstance(csrf, str) or not csrf:
                    raise BridgeError("Backend did not return a CSRF token.")
                headers = {"Cookie": f"{self.cookie_name}={fresh}", "X-CSRF-Token": csrf}
                if bridge_key:
                    headers["X-LinkDownloader-Bridge-Key"] = bridge_key
                return self._json(h.request(method, path, headers=headers, json=body))
