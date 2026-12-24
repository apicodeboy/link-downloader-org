# Remote MCP server

Lets Claude (including the iPhone app), ChatGPT and other AI apps use LinkDownloader at
`https://linkdownloader.org/mcp`. It runs on the VPS all the time, next to the website, as its
own service. It is separate from the local stdio bridge ([MCP_BRIDGE.md](MCP_BRIDGE.md)), which
still works.

## Connect from Claude

| Field | Value |
| --- | --- |
| Name | `LinkDownloader MCP` |
| Server URL | `https://linkdownloader.org/mcp` |
| Sign-in method | Detect when connecting |

Then choose **Connect** and sign in with your LinkDownloader MCP account name and passphrase.
There is no API key or client ID to enter.

Why not a static key: Claude's *request headers* option is
[in beta for a limited set of organizations](https://claude.com/docs/connectors/building/authentication),
while OAuth works by default on the web, desktop and phone apps.

## Deploy

Everything goes through [`deploy/remote-mcp/manage.sh`](../deploy/remote-mcp/manage.sh). Run it as root
on the VPS from a checkout of this repository.

```bash
git clone --depth 1 https://github.com/apicodeboy/link-downloader-org /root/ld-mcp
cd /root/ld-mcp/deploy/remote-mcp

bash manage.sh check            # read-only report
bash manage.sh install          # staging: runs on 127.0.0.1:8011, not reachable from outside
bash manage.sh add-user webby   # prints your passphrase once
bash manage.sh activate         # production: public /mcp plus file links
```

* **Merging to `main` deploys the website automatically** (GitHub Actions). The merge alone changes
  nothing visitors can see: file links stay off and `/connect` stays a 404.
* `activate` needs a website release that contains `routers/mcp_handoff.py`, so merge first.
* `activate` restarts only `video-downloader-api` (a second or two) to turn on file links, and reloads
  Nginx. It backs up both files it edits to `/etc/linkdownloader-mcp/backups`, tests, and undoes
  itself if any check fails.
* To publish the help page, set the GitHub repository variable `MCP_CONNECT_PAGE` to `true` and rerun
  the Deploy workflow.
* To update: `git pull`, then `bash manage.sh install`. Sign-ins survive.

## Undo

| Command | Effect |
| --- | --- |
| `bash manage.sh deactivate` | Removes the public address and turns file links off. Restores the Nginx file exactly. |
| `bash manage.sh rollback` | Previous MCP version |
| `bash manage.sh uninstall` | Removes the service. `--purge` also deletes accounts and settings. |
| `video-downloader-rollback` | Previous website release (existing command) |

## Accounts

`bash manage.sh` + `users`, `add-user NAME`, `new-passphrase NAME`, `sign-out NAME`, `disable NAME`,
`enable NAME`. A new passphrase, `sign-out` and `disable` disconnect every app at once.

Each account is a separate downloader guest with its own session, so the website's ownership checks
keep accounts away from each other's jobs and files. Accounts are separate from the website's admin
login, and the service never holds an admin session.

## Tools

| Tool | Purpose |
| --- | --- |
| `download_video` | MP4 with original audio, from a link or an analysis |
| `download_audio` | M4A from a downloaded video. AAC is copied unchanged, other codecs become AAC. |
| `batch_download`, `batch_status` | Up to 10 links, in the background, resumed after a restart |
| `analyze_video`, `get_metadata`, `get_caption` | Post details without downloading the video |
| `job_status`, `media_info` | Progress, and measured facts about the file |
| `create_upload_handoff` | Direct file link, valid for 10 minutes at most |
| `list_supported_platforms`, `health` | Live from the website's own settings |

Anything that fetches or hands over media needs `authorized=true`. `source_page_url` is always the
post's web page. Only `create_upload_handoff` returns an address that serves the file.

With Metricool: `download_video`, check `has_audio`, `create_upload_handoff`, then pass `download_url` as
the post's media within 10 minutes. Metricool copies the file when the post is created. Ask for a
draft (`draft: true`) if you want to review it first.

## Security

```
Claude ──HTTPS──▶ Nginx ──▶ 127.0.0.1:8011 MCP service ──▶ 127.0.0.1:8010 website API ──▶ workers
                   │         OAuth, quotas, accounts         link checks, ownership, limits    SSRF guard
                   └ rate limits, body size, no logging of these addresses
```

| Topic | How |
| --- | --- |
| Sign-in | OAuth 2.1 with the official MCP SDK's handlers: PKCE S256, protected resource and server metadata, `iss` in responses, tokens bound to this server's address |
| Apps | Client ID metadata documents, fetched only from `claude.ai`, `claude.com` and `chatgpt.com`, without redirects. Dynamic registration only accepts their callback addresses. Add others with `MCP_EXTRA_REDIRECT_URIS`. |
| Tokens | Random 256-bit values, stored as SHA-256. Access 1 hour, refresh 30 days, replaced on every use. A replayed code or an old refresh token ends that connection. |
| Passphrases | Generated (120 bits), stored with scrypt. 5 wrong tries from one address pause sign-in for 15 minutes. |
| Quotas | Per account: 300 analyses and 60 downloads a day, 60 calls a minute. The website's guest limits (20 minutes, 300 MB, 3 jobs, 60 minutes' retention) also apply. |
| Links and SSRF | The website's existing validation is the only path. The bridge can only call a short fixed list of loopback routes. |
| Service | Own user, no capabilities, read-only system, private networks blocked, 384 MB memory limit |
| Logs | Tool names, outcomes and timings. No links, captions, tokens, IDs or file addresses. |

## Tests

```bash
cd backend
uv pip install --python .venv/bin/python -r requirements-dev.txt -r tests_mcp/requirements.txt
.venv/bin/python -m pytest tests_mcp -c tests_mcp/pytest.ini      # in process, real backend and FFmpeg

# Against a running server, signing in the way an AI app does:
MCP_PASSPHRASE='...' python -m tests_mcp.e2e https://linkdownloader.org/mcp webby
```

`scripts/ci/check-remote-mcp.sh` runs install, activate, use, crash, update, rollback, deactivate and
uninstall on a throwaway Ubuntu machine in GitHub Actions.

## Known limits

* A file link lasts 10 minutes at most. Make a new one if an uploader is slow.
* Quotas, not platforms, are guaranteed: X, Instagram, TikTok and YouTube can refuse the server's
  address or change at any time.
* The service runs as one process. That is plenty for a handful of accounts.
* The 6-hour cache of an app's identity document means a change by Claude or ChatGPT can take that
  long to be noticed.
