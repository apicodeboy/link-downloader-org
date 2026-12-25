# Use the app from Claude (phone, web or desktop)

The site includes an MCP server at `https://<your site>/api/mcp`. Add it to Claude as a
custom connector, and you can paste a video link into the Claude app on your phone, ask for
the caption or the MP4, and get a download link back.

Only you (the site owner) can use it. It needs an access token that is created on the
server, and it acts as your owner account: priority queue, higher limits, your own history.

## Before you start

* The site is deployed on your VPS and opens over **HTTPS**. Claude connects from
  Anthropic's servers, so `localhost`, private addresses and Hostinger's "Node.js web app"
  hosting (which runs only the interface) don't work.
* You have an owner account (`sudo video-downloader-cli create-admin yourname`).

## 1. Create an access token

If the server was installed before this feature existed, deploy the new version, then
update the admin command once:

```bash
sudo install -m 0755 /opt/video-downloader/current/scripts/server/video-downloader-cli /usr/local/sbin/video-downloader-cli
```

Then, on the server:

```bash
sudo video-downloader-cli create-mcp-token yourname
```

It prints the server URL and the token. **The token is shown only once.** Treat it like a
password.

## 2. Add the connector

Do this once in a browser at [claude.ai](https://claude.ai/customize/connectors), signed in
to the same account as your phone:

1. Click **+ Add**, then **Add custom connector**.
2. Enter the server URL, `https://<your site>/api/mcp`, and click **Continue**.
3. Set **Sign-in method** to **API key** and paste the token. For **Send as**, choose the
   `Authorization` bearer option (`X-API-Key` works too).
4. Click **Add**.

On Team and Enterprise plans, an organization owner adds connectors in the organization
settings. Don't share this one with a whole organization: everyone would act as you.

## 3. Use it on your phone

Open the Claude app and turn the connector on for the chat if it isn't already. Then try:

* "Save this video: https://x.com/…"
* "What's the caption on this? https://www.tiktok.com/…"
* "Download this in 720p: https://www.instagram.com/reel/…"
* "Make a 9:16 version of my last download with my Reels preset."

## Post to Metricool

Connect Metricool's own connector to the same Claude account and turn both on in the chat.
Then ask for the whole job at once:

> Save this video and schedule it in Metricool on my *brand name* brand, as an Instagram
> Reel, tomorrow at 6 pm: https://…

Claude saves the video, then gives its link to Metricool. Check the caption and accounts
before you approve the post, and only repost videos you have the right to use.

**Keep files longer than you schedule ahead.** Metricool leaves the video out of a post if it
can't open the link, and links stop when the file is deleted (after 24 hours by default). To
schedule up to 30 days ahead, set this in `/etc/video-downloader/video-downloader.env`, and
raise `MAX_STORAGE_MB` if you save a lot:

```ini
ADMIN_RETENTION_MINUTES=43200
```

Then restart: `sudo systemctl restart video-downloader-api`. It applies to videos saved from
then on. The first time, open the post in Metricool's planner and check that it has the video.

## What Claude can do

| Tool | What it does |
| --- | --- |
| `save_video` | Extract a video from a link and save it as MP4, in one step. Returns a link to it |
| `analyze_video` | Title, original caption, creator, duration and formats for a link |
| `download_video` | Save a chosen format of an analyzed video |
| `process_video` | 9:16, thumbnails, or one of your presets (including its watermark) |
| `get_job`, `cancel_job` | Check on or stop a job |
| `list_history`, `get_file` | Earlier downloads, and fresh links to them |
| `list_presets` | Your saved presets |
| `delete_file` | Delete a file from the server |

This connector doesn't publish anything itself. To post a video, use it together with Metricool.

A tool call waits up to about 25 seconds. Longer downloads carry on in the background, and
Claude checks on them with `get_job`.

**Where videos are saved.** On your server, in the same History you see on the website when
signed in. Files there are deleted after 24 hours. To keep them longer, raise
`ADMIN_RETENTION_MINUTES` (and `MAX_STORAGE_MB` if you save a lot). To put a video on your
phone, open its download link. Claude can't write to your phone's photo library itself.

**Download links** open without signing in, so anyone you forward one to can use it. Each
link works for one file and stops when that file expires or is deleted.

## Manage tokens

```bash
sudo video-downloader-cli list-mcp-tokens        # ids, names, last used
sudo video-downloader-cli revoke-mcp-token 1     # stops the token and all its links at once
```

Resetting your password also revokes all your tokens.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| Claude can't connect | Open `https://<your site>/api/mcp` in a browser. "Method Not Allowed" means the server is there. A 404 means this version isn't deployed yet. |
| Not authorized (401) | The token is mistyped or revoked. Create a new one and update the connector. |
| Blocked by Cloudflare | Its bot protection may stop Anthropic's servers. Add a rule that skips it for `/api/mcp`. |
| "The job queue is unavailable" | See [Troubleshooting](../README.md#troubleshooting-failed-downloads). |
| Download links point to the wrong address | Set `ALLOWED_ORIGINS` to the site's address. Links use the first one. |
