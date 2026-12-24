"""The local stdio server still works for the clients that launch it themselves."""
import asyncio
import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

BACKEND = Path(__file__).resolve().parents[1]
SIX = {"health", "analyze_video", "job_status", "download_video", "media_info", "create_upload_handoff"}


def test_stdio_server_lists_tools_and_fails_cleanly(tmp_path):
    async def go():
        server = StdioServerParameters(command=sys.executable, args=["-m", "mcp_bridge.server"], cwd=str(BACKEND), env={
            "PATH": os.environ["PATH"], "LINKDOWNLOADER_LOOPBACK": "http://127.0.0.1:9",
            "LINKDOWNLOADER_SESSION_FILE": str(tmp_path / "state" / "session")})
        async with Client(server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert SIX <= names and "batch_download" not in names  # batches need the always-on server
            r = await c.call_tool("health", {})
            assert r.is_error and "backend_unavailable" in r.content[0].text
            r = await c.call_tool("download_video", {"analysis_job_id": "0" * 32})
            assert r.is_error and "authorization_required" in r.content[0].text
    asyncio.run(asyncio.wait_for(go(), 60))
