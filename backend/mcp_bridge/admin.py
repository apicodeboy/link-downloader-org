"""Manage who can connect to the remote MCP server. Run it on the server as the service user.

    python -m mcp_bridge.admin add webby          create an account, print its passphrase once
    python -m mcp_bridge.admin passphrase webby   new passphrase; signs every app out
    python -m mcp_bridge.admin sign-out webby     disconnect every app
    python -m mcp_bridge.admin disable webby      block the account (enable undoes it)
    python -m mcp_bridge.admin list               accounts and connected apps
"""
from __future__ import annotations

import argparse
import sys
import time

from .remote import Config
from .store import Store, new_passphrase


def _when(ts: int | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "never"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mcp_bridge.admin", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["add", "passphrase", "sign-out", "disable", "enable", "list"])
    ap.add_argument("name", nargs="?")
    ap.add_argument("--stdin", action="store_true", help="read your own passphrase from standard input")
    a = ap.parse_args(argv)
    if a.command != "list" and not a.name:
        ap.error("an account name is required")
    store = Store(Config.from_env().state_dir / "mcp.db")
    try:
        if a.command in ("add", "passphrase"):
            secret = sys.stdin.readline().rstrip("\n") if a.stdin else new_passphrase()
            (store.create_account if a.command == "add" else store.set_passphrase)(a.name, secret)
            print(f"Account:    {a.name.strip().lower()}")
            if not a.stdin:
                print(f"Passphrase: {secret}\nSave it in your password manager now. It can't be shown again.")
        elif a.command == "sign-out":
            print(f"Disconnected {store.revoke_account(store.account_by_name(a.name)['id'])} app(s).")
        elif a.command in ("disable", "enable"):
            store.set_active(a.name, a.command == "enable")
            print(f"{a.name}: {a.command}d")
        else:
            for r in store.accounts():
                print(f"{r['username']:<20} {'active' if r['active'] else 'DISABLED'}  created {_when(r['created_at'])}")
            for r in store.connections():
                print(f"  {r['username']} -> {r['client_name']}  connected {_when(r['created_at'])}, "
                      f"last renewed {_when(r['used_at'])}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
