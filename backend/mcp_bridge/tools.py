"""The MCP tools, shared by the remote (HTTP) server and the local (stdio) server.

Rules the tools keep:
* Every tool that fetches or hands over media needs `authorized=true`.
* A post's web page address is always called `source_page_url`. Only `create_upload_handoff`
  returns an address that serves the actual media file.
* Fields the platform didn't provide are null. Nothing is guessed.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

from .client import Backend, BridgeError, file_id

log = logging.getLogger("linkdownloader.mcp.tools")

MAX_WAIT = 45
CALL_TIMEOUT = 110  # below the 120 s that Nginx waits
POLL_FIRST, POLL_MAX = 1.0, 5.0  # the backend allows 60 calls a minute, so polling slows down
Authorized = Annotated[bool, Field(description="Set true only when the user owns this content or has permission to "
                                               "download and reuse it. Ask if you don't know.")]
Wait = Annotated[int, Field(ge=0, le=MAX_WAIT, description="Seconds to wait for the result before returning. If it isn't "
                                                          "ready, call job_status with the returned job_id.")]
VideoUrl = Annotated[str, Field(min_length=1, max_length=2048, description="Link to one public post or video.")]
Id = Annotated[str, Field(description="32-character ID returned by an earlier call.")]
INSTRUCTIONS = """LinkDownloader saves public videos the user owns or may reuse as MP4 files.
Typical flow: download_video(url=..., authorized=true). If it returns status queued or downloading, call \
job_status(job_id, wait_seconds=45) until it is completed. Then create_upload_handoff(media_file_id, authorized=true) \
gives a direct file link that expires in about 10 minutes, for the user to open or for an uploader such as Metricool to fetch.
source_page_url is the original post's web page, never the video file. Check has_audio before publishing.
Files are deleted automatically at expires_at. Nothing here publishes to social media."""


class Creator(BaseModel):
    name: str | None = None
    handle: str | None = None
    url: str | None = None


class FormatOption(BaseModel):
    format_id: str
    label: str | None = None
    height: int | None = None
    has_audio: bool | None = None
    approx_size_bytes: int | None = None


class Analysis(BaseModel):
    """What the platform says about a post. No file has been downloaded yet."""
    job_id: str
    status: str
    kind: Literal["analyze"] = "analyze"
    stage: str | None = None
    platform: str | None = None
    title: str | None = None
    caption: str | None = Field(None, description="The creator's own text, unchanged. Null if the platform gave none.")
    hashtags: list[str] = []
    creator: Creator | None = None
    published_at: str | None = Field(None, description="Original publication date (UTC), if the platform gave one.")
    duration_seconds: float | None = None
    source_page_url: str | None = Field(None, description="The post's web page. Not a media file.")
    too_long: bool | None = None
    formats: list[FormatOption] = []
    error: str | None = None
    next_step: str | None = None


class Media(BaseModel):
    """A download job and, once completed, the file it produced."""
    job_id: str | None = None
    status: str
    kind: str = "download"
    progress: float | None = None
    stage: str | None = None
    queue_position: int | None = None
    analysis_job_id: str | None = None
    media_file_id: str | None = None
    filename: str | None = None
    file_format: str | None = Field(None, description="mp4 or m4a")
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    file_size_bytes: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    has_audio: bool | None = Field(None, description="Measured from the finished file, not from the platform's claims.")
    platform: str | None = None
    title: str | None = None
    caption: str | None = None
    published_at: str | None = None
    source_page_url: str | None = Field(None, description="The post's web page. Not a media file.")
    expires_at: str | None = Field(None, description="When the file is deleted from the server.")
    error: str | None = None
    next_step: str | None = None


class Caption(BaseModel):
    job_id: str
    status: str
    caption: str | None = None
    caption_available: bool = False
    hashtags: list[str] = []
    creator: Creator | None = None
    source_page_url: str | None = None
    error: str | None = None
    next_step: str | None = None


class Handoff(BaseModel):
    media_file_id: str
    download_url: str = Field(description="Direct link to the file itself. Anyone holding it can fetch the file until it "
                                          "expires, so give it only to the user or the chosen uploader.")
    expires_at: str
    filename: str
    file_format: str
    file_size_bytes: int
    has_audio: bool


class Platforms(BaseModel):
    platforms: list[str]
    max_duration_seconds: int | None = None
    max_file_size_mb: int | None = None
    files_kept_minutes: int | None = None
    max_jobs_at_once: int | None = None
    note: str = "Support varies by post. Private, login-only, age-restricted, live and DRM-protected videos don't work."


class Health(BaseModel):
    status: str
    checks: dict[str, bool] = {}
    handoff_available: bool = Field(False, description="Whether create_upload_handoff and download_audio will work.")


class BatchItem(BaseModel):
    url: str
    status: str = "waiting"
    analysis_job_id: str | None = None
    job_id: str | None = None
    media_file_id: str | None = None
    has_audio: bool | None = None
    error: str | None = None


class Batch(BaseModel):
    batch_id: str
    finished: bool
    completed: int
    failed: int
    total: int
    items: list[BatchItem]
    next_step: str | None = None


@dataclass
class Caller:
    """Who is calling, and what they may still do today."""
    backend: Backend
    account_id: str = "local"
    spend: Callable[[str], None] = field(default=lambda _kind: None)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def published_at(result: dict) -> str | None:
    ts = result.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        return _iso(ts)
    day = result.get("upload_date")
    if isinstance(day, str) and len(day) == 8 and day.isdigit():
        return f"{day[:4]}-{day[4:6]}-{day[6:]}"
    return None


def _error(job: dict) -> str | None:
    e = job.get("error") or {}
    return f"{e.get('code')}: {e.get('message')}" if e.get("code") else None


ACTIVE = ("queued", "analyzing", "downloading", "processing")


def to_analysis(job: dict) -> Analysis:
    r = job.get("result") or {}
    done = job["status"] == "completed"
    creator = r.get("creator") or {}
    return Analysis(
        job_id=job["id"], status=job["status"], stage=job.get("stage"), platform=r.get("platform") or job.get("platform"),
        title=r.get("title"), caption=r.get("caption"), hashtags=r.get("hashtags") or [],
        creator=Creator(**{k: creator.get(k) for k in ("name", "handle", "url")}) if any(creator.values()) else None,
        published_at=published_at(r), duration_seconds=r.get("duration"),
        source_page_url=r.get("webpage_url") or job.get("resolved_url") or job.get("source_url"), too_long=r.get("too_long"),
        formats=[FormatOption(format_id=f["format_id"], label=f.get("label"), height=f.get("height"),
                              has_audio=f.get("has_audio"), approx_size_bytes=f.get("filesize"))
                 for f in (r.get("formats") or [])[:15]],
        error=_error(job),
        next_step=("Call download_video with this job_id as analysis_job_id." if done else
                   f"Call job_status('{job['id']}', wait_seconds=45)." if job["status"] in ACTIVE else None))


async def to_media(b: Backend, job: dict) -> Media:
    r = job.get("result") or {}
    out = Media(
        job_id=job["id"], status=job["status"], kind=job["kind"], progress=job.get("progress"), stage=job.get("stage"),
        queue_position=job.get("queue_position"), analysis_job_id=job.get("parent_job_id") if job["kind"] == "download" else None,
        platform=job.get("platform"), source_page_url=job.get("source_url"), error=_error(job))
    if job["status"] in ACTIVE:
        out.next_step = f"Call job_status('{job['id']}', wait_seconds=45)."
    if job["status"] == "completed" and r.get("media_file_id"):
        return await _fill(b, out, r["media_file_id"], job)
    return out


async def _fill(b: Backend, out: Media, media_file_id: str, job: dict | None) -> Media:
    """Add the measured facts about the finished file, then the post it came from."""
    f = await b.request("GET", f"/api/media/{file_id(media_file_id)}")
    if job is None and f.get("job_id"):
        job = await b.request("GET", f"/api/jobs/{file_id(f['job_id'])}")
        out.job_id, out.kind, out.source_page_url = job["id"], job["kind"], job.get("source_url")
        out.platform = job.get("platform")
        if job["kind"] == "download":
            out.analysis_job_id = job.get("parent_job_id")
    out.status = "completed" if f.get("available") else "expired"
    out.media_file_id, out.filename = f["id"], f.get("filename")
    out.file_format = {"video/mp4": "mp4", "audio/mp4": "m4a"}.get(f.get("mime_type"), f.get("mime_type"))
    out.width, out.height, out.duration_seconds = f.get("width"), f.get("height"), f.get("duration")
    out.file_size_bytes, out.has_audio = f.get("size_bytes"), f.get("has_audio")
    out.video_codec, out.audio_codec, out.expires_at = f.get("vcodec"), f.get("acodec"), f.get("expires_at")
    # Walk back to the analysis: audio -> download -> analyze.
    parent = job
    for _ in range(3):
        if parent is None or parent["kind"] == "analyze" or not parent.get("parent_job_id"):
            break
        parent = await b.request("GET", f"/api/jobs/{file_id(parent['parent_job_id'])}")
    if parent is not None and parent["kind"] == "analyze":
        r = parent.get("result") or {}
        out.title, out.caption, out.published_at = r.get("title"), r.get("caption"), published_at(r)
        out.platform = r.get("platform") or out.platform
        out.source_page_url = r.get("webpage_url") or out.source_page_url
    if out.status == "completed":
        out.next_step = f"For a direct file link, call create_upload_handoff('{out.media_file_id}', authorized=true)."
    else:
        out.next_step = "This file has expired. Download it again."
    return out


async def wait_for(b: Backend, job: dict, seconds: float) -> dict:
    deadline, pause = time.monotonic() + min(seconds, MAX_WAIT), POLL_FIRST
    while job["status"] in ACTIVE and (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(pause, left))
        pause = min(pause * 1.5, POLL_MAX)
        try:
            job = await b.request("GET", f"/api/jobs/{file_id(job['id'])}")
        except BridgeError as exc:
            if exc.status != 429:
                raise
            await asyncio.sleep(min(exc.retry_after or 5, max(0.0, deadline - time.monotonic())))
    return job


def _require_rights(authorized: bool) -> None:
    if authorized is not True:
        raise BridgeError("Only proceed for content the user owns or is authorized to download and reuse. "
                          "Confirm with the user, then call again with authorized=true.", "authorization_required")


async def start_analysis(c: Caller, url: str) -> dict:
    c.spend("analyses")
    return await c.backend.request("POST", "/api/media/analyze", {"url": url})


async def start_download(c: Caller, analysis_job_id: str, format_id: str) -> dict:
    c.spend("downloads")
    return await c.backend.request("POST", "/api/media/download",
                                   {"analysis_job_id": file_id(analysis_job_id), "format_id": format_id})


async def analysis_for(c: Caller, url: str | None, analysis_job_id: str | None, authorized: bool, wait: float) -> dict:
    """Use an existing analysis, or start one from a link."""
    if bool(url) == bool(analysis_job_id):
        raise BridgeError("Give either url or analysis_job_id, not both.", "invalid_request")
    if analysis_job_id:
        job = await c.backend.request("GET", f"/api/jobs/{file_id(analysis_job_id)}")
        if job["kind"] != "analyze":
            raise BridgeError("That ID is not an analysis job.", "invalid_id")
    else:
        _require_rights(authorized)
        job = await start_analysis(c, url)
    return await wait_for(c.backend, job, wait)


def _failed(job: dict) -> BridgeError:
    e = job.get("error") or {}
    return BridgeError(e.get("message") or "The job failed.", e.get("code") or "failed")


READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
FETCH = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)


def register(mcp: MCPServer, caller: Callable[[], Awaitable[Caller]], meta: dict[str, Any] | None = None) -> Callable:
    """Add the tools to a server. Returns the decorator, for server-specific extras."""

    def tool(title: str, annotations: ToolAnnotations):
        def wrap(fn):
            @wraps(fn)
            async def run(*args, **kwargs):
                started, outcome = time.monotonic(), "ok"
                try:
                    async with asyncio.timeout(CALL_TIMEOUT):
                        return await fn(*args, **kwargs)
                except TimeoutError:
                    outcome = "timeout"
                    raise ToolError("[timeout] The server took too long. Any job already started keeps running.") from None
                except BridgeError as exc:
                    outcome = exc.code
                    hint = f" Try again in {exc.retry_after} seconds." if exc.retry_after else ""
                    raise ToolError(f"[{exc.code}] {exc.message}{hint}") from None
                except asyncio.CancelledError:
                    outcome = "cancelled"
                    raise
                except Exception:
                    outcome = "crash"
                    raise
                finally:  # names and outcomes only: never links, captions, IDs or file addresses
                    log.info("tool=%s outcome=%s ms=%d", fn.__name__, outcome, (time.monotonic() - started) * 1000)
            return mcp.tool(title=title, annotations=annotations, meta=meta)(run)
        return wrap

    @tool("Service health", READ)
    async def health() -> Health:
        """Check that the downloader works. Read-only: downloads nothing."""
        c = await caller()
        h = await c.backend.health()
        ready = False
        if c.backend.has_bridge_key:
            try:
                ready = bool((await c.backend.request("GET", "/api/mcp-handoff/status", bridge=True)).get("handoff"))
            except BridgeError:
                pass
        return Health(status=h.get("status", "unknown"), checks=h.get("checks") or {}, handoff_available=ready)

    @tool("Supported platforms", READ)
    async def list_supported_platforms() -> Platforms:
        """List the platforms and limits this server supports right now."""
        site = await (await caller()).backend.request("GET", "/api/site")
        g = site.get("guest_limits") or {}
        return Platforms(platforms=site.get("platforms") or [], max_duration_seconds=g.get("max_duration_seconds"),
                         max_file_size_mb=g.get("max_filesize_mb"), files_kept_minutes=g.get("retention_minutes"),
                         max_jobs_at_once=g.get("max_pending_jobs"))

    @tool("Analyze a video link", FETCH)
    async def analyze_video(url: VideoUrl, authorized: Authorized = False, wait_seconds: Wait = 25) -> Analysis:
        """Read a post's details (caption, date, duration, resolutions) without downloading the video."""
        return to_analysis(await analysis_for(await caller(), url, None, authorized, wait_seconds))

    @tool("Get post metadata", FETCH)
    async def get_metadata(url: VideoUrl | None = None, analysis_job_id: Id | None = None,
                           authorized: Authorized = False) -> Analysis:
        """Get a post's metadata from a link, or from an earlier analysis without fetching it again."""
        return to_analysis(await analysis_for(await caller(), url, analysis_job_id, authorized, 40))

    @tool("Get the original caption", FETCH)
    async def get_caption(url: VideoUrl | None = None, analysis_job_id: Id | None = None,
                          authorized: Authorized = False) -> Caption:
        """Get the creator's original caption, word for word, with emoji and line breaks."""
        a = to_analysis(await analysis_for(await caller(), url, analysis_job_id, authorized, 40))
        return Caption(job_id=a.job_id, status=a.status, caption=a.caption, caption_available=a.caption is not None,
                       hashtags=a.hashtags, creator=a.creator, source_page_url=a.source_page_url, error=a.error,
                       next_step=a.next_step if a.status in ACTIVE else None)

    @tool("Download a video as MP4", FETCH)
    async def download_video(
            analysis_job_id: Id | None = None,
            format_id: Annotated[str, Field(max_length=128, description="A format_id from the analysis, or 'best'.")] = "best",
            authorized: Authorized = False, url: VideoUrl | None = None, wait_seconds: Wait = 40) -> Media:
        """Download the actual video file as MP4 with its original audio, from a link or a finished analysis.

        If the result is still queued or downloading, keep the job_id and call job_status. Don't start it again."""
        _require_rights(authorized)
        c = await caller()
        deadline = time.monotonic() + wait_seconds
        # A link needs its analysis first, so allow for that even when the caller doesn't want to wait.
        analysis = await analysis_for(c, url, analysis_job_id, authorized, max(wait_seconds, 25) if url else 0)
        if analysis["status"] == "failed":
            raise _failed(analysis)
        if analysis["status"] != "completed":
            return Media(job_id=analysis["id"], status=analysis["status"], kind="analyze", stage=analysis.get("stage"),
                         analysis_job_id=analysis["id"],
                         next_step=f"Still reading the link. Call job_status('{analysis['id']}', wait_seconds=45), then "
                                   f"download_video(analysis_job_id='{analysis['id']}', authorized=true).")
        job = await start_download(c, analysis["id"], format_id)
        job = await wait_for(c.backend, job, max(0.0, deadline - time.monotonic()))
        if job["status"] == "failed":
            raise _failed(job)
        return await to_media(c.backend, job)

    @tool("Extract the audio track", FETCH)
    async def download_audio(media_file_id: Id, authorized: Authorized = False, wait_seconds: Wait = 40) -> Media:
        """Make an audio-only M4A from a video already downloaded with download_video. The original track is copied."""
        _require_rights(authorized)
        c = await caller()
        c.spend("downloads")
        job = await c.backend.request("POST", f"/api/mcp-handoff/{file_id(media_file_id)}/audio", bridge=True)
        job = await wait_for(c.backend, job, wait_seconds)
        if job["status"] == "failed":
            raise _failed(job)
        return await to_media(c.backend, job)

    @tool("Check a job", READ)
    async def job_status(job_id: Id, wait_seconds: Wait = 0) -> Analysis | Media:
        """Check an analysis or download job, optionally waiting for it to finish."""
        b = (await caller()).backend
        job = await wait_for(b, await b.request("GET", f"/api/jobs/{file_id(job_id)}"), wait_seconds)
        return to_analysis(job) if job["kind"] == "analyze" else await to_media(b, job)

    @tool("Get file details", READ)
    async def media_info(media_file_id: Id) -> Media:
        """Get a downloaded file's measured details: resolution, duration, size, audio track and expiration."""
        return await _fill((await caller()).backend, Media(status="completed"), media_file_id, None)

    @tool("Create a direct file link", FETCH)
    async def create_upload_handoff(media_file_id: Id, authorized: Authorized = False) -> Handoff:
        """Create a direct link to one downloaded file, valid for about 10 minutes.

        Use it as the media URL for an uploader such as Metricool, or give it to the user to save the file.
        Never put it in a caption or public post."""
        _require_rights(authorized)
        r = await (await caller()).backend.request("POST", f"/api/mcp-handoff/{file_id(media_file_id)}", bridge=True)
        return Handoff(media_file_id=media_file_id, download_url=r["url"], expires_at=_iso(r["expires_at_unix"]),
                       filename=r["filename"], file_format="m4a" if r.get("mime_type") == "audio/mp4" else "mp4",
                       file_size_bytes=r["size_bytes"], has_audio=bool(r["has_audio"]))

    return tool
