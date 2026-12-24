"""Sign-in: what Claude and ChatGPT rely on, and what an attacker must not be able to do."""
import json
import stat
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests_mcp.conftest import CLAUDE, PASS, URL, App, run


def query(response):
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def test_discovery_chain_matches_what_claude_requires(world):
    async def go():
        async with world() as app:
            r = await app.rpc("initialize", token="")
            assert r.status_code == 401
            challenge = r.headers["www-authenticate"]
            assert f'resource_metadata="{URL}/.well-known/oauth-protected-resource/mcp"' in challenge
            assert 'scope="media"' in challenge
            for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
                doc = (await app.http.get(path)).json()
                assert doc["resource"] == f"{URL}/mcp"  # exactly as typed into Claude
                assert doc["authorization_servers"] == [URL]  # exactly the issuer below, no trailing slash
            meta = (await app.http.get("/.well-known/oauth-authorization-server")).json()
            assert meta["issuer"] == URL
            assert meta["code_challenge_methods_supported"] == ["S256"]
            assert meta["token_endpoint_auth_methods_supported"] == ["none"]
            assert meta["client_id_metadata_document_supported"] is True
            assert meta["authorization_response_iss_parameter_supported"] is True
            for k in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
                assert meta[k].startswith(f"{URL}/mcp/oauth/")
    run(go())


def test_full_sign_in_then_mcp_works(world):
    async def go():
        async with world() as app:
            await app.connect()
            r = await app.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                             "clientInfo": {"name": "t", "version": "1"}})
            assert r.status_code == 200 and r.json()["result"]["protocolVersion"] == "2025-11-25"
            assert r.json()["result"]["serverInfo"]["name"] == "LinkDownloader"
    run(go())


@pytest.mark.parametrize("header", [None, "Bearer wrong", "Bearer ", "Basic d2ViYnk6eA==", "bearer x y"])
def test_missing_or_invalid_credentials_get_401(world, header):
    async def go():
        async with world() as app:
            for method in ("initialize", "tools/list", "tools/call"):
                r = await app.rpc(method, token="", headers={"Authorization": header} if header else {})
                assert r.status_code == 401 and "www-authenticate" in r.headers
    run(go())


def test_tokens_in_the_address_are_ignored(world):
    async def go():
        async with world() as app:
            await app.connect()
            r = await app.http.post(f"/mcp?access_token={app.access}", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code == 401
    run(go())


def test_unknown_callback_addresses_cannot_register(world):
    async def go():
        async with world() as app:
            for bad in ("https://evil.example/cb", "https://claude.ai.evil.example/api/mcp/auth_callback",
                        "https://claude.ai/api/mcp/auth_callback/../../x", "https://claude.ai/other",
                        "http://claude.ai/api/mcp/auth_callback", "http://localhost:3000/callback", "claude://cb"):
                r = await App(app.service, app.http, bad).register()
                assert r.status_code == 400, bad
            assert (await app.register(redirect_uris=[CLAUDE, "https://evil.example/cb"])).status_code == 400
            for good in ("https://chatgpt.com/connector/oauth/abc_123-X", "https://chatgpt.com/connector_platform_oauth_redirect"):
                assert (await App(app.service, app.http, good).register()).status_code == 201
    run(go())


def test_registration_never_hands_out_a_secret(world):
    async def go():
        async with world() as app:
            r = await app.register(token_endpoint_auth_method="client_secret_post", scope="media openid everything")
            assert r.status_code == 201
            assert r.json()["token_endpoint_auth_method"] == "none" and not r.json().get("client_secret")
            assert r.json()["scope"] == "media"
    run(go())


def test_authorize_refuses_bad_requests(world):
    async def go():
        async with world() as app:
            await app.register()
            # Wrong callback or unknown app: a page here, never a redirect.
            for bad in ({"redirect_uri": "https://evil.example/cb"}, {"client_id": "nope"}):
                r = await app.http.get(app.authorize_url(**bad))
                assert r.status_code == 400 and "location" not in r.headers
            # Everything else goes back to the app as an error, naming this server (RFC 9207).
            for bad, error in (({"code_challenge": None}, "invalid_request"), ({"code_challenge": "short"}, "invalid_request"),
                               ({"code_challenge_method": "plain"}, "invalid_request"),
                               ({"response_type": "token"}, "unsupported_response_type"),
                               ({"resource": "https://other.example/mcp"}, "invalid_target"),
                               ({"resource": f"{URL}/mcp?x=1"}, "invalid_target")):
                r = await app.http.get(app.authorize_url(**bad))
                assert r.status_code == 302 and r.headers["location"].startswith(CLAUDE + "?"), bad
                assert query(r)["error"] == error and query(r)["iss"] == URL and query(r)["state"] == app.state
    run(go())


def test_signin_page_is_locked_down(world):
    async def go():
        async with world() as app:
            await app.register(client_name="<script>alert(1)</script>")
            page, _ = await app.open_signin()
            assert "<script" not in page.text and "Connect Claude to LinkDownloader?" in page.text
            csp = page.headers["content-security-policy"]
            assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
            assert "form-action 'self' https://claude.ai" in csp
            assert page.headers["cache-control"] == "no-store"
            cookie = page.headers["set-cookie"].lower()
            assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
    run(go())


def test_signin_needs_the_same_browser_and_the_right_passphrase(world):
    async def go():
        async with world() as app:
            await app.register()
            _, fields = await app.open_signin()
            assert (await app.approve({**fields, "csrf": "x"})).status_code == 403
            assert (await app.approve(fields, Origin="https://evil.example")).status_code == 403
            app.http.cookies.clear()
            assert (await app.approve(fields)).status_code == 403  # another browser
            app.http.cookies.clear()
            _, fields = await app.open_signin()
            assert (await app.approve(fields, passphrase="wrong wrong wrong")).status_code == 401
            assert (await app.approve(fields, username="nobody")).status_code == 401
            assert (await app.approve(fields)).status_code == 303
            assert (await app.approve(fields)).status_code == 400  # a page works once
    run(go())


def test_guessing_is_throttled(world):
    async def go():
        async with world() as app:
            await app.register()
            codes = []
            for _ in range(7):
                _, fields = await app.open_signin()
                codes.append((await app.approve(fields, passphrase="wrong wrong wrong")).status_code)
            assert codes == [401] * 5 + [429] * 2
            _, fields = await app.open_signin()
            assert (await app.approve(fields)).status_code == 429  # even the right one now has to wait
    run(go())


def test_declining_returns_an_error_and_no_code(world):
    async def go():
        async with world() as app:
            await app.register()
            _, fields = await app.open_signin()
            q = query(await app.approve(fields, action="deny"))
            assert q["error"] == "access_denied" and "code" not in q and q["iss"] == URL
    run(go())


def test_codes_are_bound_and_single_use(world):
    async def go():
        async with world() as app:
            await app.register()

            async def code():
                _, fields = await app.open_signin()
                return query(await app.approve(fields))["code"]

            c = await code()
            assert (await app.exchange(c, code_verifier="A" * 43)).json()["error"] == "invalid_grant"
            other = App(app.service, app.http)
            await other.register()
            assert (await app.exchange(c, client_id=other.client_id)).json()["error"] == "invalid_grant"
            assert (await app.exchange(c, redirect_uri="https://claude.com/api/mcp/auth_callback")).status_code == 400
            first = await app.exchange(c)
            assert first.status_code == 200
            app.access = first.json()["access_token"]
            assert (await app.rpc("tools/list")).status_code == 200
            assert (await app.exchange(c)).json()["error"] == "invalid_grant"
            assert (await app.rpc("tools/list")).status_code == 401  # replay cancels the whole connection
    run(go())


def test_expired_code_and_token(world):
    async def go():
        async with world() as app:
            await app.connect()
            db = app.service.store._db
            db.execute("UPDATE tokens SET expires_at=? WHERE kind='access'", (int(time.time()) - 1,))
            r = await app.rpc("tools/list")
            assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
            r = await app.renew()  # what Claude does next
            assert r.status_code == 200
            app.access = r.json()["access_token"]
            assert (await app.rpc("tools/list")).status_code == 200
            _, fields = await app.open_signin()
            code = query(await app.approve(fields))["code"]
            db.execute("UPDATE codes SET expires_at=? WHERE used_at IS NULL", (int(time.time()) - 1,))
            assert (await app.exchange(code)).json()["error"] == "invalid_grant"
    run(go())


def test_refresh_rotates_and_detects_theft(world):
    async def go():
        async with world() as app:
            await app.connect()
            old = app.refresh
            r = await app.renew()
            new = r.json()
            assert r.status_code == 200 and new["refresh_token"] != old
            assert (await app.renew(old)).status_code == 200  # a retry within a minute is fine
            app.service.store._db.execute("UPDATE tokens SET rotated_at=rotated_at-3600 WHERE rotated_at IS NOT NULL")
            assert (await app.renew(old)).json()["error"] == "invalid_grant"
            app.access = new["access_token"]
            assert (await app.rpc("tools/list")).status_code == 401  # the stolen connection is dead
            assert (await app.renew(new["refresh_token"])).json()["error"] == "invalid_grant"
            assert (await app.renew("made-up")).json()["error"] == "invalid_grant"
    run(go())


def test_revocation_by_app_and_by_owner(world):
    async def go():
        async with world() as app:
            await app.connect()
            r = await app.http.post("/mcp/oauth/revoke", data={"token": app.refresh, "client_id": app.client_id})
            assert r.status_code == 200
            assert (await app.rpc("tools/list")).status_code == 401
            store = app.service.store
            for stop in (lambda: store.set_passphrase("webby", PASS), lambda: store.set_active("webby", False)):
                app.client_id = None
                await app.connect()
                stop()
                assert (await app.rpc("tools/list")).status_code == 401
                assert (await app.renew()).json()["error"] == "invalid_grant"
            _, fields = await app.open_signin()
            assert (await app.approve(fields)).status_code == 401  # disabled accounts can't sign in
    run(go())


def test_token_for_another_server_is_refused(world):
    async def go():
        async with world() as app:
            await app.connect()
            app.service.store._db.execute("UPDATE grants SET resource='https://other.example/mcp'")
            assert (await app.rpc("tools/list")).status_code == 401
    run(go())


def test_connection_survives_a_restart(world):
    async def go():
        async with world() as app:
            await app.connect()
        async with world() as again:
            again.access, again.refresh, again.client_id = app.access, app.refresh, app.client_id
            assert (await again.rpc("tools/list")).status_code == 200
            assert (await again.renew()).status_code == 200
    run(go())


def test_nothing_usable_is_stored(world, tmp_path):
    async def go():
        async with world() as app:
            await app.connect()
            files = [p for p in (tmp_path / "mcp").rglob("*") if p.is_file()]
            blob = b"".join(p.read_bytes() for p in files)
            for secret in (app.access, app.refresh, PASS, app.verifier):
                assert secret.encode() not in blob
            assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files if p.name == "mcp.db")
            assert stat.S_IMODE((tmp_path / "mcp").stat().st_mode) == 0o700
    run(go())


# ---------------------------------------------------------------- client ID metadata documents
DOC = "https://claude.ai/oauth/mcp-client.json"


def cimd(doc=None, status=200, seen=None, raw=None):
    def handler(request):
        if seen is not None:
            seen.append(str(request.url))
        if status in (301, 302):
            return httpx.Response(status, headers={"Location": "http://169.254.169.254/latest/meta-data"})
        body = raw if raw is not None else json.dumps(doc or {
            "client_id": DOC, "client_name": "Claude", "redirect_uris": [CLAUDE], "token_endpoint_auth_method": "none"})
        return httpx.Response(status, content=body)
    return httpx.MockTransport(handler)


def test_cimd_sign_in(world):
    async def go():
        seen = []
        async with world(cimd_transport=cimd(seen=seen)) as app:
            app.client_id = DOC
            for _ in range(2):
                _, fields = await app.open_signin()
                r = await app.exchange(query(await app.approve(fields))["code"])
                assert r.status_code == 200, r.text
            app.access = r.json()["access_token"]
            assert (await app.rpc("tools/list")).status_code == 200
            assert seen == [DOC]  # fetched once, then remembered
    run(go())


def test_cimd_only_ever_contacts_known_hosts(world):
    async def go():
        seen = []
        async with world(cimd_transport=cimd(seen=seen)) as app:
            for bad in ("https://evil.example/c.json", "http://claude.ai/c.json", "https://claude.ai:8443/c.json",
                        "https://claude.ai@evil.example/c.json", "https://169.254.169.254/latest/meta-data",
                        "https://127.0.0.1/c.json", "https://claude.ai.evil.example/c.json", "https://claude.ai/",
                        "https://claude.ai/a/../b", "https://claude.ai/c.json?next=x", "https://claude.ai/c.json#x"):
                r = await app.http.get(app.authorize_url(client_id=bad))
                assert r.status_code == 400, bad
            assert seen == []
    run(go())


@pytest.mark.parametrize("transport", [
    cimd(status=302), cimd(status=500), cimd(raw="not json"), cimd(raw="[" + "1," * 60000 + "1]"),
    cimd({"client_id": "https://claude.ai/other.json", "redirect_uris": [CLAUDE]}),
    cimd({"client_id": DOC, "redirect_uris": ["https://evil.example/cb"]})])
def test_cimd_rejects_untrustworthy_documents(world, transport):
    async def go():
        async with world(cimd_transport=transport) as app:
            assert (await app.http.get(app.authorize_url(client_id=DOC))).status_code == 400
    run(go())


def test_loopback_apps_are_off_unless_enabled(world):
    async def go():
        async with world(allow_loopback_apps=True) as app:
            app.redirect = "http://localhost:3118/callback"
            assert (await app.register(redirect_uris=["http://localhost/callback"])).status_code == 201
            page, _ = await app.open_signin()  # any port, same path
            assert "An app on your own device" in page.text
            r = await app.http.get(app.authorize_url(redirect_uri="http://localhost:3118/elsewhere"))
            assert r.status_code == 400
    run(go())
