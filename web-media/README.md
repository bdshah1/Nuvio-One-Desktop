# OneTube Web media candidate

Run privately on loopback behind the existing Nuvio Web same-origin proxy. It uses the public HLS presentation from a bounded yt-dlp subprocess and returns only session-relative HLS URLs. There is no Google account state or persistent media storage in this process. The HTTP service requires the signed-in Nuvio bearer, API key and exact unlocked profile UUID. The public YouTube guest experience still requires that Nuvio session.

## Start

Use Python 3.11 or newer and install the pinned resolver dependency into an isolated environment.

```sh
python -m pip install -r requirements.txt
python media_service.py
python -m unittest -v
```

The server listens at `127.0.0.1:8101` by default. Set `ONETUBE_MEDIA_PORT` to change that port. Forward `Authorization` and `apikey` on the JSON POST requests, and forward the media cookie on the session GET requests. Keep the service routes and cookie path unchanged. Set the trusted proxy's `X-Forwarded-Proto` when HTTPS terminates there or set `ONETUBE_MEDIA_SECURE_COOKIE=1` for a TLS-only deployment. Unencrypted browser access is restricted to loopback origins. Suppress request URLs in reverse proxy access logs for the session paths.

The API uses POST `/onetube/web/media/open`, `/segments` and `/close` under the same prefix. Each request contains `videoId`, `guest`, `profile` and `profileUuid`. Open returns `url`, `expiresAt` (epoch milliseconds) and optional `durationMs`, plus the session-specific HttpOnly cookie. The manifests and media share the cookie's path. Close also accepts `sessionId` from the open URL and invalidates that session. To renew after expiry, request a new session and replace the old URL only after successful resolution. The player supplies its previous playback position. The guest value is a local UI marker and does not determine access or resource quota.

Sessions expire after two hours or earlier signed-URL expiration, with a five-minute idle cutoff. The service limits sessions, resolver operations, simultaneous connections, ranges and response bodies. The resolver process excludes third-party plugins and has a maximum 40-second timeout inside the 65-second open deadline. Master manifests are bounded to one MiB, media manifests to eight MiB, and segments to 24 MiB. Stable session-specific handles and separate target-count and memory budgets support long videos across multiple renditions. The limits are 65,536 retained targets, 96 MiB of accounted target memory per session, and 256 MiB across all sessions. Closing or expiring sessions releases their mappings. The resolver prefers compatible AVC HLS presentations with audio. Media HTTPS requests use validated public addresses from the Googlevideo allowlist, certificate hostname verification and no redirects. Unsupported HLS presentations fail closed.

## Browser probe

The deterministic tests need no network or account. For the optional real public Blender sample browser probe, supply the HLS.js distribution path as `ONETUBE_HLS_JS`, the locally installed Playwright Core module path as `PW_CORE`, and optionally Firefox's Playwright browser directory as `PLAYWRIGHT_BROWSERS_PATH`. Then run `python live_probe.py`. The temporary probe uses synthetic profile credentials and the same media service, with no persistent state or real home API request. Set `ONETUBE_LIVE_HOLD_SECONDS` to increase the default 15-second playback check, `ONETUBE_LIVE_SEEK_COUNT` to increase the default two seeks, and `ONETUBE_LIVE_RENEW=1` to test fresh-session position restoration. Set `ONETUBE_LIVE_BROWSERS=Edge` or `Firefox` to exercise one browser independently. The optional `ONETUBE_LIVE_RECOVER=1` simulates a bounded playback-intent watchdog after a seek, resumes a buffered pause or requests a fresh session for a stalled seek. This reports recovery counts separately. The browser test checks the audio rendition count. This is a public-media compatibility check, and device-specific and full-duration playback acceptance remain separate.

SponsorBlock segment data comes from [SponsorBlock](https://sponsor.ajay.app/) under its [database and API license](https://github.com/ajayyy/SponsorBlock/wiki/Database-and-API-License). Only SHA-256 prefix lookups and exact local video-ID matching are used. The public UI should include the corresponding attribution.
