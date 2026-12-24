"""SQLite storage for the remote MCP server: accounts, sign-ins, quotas and batches.

Only SHA-256 hashes of tokens and codes are stored, and passphrases are stored as salted
scrypt hashes, so a leaked database file does not contain anything that can sign in.
It is a separate database from the website's.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, passphrase TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS clients(
  client_id TEXT PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL,
  created_at INTEGER NOT NULL, used_at INTEGER);
CREATE TABLE IF NOT EXISTS pending(
  id_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grants(
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  client_id TEXT NOT NULL, client_name TEXT, scopes TEXT NOT NULL, resource TEXT NOT NULL,
  created_at INTEGER NOT NULL, used_at INTEGER, revoked_at INTEGER);
CREATE TABLE IF NOT EXISTS codes(
  code_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL REFERENCES grants(id) ON DELETE CASCADE,
  params TEXT NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER);
CREATE TABLE IF NOT EXISTS tokens(
  token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL REFERENCES grants(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, expires_at INTEGER NOT NULL, rotated_at INTEGER);
CREATE INDEX IF NOT EXISTS tokens_grant ON tokens(grant_id);
CREATE TABLE IF NOT EXISTS usage(
  account_id TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL, n INTEGER NOT NULL,
  PRIMARY KEY(account_id, day, kind));
CREATE TABLE IF NOT EXISTS batches(
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL, created_at INTEGER NOT NULL,
  done INTEGER NOT NULL DEFAULT 0, items TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS throttle(
  key TEXT PRIMARY KEY, n INTEGER NOT NULL, resets_at INTEGER NOT NULL);
"""
_USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
_SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def new_passphrase() -> str:
    """About 120 bits, in groups that are bearable to type on a phone."""
    raw = base64.b32encode(secrets.token_bytes(15)).decode().lower()
    return "-".join(raw[i:i + 6] for i in range(0, 24, 6))


def hash_passphrase(passphrase: str) -> str:
    if len(passphrase) < 14:
        raise ValueError("Use a passphrase of at least 14 characters.")
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${hashlib.scrypt(passphrase.encode(), salt=salt, **_SCRYPT).hex()}"


def check_passphrase(passphrase: str, stored: str) -> bool:
    _, salt, want = stored.split("$")
    got = hashlib.scrypt(passphrase.encode()[:1024], salt=bytes.fromhex(salt), **_SCRYPT).hex()
    return hmac.compare_digest(got, want)


_DUMMY = hash_passphrase("no such account, same work")


class Store:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        os.chmod(path, 0o600)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON"):
            self._db.execute(f"PRAGMA {pragma}")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _one(self, sql: str, *args) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # ------------------------------------------------------------ accounts
    def create_account(self, username: str, passphrase: str) -> str:
        username = username.strip().lower()
        if not _USERNAME.fullmatch(username):
            raise ValueError("Usernames are 2-32 characters: letters, digits, dot, dash, underscore.")
        account_id = secrets.token_hex(16)
        with self._tx() as db:
            if db.execute("SELECT 1 FROM accounts WHERE username=?", (username,)).fetchone():
                raise ValueError(f"The account '{username}' already exists.")
            db.execute("INSERT INTO accounts(id,username,passphrase,created_at) VALUES(?,?,?,?)",
                       (account_id, username, hash_passphrase(passphrase), int(time.time())))
        return account_id

    def set_passphrase(self, username: str, passphrase: str) -> None:
        """Changing the passphrase also signs every connected app out."""
        account = self.account_by_name(username)
        with self._tx() as db:
            db.execute("UPDATE accounts SET passphrase=? WHERE id=?", (hash_passphrase(passphrase), account["id"]))
        self.revoke_account(account["id"])

    def set_active(self, username: str, active: bool) -> None:
        account = self.account_by_name(username)
        with self._tx() as db:
            db.execute("UPDATE accounts SET active=? WHERE id=?", (int(active), account["id"]))
        if not active:
            self.revoke_account(account["id"])

    def account_by_name(self, username: str) -> sqlite3.Row:
        row = self._one("SELECT * FROM accounts WHERE username=?", username.strip().lower())
        if row is None:
            raise ValueError(f"No account named '{username}'.")
        return row

    def accounts(self) -> list[sqlite3.Row]:
        return self._all("SELECT id,username,active,created_at FROM accounts ORDER BY username")

    def username(self, account_id: str) -> str | None:
        row = self._one("SELECT username FROM accounts WHERE id=?", account_id)
        return row["username"] if row else None

    def verify_login(self, username: str, passphrase: str) -> str | None:
        """Return the account id. Unknown names cost the same time as wrong passphrases."""
        row = self._one("SELECT * FROM accounts WHERE username=?", username.strip().lower()[:64])
        ok = check_passphrase(passphrase, row["passphrase"] if row else _DUMMY)
        return row["id"] if row and ok and row["active"] else None

    # ------------------------------------------------------------ throttling
    def hit(self, key: str, limit: int, window: int) -> int:
        """Count one event. Returns 0 while allowed, else the seconds to wait."""
        now = int(time.time())
        with self._tx() as db:
            row = db.execute("SELECT n,resets_at FROM throttle WHERE key=?", (key,)).fetchone()
            n, resets = (row["n"], row["resets_at"]) if row and row["resets_at"] > now else (0, now + window)
            if n >= limit:
                return max(1, resets - now)
            db.execute("INSERT OR REPLACE INTO throttle(key,n,resets_at) VALUES(?,?,?)", (key, n + 1, resets))
        return 0

    def forgive(self, key: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM throttle WHERE key=?", (key,))

    # ------------------------------------------------------------ OAuth clients
    def save_client(self, client_id: str, kind: str, data: str, max_clients: int = 500) -> None:
        with self._tx() as db:
            known = db.execute("SELECT 1 FROM clients WHERE client_id=?", (client_id,)).fetchone()
            if not known and db.execute("SELECT count(*) FROM clients").fetchone()[0] >= max_clients:
                raise OverflowError("Too many registered clients.")
            db.execute("INSERT INTO clients(client_id,kind,data,created_at) VALUES(?,?,?,?) "
                       "ON CONFLICT(client_id) DO UPDATE SET data=excluded.data,created_at=excluded.created_at",
                       (client_id, kind, data, int(time.time())))

    def client(self, client_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM clients WHERE client_id=?", client_id)

    # ------------------------------------------------------------ sign-in requests
    def create_pending(self, client_id: str, params: dict, ttl: int) -> str:
        request_id = new_secret()
        with self._tx() as db:
            db.execute("INSERT INTO pending VALUES(?,?,?,?)",
                       (digest(request_id), client_id, json.dumps(params), int(time.time()) + ttl))
        return request_id

    def pending(self, request_id: str) -> tuple[str, dict] | None:
        row = self._one("SELECT * FROM pending WHERE id_hash=? AND expires_at>?", digest(request_id), int(time.time()))
        return (row["client_id"], json.loads(row["params"])) if row else None

    def finish_pending(self, request_id: str) -> bool:
        """True exactly once, so one sign-in page can't issue two codes."""
        with self._tx() as db:
            return db.execute("DELETE FROM pending WHERE id_hash=?", (digest(request_id),)).rowcount == 1

    # ------------------------------------------------------------ grants, codes, tokens
    def create_code(self, account_id: str, client_id: str, client_name: str | None, scopes: list[str],
                    resource: str, params: dict, ttl: int) -> str:
        code, grant, now = new_secret(), secrets.token_hex(16), int(time.time())
        with self._tx() as db:
            db.execute("INSERT INTO grants(id,account_id,client_id,client_name,scopes,resource,created_at) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (grant, account_id, client_id, client_name, " ".join(scopes), resource, now))
            db.execute("INSERT INTO codes VALUES(?,?,?,?,NULL)", (digest(code), grant, json.dumps(params), now + ttl))
            db.execute("UPDATE clients SET used_at=? WHERE client_id=?", (now, client_id))
        return code

    def code(self, code: str) -> sqlite3.Row | None:
        return self._one("SELECT c.params,c.expires_at,c.used_at,g.* FROM codes c JOIN grants g ON g.id=c.grant_id "
                         "WHERE c.code_hash=?", digest(code))

    def use_code(self, code: str) -> str | None:
        """Mark a code used. A second use revokes everything the first one produced (OAuth 2.1)."""
        with self._tx() as db:
            row = db.execute("SELECT grant_id,used_at,expires_at FROM codes WHERE code_hash=?", (digest(code),)).fetchone()
            if row is None:
                return None
            if row["used_at"]:
                db.execute("UPDATE grants SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                           (int(time.time()), row["grant_id"]))
                return None
            if row["expires_at"] < time.time():
                return None
            db.execute("UPDATE codes SET used_at=? WHERE code_hash=?", (int(time.time()), digest(code)))
            return row["grant_id"]

    def issue_tokens(self, grant_id: str, access_ttl: int, refresh_ttl: int) -> tuple[str, str]:
        access, refresh, now = new_secret(), new_secret(), int(time.time())
        with self._tx() as db:
            db.execute("INSERT INTO tokens VALUES(?,?,'access',?,NULL)", (digest(access), grant_id, now + access_ttl))
            db.execute("INSERT INTO tokens VALUES(?,?,'refresh',?,NULL)", (digest(refresh), grant_id, now + refresh_ttl))
        return access, refresh

    def token(self, token: str, kind: str) -> sqlite3.Row | None:
        """A live token of a live grant of an active account, or None."""
        return self._one(
            "SELECT t.kind,t.expires_at,t.rotated_at,g.* FROM tokens t JOIN grants g ON g.id=t.grant_id "
            "JOIN accounts a ON a.id=g.account_id WHERE t.token_hash=? AND t.kind=? AND t.expires_at>? "
            "AND g.revoked_at IS NULL AND a.active=1", digest(token), kind, int(time.time()))

    def rotate_refresh(self, token: str, grace: int) -> bool:
        """Retire a refresh token. Reuse long after retirement means it was stolen: revoke the grant.
        A short grace period covers a client that retried because it never saw the response."""
        now = int(time.time())
        with self._tx() as db:
            row = db.execute("SELECT grant_id,rotated_at FROM tokens WHERE token_hash=? AND kind='refresh'",
                             (digest(token),)).fetchone()
            if row is None:
                return False
            if row["rotated_at"] is not None:
                if now - row["rotated_at"] <= grace:
                    return True
                db.execute("UPDATE grants SET revoked_at=? WHERE id=?", (now, row["grant_id"]))
                return False
            db.execute("UPDATE tokens SET rotated_at=? WHERE token_hash=?", (now, digest(token)))
            db.execute("UPDATE grants SET used_at=? WHERE id=?", (now, row["grant_id"]))
            db.execute("UPDATE clients SET used_at=? WHERE client_id=(SELECT client_id FROM grants WHERE id=?)",
                       (now, row["grant_id"]))
            return True

    def revoke_by_token(self, token: str) -> None:
        with self._tx() as db:
            db.execute("UPDATE grants SET revoked_at=? WHERE revoked_at IS NULL AND id IN "
                       "(SELECT grant_id FROM tokens WHERE token_hash=?)", (int(time.time()), digest(token)))

    def revoke_account(self, account_id: str) -> int:
        with self._tx() as db:
            return db.execute("UPDATE grants SET revoked_at=? WHERE account_id=? AND revoked_at IS NULL",
                              (int(time.time()), account_id)).rowcount

    def connections(self) -> list[sqlite3.Row]:
        return self._all("SELECT g.id,a.username,g.client_name,g.created_at,g.used_at FROM grants g "
                         "JOIN accounts a ON a.id=g.account_id WHERE g.revoked_at IS NULL AND EXISTS "
                         "(SELECT 1 FROM tokens t WHERE t.grant_id=g.id AND t.expires_at>?) ORDER BY g.created_at",
                         int(time.time()))

    # ------------------------------------------------------------ quotas
    def spend(self, account_id: str, kind: str, limit: int, n: int = 1) -> bool:
        """Take n from today's (UTC) allowance; False, and nothing taken, when it doesn't fit."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with self._tx() as db:
            row = db.execute("SELECT n FROM usage WHERE account_id=? AND day=? AND kind=?",
                             (account_id, day, kind)).fetchone()
            used = row["n"] if row else 0
            if used + n > limit:
                return False
            db.execute("INSERT OR REPLACE INTO usage VALUES(?,?,?,?)", (account_id, day, kind, used + n))
            return True

    def used_today(self, account_id: str, kind: str) -> int:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        row = self._one("SELECT n FROM usage WHERE account_id=? AND day=? AND kind=?", account_id, day, kind)
        return row["n"] if row else 0

    # ------------------------------------------------------------ batches
    def save_batch(self, batch_id: str, account_id: str, items: list[dict], done: bool = False) -> None:
        with self._tx() as db:
            db.execute("INSERT INTO batches VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                       "items=excluded.items,done=excluded.done",
                       (batch_id, account_id, int(time.time()), int(done), json.dumps(items)))

    def batch(self, batch_id: str, account_id: str) -> tuple[list[dict], bool] | None:
        row = self._one("SELECT * FROM batches WHERE id=? AND account_id=?", batch_id, account_id)
        return (json.loads(row["items"]), bool(row["done"])) if row else None

    def unfinished_batches(self) -> list[tuple[str, str, list[dict]]]:
        return [(r["id"], r["account_id"], json.loads(r["items"]))
                for r in self._all("SELECT * FROM batches WHERE done=0")]

    # ------------------------------------------------------------ housekeeping
    def cleanup(self) -> None:
        now = int(time.time())
        with self._tx() as db:
            db.execute("DELETE FROM pending WHERE expires_at<?", (now,))
            db.execute("DELETE FROM throttle WHERE resets_at<?", (now,))
            # Retired tokens are kept until they would have expired, so theft is still detected.
            db.execute("DELETE FROM tokens WHERE expires_at<?", (now,))
            db.execute("DELETE FROM grants WHERE created_at<? AND id NOT IN (SELECT grant_id FROM tokens)", (now - 3600,))
            # Clients that registered but nobody ever signed in with, and long-abandoned ones.
            db.execute("DELETE FROM clients WHERE (used_at IS NULL AND created_at<?) OR used_at<?",
                       (now - 86400, now - 180 * 86400))
            db.execute("DELETE FROM usage WHERE day<?", (time.strftime("%Y-%m-%d", time.gmtime(now - 35 * 86400)),))
            db.execute("DELETE FROM batches WHERE created_at<?", (now - 2 * 86400,))
