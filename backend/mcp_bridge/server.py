"""Private MCP stdio server; run through a private Secure MCP Tunnel, never publicly."""
from __future__ import annotations

import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .client import BridgeError, Client, file_id

mcp = FastMCP("LinkDownloader Private Bridge")
client = Client(os.environ.get("LINKDOWNLOADER_LOOPBACK", "http://127.0.0.1:8010"),
                Path(os.environ.get("LINKDOWNLOADER_SESSION_FILE",
                                    "/var/lib/linkdownloader-mcp/session")),
                os.environ.get("SESSION_COOKIE_NAME", "vd_session"))


def _require_rights(authorized: bool) -> None:
    if not authorized:
        raise BridgeError("Only proceed for content you own or are authorized to download and reuse.")


@mcp.tool()
def health() -> dict:
    """Read-only backend health check; does not create a guest or download anything."""
    return client.health()


@mcp.tool()
def analyze_video(url: str, authorized: bool = False) -> dict:
    """Queue metadata analysis of an authorized public video. Do not assume audio, date or rights."""
    _require_rights(authorized)
    return client.request("POST", "/api/media/analyze", {"url": url})


@mcp.tool()
def job_status(job_id: str) -> dict:
    """Poll an existing job once. Completed does not mean a post was published."""
    return client.request("GET", f"/api/jobs/{file_id(job_id)}")


@mcp.tool()
def download_video(analysis_job_id: str, format_id: str = "best",
                   authorized: bool = False) -> dict:
    """Queue an MP4 download from a completed analysis; retain the returned job ID."""
    _require_rights(authorized)
    return client.request("POST", "/api/media/download",
                          {"analysis_job_id": file_id(analysis_job_id), "format_id": format_id})


@mcp.tool()
def media_info(media_file_id: str) -> dict:
    """Read final media metadata, including the actual audio-track flag, size and expiration."""
    return client.request("GET", f"/api/media/{file_id(media_file_id)}")


@mcp.tool()
def create_upload_handoff(media_file_id: str, authorized: bool = False) -> dict:
    """Create a short-lived, file-only MP4 URL for an authorized upload provider. Do not display or log the URL."""
    _require_rights(authorized)
    key = os.environ.get("MCP_HANDOFF_KEY", "")
    if len(key.encode()) < 32:
        raise BridgeError("The optional upload handoff is not configured.")
    return client.request("POST", f"/api/mcp-handoff/{file_id(media_file_id)}",
                          bridge_key=key)


if __name__ == "__main__":
    mcp.run(transport="stdio")
