"""Private MCP stdio server; run locally or through a private Secure MCP Tunnel, never publicly.

The remote server that Claude and ChatGPT connect to over HTTPS is `mcp_bridge.remote`.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from . import __version__
from .client import Backend
from .tools import INSTRUCTIONS, Caller, register

logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs request addresses, which contain job and file IDs
mcp = MCPServer("LinkDownloader Private Bridge", version=__version__, instructions=INSTRUCTIONS)
_backend = Backend(os.environ.get("LINKDOWNLOADER_LOOPBACK", "http://127.0.0.1:8010"),
                   Path(os.environ.get("LINKDOWNLOADER_SESSION_FILE", "/var/lib/linkdownloader-mcp/session")),
                   os.environ.get("SESSION_COOKIE_NAME", "vd_session"), os.environ.get("MCP_HANDOFF_KEY", ""))


async def _caller() -> Caller:
    return Caller(_backend)


register(mcp, _caller)

if __name__ == "__main__":
    mcp.run(transport="stdio")
