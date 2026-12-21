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

## Private overlay container

From the provider worktree, build using `web-media` as the context:

```sh
docker build -t nuvio-onetube-web-media:local web-media
```

The Dockerfile pins the Python base by manifest digest and verifies the system CA bundle. The resolver installs from a hash-verified wheel. Deterministic service tests run during the image build, and the runtime executes as UID/GID 65532. The loopback health check uses the configured port. The image contains only the service, resolver and dependencies at runtime.

Use `ONETUBE_MEDIA_BIND=0.0.0.0` only inside the private application overlay, with the Web proxy forwarding the exact OneTube routes and enforcing HTTPS. The default remains loopback. Set `ONETUBE_MEDIA_SECURE_COOKIE=1` behind HTTPS. Keep port 8101 unpublished on the host and restrict the service to the private overlay. The service needs outbound HTTPS for home account verification, public YouTube resolution, Googlevideo media and SponsorBlock.

For an isolated local container on a private Docker network:

```sh
docker run --rm --name onetube-media --network PRIVATE_NETWORK \
  --cpus 2 --memory 1536m --pids-limit 128 \
  --cap-drop ALL --security-opt no-new-privileges \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  -e ONETUBE_MEDIA_BIND=0.0.0.0 \
  -e ONETUBE_MEDIA_PORT=8101 \
  -e ONETUBE_MEDIA_SECURE_COOKIE=1 \
  nuvio-onetube-web-media:local
```

For cluster scheduling, an initial reservation of 512 MiB and 0.5 CPU with a hard limit of 1.5 GiB and 2 CPUs accommodates the bounded target map, concurrent segment buffers and two resolver subprocesses. Adjust limits using concurrent playback measurements. Writable temporary storage of 64 MiB is sufficient for the resolver's transient files. Application credentials and media session state are held only in memory.

The API uses POST `/onetube/web/media/open`, `/segments` and `/close` under the same prefix. Each request contains `videoId`, `guest`, `profile` and `profileUuid`. Open returns `url`, `expiresAt` (epoch milliseconds) and optional `durationMs`, plus the session-specific HttpOnly cookie. The manifests and media share the cookie's path. Close also accepts `sessionId` from the open URL and invalidates that session. To renew after expiry, request a new session and replace the old URL only after successful resolution. The player supplies its previous playback position. The guest value is a local UI marker and does not determine access or resource quota.

Sessions expire after two hours or earlier signed-URL expiration, with a five-minute idle cutoff. The service limits sessions, resolver operations, simultaneous connections, ranges and response bodies. The resolver process excludes third-party plugins and has a maximum 40-second timeout inside the 65-second open deadline. Master manifests are bounded to one MiB, ordinary rewritten media manifests to eight MiB, and segments to 24 MiB. Large immutable VOD playlists with an ENDLIST can use up to 48 MiB of input and are rewritten to the existing eight-MiB output bound. Known VOD durations of six hours or longer use the large-playlist path directly. Unknown or unexpectedly large non-live playlists can escalate after exceeding the ordinary limit. Only two large-playlist fetch/parse operations run concurrently, with a 40-second deadline. An immutable table stores exact validated URLs in compressed 128-URL blocks and uses session HMAC plus indexed, short handles. The table is cached per rendition, supports up to 65,536 distinct consecutive URL entries, and costs up to 24 MiB of accounted memory. Short and live playlists keep the independent ordinary fetch path, its eight-MiB limit and stable handles. The service's aggregate limits remain 65,536 ordinary targets, 96 MiB of accounted target memory per session, and 256 MiB across all sessions. Closing or expiring sessions releases their mappings. The resolver prefers compatible AVC HLS presentations with audio. Media HTTPS requests use validated public addresses from the Googlevideo allowlist and certificate hostname verification. Segment requests may follow at most two redirects within that same HTTPS allowlist, with independent DNS and TLS validation for each hop and the original deadline, range and response-size bound. Manifest, SponsorBlock and Home account requests reject redirects. Unsupported HLS presentations fail closed.

## Internal playback evidence for account history

The account provider can verify delivery through `POST /internal/onetube/history-proof` on the media service's private overlay address. Keep this path outside the Web proxy's public route prefixes. Configure `ONETUBE_MEDIA_INTERNAL_KEY_FILE` with the path to a dedicated Docker secret containing 32–128 printable ASCII characters, optionally followed by one newline. Mount the same separate shared secret in the account provider and send its value in the `X-OneTube-Internal-Key` request header. The route is disabled when the media key file is unconfigured. The service never logs or returns the key.

The request JSON contains `userId`, `profile`, `profileUuid`, `mediaSessionId`, and `videoId`. A successful response repeats that exact scope and includes `durationMs`, `expiresAt`, `lastMediaDeliveryAt` (epoch milliseconds), `active: true`, and the resolver's known boolean `live` state.

The proof requires a session opened under the verified Nuvio user, exact profile UUID and slot, and exact video ID. The complete downstream body of a direct audio/video segment or its requested range must have been sent within the last 120 seconds. Manifests, initialization objects, caption data and failed downstream sends cannot satisfy the proof. Closed, expired, stale, never-fed or mismatched sessions and unknown duration/live state fail closed. Authorization for an actual Google account history update, selected-channel binding and playback pulse validation remain in the account provider. Delivery evidence alone cannot establish whether a human watched the content.

## Browser probe

The deterministic tests need no network or account. For the optional real public Blender sample browser probe, supply the HLS.js distribution path as `ONETUBE_HLS_JS`, the locally installed Playwright Core module path as `PW_CORE`, and optionally Firefox's Playwright browser directory as `PLAYWRIGHT_BROWSERS_PATH`. Then run `python live_probe.py`. The temporary probe uses synthetic profile credentials and the same media service, with no persistent state or real home API request. Set `ONETUBE_LIVE_HOLD_SECONDS` to increase the default 15-second playback check, `ONETUBE_LIVE_SEEK_COUNT` to increase the default two seeks, and `ONETUBE_LIVE_RENEW=1` to test fresh-session position restoration. Set `ONETUBE_LIVE_BROWSERS=Edge` or `Firefox` to exercise one browser independently. The optional `ONETUBE_LIVE_RECOVER=1` simulates a bounded playback-intent watchdog after a seek, resumes a buffered pause or requests a fresh session for a stalled seek. This reports recovery counts separately. The browser test checks the audio rendition count. This is a public-media compatibility check, and device-specific and full-duration playback acceptance remain separate.

SponsorBlock segment data comes from [SponsorBlock](https://sponsor.ajay.app/) under its [database and API license](https://github.com/ajayyy/SponsorBlock/wiki/Database-and-API-License). Only SHA-256 prefix lookups and exact local video-ID matching are used. The public UI should include the corresponding attribution.
