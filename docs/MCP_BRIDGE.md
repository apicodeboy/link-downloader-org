# Private LinkDownloader MCP bridge — staging runbook

> For Claude and ChatGPT over the internet, use the [remote MCP server](REMOTE_MCP.md) instead. It needs no tunnel.
> This page is about the local stdio server, `python -m mcp_bridge.server`.

This is a private, opt-in integration. It does not automate posting or turn the public site into an unrestricted download API. It reuses the existing FastAPI validation, guest identity, job queue, storage and yt-dlp/FFmpeg pipeline. The MCP process has no administrator or Metricool credentials. Only use the tools for authorized public media; do not bypass platform restrictions. Discovery/date, deduplication, original-audio and branding checks still apply before a Tune Origins upload.

## 1. Install on the VPS after review

Review and test this branch. Do not merge into main until CI is green and the owner approves; the existing deploy workflow can deploy main automatically. The new handoff router is off by default. No migration is required.

Use a dedicated non-root Linux service user for the bridge. On the VPS create an isolated virtual environment, install the bridge requirements from the reviewed source and point it at the local API port (8010 by default; check the current installation). Run from the backend directory:

    python3 -m venv /path/to/private-mcp-venv
    /path/to/private-mcp-venv/bin/pip install --require-hashes -r mcp_bridge/requirements.txt
    export LINKDOWNLOADER_LOOPBACK=http://127.0.0.1:8010
    export LINKDOWNLOADER_SESSION_FILE=/path/to/private-state/session
    /path/to/private-mcp-venv/bin/python -m mcp_bridge.server

Choose real absolute paths owned by the bridge account; the state directory must be mode 0700, session file 0600. The bridge refuses non-loopback backends and does not follow redirects. Guest mode must already be enabled. If the app requires login, stop and design a scoped service identity; do not use the owner's browser session or turn off login. The process is STDIO, not a public HTTP listener. Keep stderr separate from protocol stdout.

## 2. Connect via OpenAI Secure MCP Tunnel

Use the official setup instructions:
- https://developers.openai.com/api/docs/guides/secure-mcp-tunnels
- https://platform.openai.com/settings/organization/tunnels
- https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md

Create a tunnel associated with the intended ChatGPT workspace/account, with a restricted runtime key (Tunnels Read + Use), and run the official tunnel client as a non-root user on the VPS. Enter secrets locally into a protected environment or credential manager; never paste them in chat, put them in Git, or log them. Configure the stdio command above (set the backend working directory in the launch profile or a reviewed wrapper), follow the installed client's quickstart, run doctor, then start the client under service supervision. Confirm health/readiness. Do not expose the bridge on a public port. Keep the tunnel limited to the intended operator.

In ChatGPT on the web, Plugins > + > Add custom MCP server > Connection: Tunnel. Select the created tunnel, configure authentication appropriate to the private tunnel, review its access, create and install the private plugin. Do not choose public unauthenticated HTTP. First call health; then test an owned synthetic or licensed test clip through analyze_video, job_status, download_video, media_info. Poll by the same returned job ID; do not resubmit blindly.

## 3. Optional secure MP4 handoff to Metricool

The tunnel transports MCP responses, not necessarily large MP4 files. To deliver a file to a connected uploader without transferring the browser cookie, enable the separate, scoped handoff only when ready:
- Set MCP_HANDOFF_KEY to the same independently generated random secret (at least 32 bytes) in protected backend and bridge environment configuration. Set MCP_HANDOFF_ORIGIN to the existing verified HTTPS public origin, e.g. https://linkdownloader.org. Keep these values out of logs/Git. Restart only the relevant services after validating settings.
- Apply the reviewed Nginx location for /api/mcp-handoff/ (in `deploy/remote-mcp/nginx-locations.conf`) to the *installed* HTTPS site configuration; preserve Certbot and other sites. Disable access logging for the signed URLs at Nginx, Uvicorn (the reviewed systemd template uses --no-access-log) and any CDN/proxy. Verify no upstream log stores bearer URLs, then enable the feature. Updating templates alone will not change an already-installed server.
- The issuance endpoint needs the bridge key, valid session and CSRF; it checks ownership, media type, expiration and audio track. The resulting URL expires within 10 minutes or sooner if the file expires. Anyone who possesses the URL can read that exact file until expiry: only send it directly to the authorized uploader, never publish it in a caption or log it. Key rotation invalidates issued URLs; it is not a permanent public link.
- Verify a controlled file's HEAD, GET and range request from the uploader's network; verify expired/tampered signatures and another guest's issuance fail. Metricool must be able to fetch the public HTTPS URL before it expires. The private tunnel does not guarantee that reachability.
- media_info.has_audio confirms an audio stream exists, not that it matches the original. Verify source, caption, rights, full duration and original audio independently. Existing app watermark positioning is not changed here; Tune Origins bottom-centered watermark and caption rules must still be met. Do not publish until the exact final branded media is verified. Do not change recurring automations or post automatically merely because the connector is installed.

## 4. Troubleshooting and rollback

A 401 from the backend means guest identity/configuration needs attention; 403 indicates CSRF/bridge authorization; 404 can mean wrong identity, disabled handoff or invalid/expired signature; 429 means queue/rate limits; completed jobs must be separately checked for audio and file availability. Preserve source errors and never bypass access controls. Stop the tunnel/bridge to disable MCP, clear MCP_HANDOFF_KEY and MCP_HANDOFF_ORIGIN and restart the API to disable signed file delivery. Keep the ordinary website running. Do not re-enable unattended posting until an end-to-end manual test is confirmed.
