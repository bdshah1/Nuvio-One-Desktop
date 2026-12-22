# Home Music media worker

The Web candidate exposes Music behind the existing Home HTTPS origin. Public music catalog and ordinary streaming use guest YouTube Music/YouTube requests on the server. The browser receives same-origin HLS and artwork URLs. Online streaming and finite offline preparation have separate capacity controls. Only an authorized finite source may produce an offline file.

Build from the provider repository root on Linux x86-64 with Python 3.13 dependencies pinned by hash.

```sh
docker build -f web-music/Dockerfile -t nuvio-music:candidate .
docker build --build-arg WITH_SPOTIFY=1 -f web-music/Dockerfile -t nuvio-music:candidate-spotify .
```

Deployment requires a private overlay connected to the Web proxy, an explicit VPN-eligible placement, resource limits, and a dedicated node-local staging directory writable by UID 65532. Start with one replica because job and playback ownership are process-local. Use stop-first updates and an exclusive staging mount. Web proxies `/music/web/` to the worker alias `music:8102`. Do not publish a worker port. Set `MUSIC_BIND=0.0.0.0`, `MUSIC_SECURE_COOKIE=1`, and `MUSIC_STAGING=/downloads` for the private service. Keep request URI, session cookies and authorization headers out of access logs. Supply `MUSIC_ARTWORK_KEY_FILE` through a private secret for artwork references which survive restarts.

`MUSIC_AUTHORIZED_VIDEO_IDS` is an optional comma-separated list of verified downloadable video IDs. Use the source license and explicit authorization when selecting offline fixtures. An optional read-only `MUSIC_LOCAL_LIBRARY` may expose owned files only to Home account UUIDs explicitly listed in `MUSIC_LOCAL_ACCOUNTS`. Spotify metadata imports use the pinned spotDL 4.6 guest metadata client for public links. If an owner supplies both `MUSIC_SPOTIFY_CLIENT_ID_FILE` and `MUSIC_SPOTIFY_CLIENT_SECRET_FILE` secrets, the worker uses the official Spotify client. Guest mode supplies no login, cookies or shared application credentials. Imports return at most 50 ordered tracks and report truncation. The metadata process never invokes the downloader. Paste/CSV and saved spotDL metadata imports also work without credentials.

The worker serves audio-only AAC/M4A and video H.264/AAC MP4 downloads with owner-verified admission, immutable job identity, bounded conversion, cookie-scoped file reads, cancellation, and scratch cleanup. Offline files transfer through the existing Web download queue. The pinned runtime image runs generated-media tests during build.

Before promotion, validate the Home-authenticated private Caddy route, certificate access, mixed playback and conversion under resource limits, old-version rollback, interrupted browser transfer, and physical-device playback including background and lock-screen behavior. Roll back Web to the prior exact image and stop only the new worker. The typed download records remain in the existing browser database namespace for use by the next compatible release.

## Optional Home LAN Cast

The existing Music worker can run its additional bounded Cast HTTP listener
using pinned PyChromecast. Leave the Cast settings unset for deployments
without the feature. The Web build enables the picker with
`VITE_NUVIO_CAST_ENABLED=true`.

Enable only behind an authenticated LAN ingress that overwrites
`X-Nuvio-Cast-LAN` after verifying the direct sender network. The public
Web listener on 8080 rejects Cast control and receiver media paths.
Route the exact same-origin control prefix only from the qualified LAN router
to the Web overlay's dedicated 8084 listener. The 8083 listener handles
receiver media only. Keep both outside the public tunnel. Mount the same random 64-character lowercase hex
marker as a protected secret on the controller and trusted ingress.

- `MUSIC_CAST_LAN_BASE` is an HTTP private IPv4 address and port for the media-only Web listener, reachable by approved receivers.
- `MUSIC_CAST_HOSTS` is the comma-separated allowlist of private receiver/coordinator IPs.
- `MUSIC_CAST_DEVICES` is the comma-separated allowlist of exact receiver and group UUIDs.
- `MUSIC_CAST_ACCOUNTS` is the comma-separated allowlist of Home account UUIDs.
- `MUSIC_CAST_INGRESS_KEY_FILE` is the mounted marker secret's filename.
- `MUSIC_CAST_PORT` defaults to 8103 on the existing Music overlay. Keep it private. The Web proxy uses 8103.

Only the selected session's opaque media capability is usable by its receiver.
Downloaded MP4/M4A is read on demand from the browser File through aligned
1 MiB chunks with a 16 MiB memory cache and four pending requests per session.
Keep the sender in the foreground for uncached bytes. Up to twelve consecutive
online Music tracks may advance via the authorized server queue while the
sender is suspended. Existing browser/file playback stays available for
native system routes. Normal Music stays available if Cast initialization
fails. The separate LAN listener and source restriction require deployment
qualification before enablement.
