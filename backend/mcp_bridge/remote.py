"""Single-owner remote MCP; never expose the loopback listener directly."""
import hmac
import os
from starlette.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings

def protect(app, token):
    if len(token) < 43 or not token.isascii() or any(c.isspace() for c in token):
        raise RuntimeError("Configure a strong LINKDOWNLOADER_MCP_TOKEN")
    expected = ("Bearer " + token).encode("ascii")
    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = scope.get("headers", [])
            auth = [v for k,v in headers if k.lower() == b"authorization"]
            if len(auth) != 1 or not hmac.compare_digest(auth[0], expected):
                await JSONResponse({"error":"unauthorized"}, status_code=401,
                    headers={"WWW-Authenticate":"Bearer", "Cache-Control":"no-store"})(scope, receive, send)
                return
        await app(scope, receive, send)
    return guarded

def main():
    import uvicorn
    from .server import mcp
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["linkdownloader.org", "127.0.0.1:8011"],
        allowed_origins=["https://linkdownloader.org"])
    app = protect(mcp.streamable_http_app(), os.environ.get("LINKDOWNLOADER_MCP_TOKEN", ""))
    uvicorn.run(app, host="127.0.0.1", port=8011, proxy_headers=False, access_log=False)

if __name__ == "__main__":
    main()
