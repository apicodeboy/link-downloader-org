"""The command the owner runs on the server."""
import re

import pytest

from mcp_bridge import admin, oauth
from mcp_bridge.store import Store


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MCP_STATE_DIR", str(tmp_path / "mcp"))

    def call(*args):
        code = admin.main(list(args))
        out = capsys.readouterr()
        return code, out.out + out.err
    return call


def test_account_lifecycle(cli, tmp_path):
    code, out = cli("add", "Webby")
    first = re.search(r"Passphrase: ([a-z2-7]{6}(?:-[a-z2-7]{6}){3})\n", out)[1]
    assert code == 0 and "Account:    webby" in out
    assert cli("add", "webby")[0] == 1 and cli("add", "../x")[0] == 1 and cli("sign-out", "nobody")[0] == 1
    second = re.search(r"Passphrase: (\S+)", cli("passphrase", "webby")[1])[1]
    store = Store(tmp_path / "mcp" / "mcp.db")
    assert store.verify_login("webby", first) is None and store.verify_login("WEBBY ", second)
    cli("disable", "webby")
    assert store.verify_login("webby", second) is None and "DISABLED" in cli("list")[1]
    cli("enable", "webby")
    assert store.verify_login("webby", second)
    store.close()


def test_own_passphrase_must_be_long(cli, monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("too short\n"))
    code, out = cli("add", "webby", "--stdin")
    assert code == 1 and "at least 14" in out


def test_check_apps(cli, monkeypatch):
    async def reads(self, url):
        assert url == "https://claude.ai/oauth/mcp-oauth-client-metadata"
        return oauth.Client(client_id=url, redirect_uris=["https://claude.ai/api/mcp/auth_callback"])

    async def blocked(self, url):
        raise ValueError("HTTP 403")
    monkeypatch.setattr(oauth.Provider, "_fetch_cimd", blocked)
    assert cli("check-apps")[0] == 3
    monkeypatch.setattr(oauth.Provider, "_fetch_cimd", reads)
    assert cli("check-apps")[0] == 0
    monkeypatch.setattr(oauth.Provider, "_fetch_cimd", blocked)
    assert cli("check-apps")[0] == 0  # remembered
