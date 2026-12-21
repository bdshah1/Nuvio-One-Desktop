# Local Web account adapter

The account routes share the provider listener but use a separate TV HTTP client, independent profile-bound session state and an independent four-request limit. The existing guest browsing and native resolver paths retain their behavior.

Build and test with the configured JDK 21 using:

```text
gradlew.bat :provider:test :provider:installDist --offline
```

The existing provider listener defaults to loopback port 8099. Leave `ONETUBE_ACCOUNT_ENABLED` unset for the guest-only candidate. For a separately approved live TV activation, supply `ONETUBE_ACCOUNT_ENABLED=true` with the TV OAuth client ID and secret in `ONETUBE_TV_CLIENT_ID` and `ONETUBE_TV_CLIENT_SECRET`. Do not write them into source or browser storage. Grants stay in server process memory by default. The adapter disables YouTube account writes by default.

Alternatively, set `ONETUBE_TV_CONFIG_SOURCE=public-tv` with both explicit credential variables unset. Like the iOS TV client configuration fetcher, this locates the public application configuration in the TV page's validated same-host script, rejects redirects, bounds response sizes, and never logs the result. Resolution is lazy on the first activation.

For the owner's approved persistence choice, opt in with `ONETUBE_ACCOUNT_STORE_ENABLED=true`, a private dedicated `ONETUBE_ACCOUNT_STORE_DIR`, and `ONETUBE_ACCOUNT_STORE_KEY_FILE` pointing to a separate file of exactly 32 random bytes. A missing or invalid configuration disables the account service. The single-replica AES-256-GCM store includes a format version (currently 2), key ID, authenticated owner/slot/UUID and selected identity hash. It retains the exact TV application configuration that issued the refresh token inside the encrypted grant. Format 1 records are rejected, never silently reinterpreted. An exclusive OS file lock prevents overlapping provider writers. Each update forces the encrypted record before an atomic same-directory replacement. The separate key file is essential for backup restore. Disconnect removes the local record with proven owner/slot/UUID authority even if a PIN or unavailable link RPC blocks browsing. A verified replaced profile cannot inherit the previous record. Restrict directory and key-file permissions to the service identity.

`ONETUBE_ACCOUNT_LINK_SYNC_ENABLED=true` requires the atomic home `sync_onetube_account_link` migration. The default reads and verifies existing self-hosted profile link metadata but does not change it. This flag publishes verified identity metadata only, after the grant is saved. An ambiguous write is resolved by an authoritative readback. The saved grant remains available for a later verified reconciliation on temporary failure. A previously linked grant loses access when the authoritative link changes to another account or becomes unlinked.

All requests are POSTs under `/onetube/v1/account/` and carry the normal Nuvio Authorization and apikey headers, plus `profile` (slot 1–6) and `profileUuid` (immutable UUID) in their JSON body.

- `status`, `begin`, `poll`, `select`, `cancel`, `disconnect` implement device activation with opaque handles. Poll, cancel, and select take `handle`. Select takes the exact returned `identityId` as well. The browser receives the activation code, official verification URL, expiry and safe account identities, with no Google access or refresh token.
- `home`, `history`, `subscriptions`, `channels`, `playlists`, `playlist`, `related`, `more` return the existing Page DTO. Playlist takes `playlistId`; account-related takes `videoId` and defaults to grouped watch-next shelves. More takes the opaque `continuation`. Each cursor belongs to one selected session, and successful use consumes it. Large subscribed channel lists are exposed in bounded 100-card pages. The pure isolated account WatchNext renderer is fixture-verified and still requires live Google qualification.
- Optional `playlist-membership`, `playlist-add`, `playlist-remove` take `videoId`, and add/remove also take `playlistId`. They return `{playlists:[{playlistId,title,selected}]}`. Exact upstream TV playlist request shapes are adapted from One Desktop. The service verifies editable membership before a mutation, uses a single attempt and verifies membership afterward; no generic upstream mutation route exists. Leave `ONETUBE_ACCOUNT_WRITES_ENABLED` unset until authorized live qualification. Create/rename/delete, like/dislike and subscription mutation remain unqualified.
- The service returns HTTP 403 for a PIN-protected or wrong-profile request, 401 for a missing Nuvio session or expired YouTube authorization, and stable bounded error identifiers for other failures. Guest features remain available without connecting Google.

An access-token rejection triggers a single refresh and read retry. Client configuration errors preserve the saved grant. Google explicitly rejecting a refresh grant as revoked removes it. A rotated token pair is kept privately if saving fails, and subsequent reads remain blocked until durable storage succeeds. Playlist mutations are never retried automatically, and the selected membership is read back even after ambiguous write failures.

Fixture tests exercise activation pacing and expiry, verified account selection, profile/owner binding, cursor isolation, link conflicts, token rotation, encryption, exclusive writer locking, and upstream renderer projections. Live Google pairing and personalized payloads remain owner acceptance work. No real OAuth tokens are required for the tests.

## Gated account watch-history candidate

The pinned One Desktop `YouTubeEngine.updateHistoryPosition` calls `YouTubeMediaItemService.updateHistoryPosition`. Its `FormatInfoWrapper.syncWithAuthInfoIfNeeded` requests signed-in video metadata using the engine's `TV_DOWNGRADED` client, version `5.20260901`; `VideoInfo.parseTrackingParams` extracts the watchtime URL's `ei`, `vm`, and `of`. Its singleton `TrackingService` creates a playback record and then reports a watchtime range using a playback nonce from singleton `AppService`. Those global account and nonce objects cannot serve an isolated multi-user Web account service. One's public media resolution plus authenticated metadata is conceptually compatible, subject to obtaining valid selected-account tracking metadata. The retained SmartTubeIOS source also describes a WEB-authenticated tracking-URL request with optional Bearer fallback; its TV 7.x tracking metadata and actual credit were reported inconsistently. Neither establishes that the current Web grant provides credited history reporting.

The reviewed candidate implements the isolated TV_DOWNGRADED metadata request and fixed Google stats endpoints for an explicitly consented account. An independent `ONETUBE_ACCOUNT_HISTORY_ENABLED` flag defaults off. A valid internal media proof key is also required. The actual transport attaches only the selected grant's Bearer token and verified brand page ID to the fixed HTTPS player and stats endpoints, with bounded requests, no redirects, no anonymous fallback, and no mutation retry. It does not fabricate signature timestamps or proof tokens. The upstream player query can supply a real public signature timestamp from its existing player configuration. The current experimental metadata request obtains that field from the current public TV player script without an account, using strict exact-host requests, bounded bodies, a short cache, and no expired or fabricated fallback. A missing or ambiguous timestamp makes reporting unavailable for that playback. The native source identifies this field as relevant to tracking, but a successful HTTP report still requires official account History read-back to establish credit. A metadata response lacking authorized tracking fields prevents reporting. No Google history requests have been made during implementation or fixture tests.

Google has no supported public history-write API or reliable paused-history read in the retained One implementation. Local consent permits an attempt; it does not assert that Google history is unpaused. Google retains its own history setting, and explicit service denial closes reporting for that grant's current tracker. The candidate never calls pause/unpause or imports browser cookies. Authenticated TV metadata availability, account credit, paused-account behavior and appropriate permission for the undocumented interface remain live qualification questions. No historical self-hosted Nuvio progress is replayed.

The encrypted grant retains the owner's explicit history consent (default false) separately from Google settings. Consent follows the verified linked account across Web clients and provider refresh/restart, but a newly selected grant defaults off. A short-lived nonsecret grant binding changes on authorization replacement or restore, preventing an old browser playback from being attributed to a newly selected account. Local opt-out first invalidates every tracker for the profile, persists false, and returns success only after the save. A disk failure is reported to the caller; that process remains opted out and refuses to restore or use the older grant until durable revocation succeeds. Local opt-out never changes Google's global pause state.

The fixture-qualified route contract is:

- `status.capabilities.history` is false unless the flag, account transport and trusted media verifier are present. The authenticated status returns `historyConsent` and the current opaque `historyBinding`.
- `history-consent` with `enabled:true` and the current `historyBinding` explicitly opts the selected profile grant in. `enabled:false` revokes every active reporting session for the verified owner/profile UUID without requiring an unlocked PIN or valid link, and rotates the active grant binding so older video opens cannot resume reporting after another opt-in. Both return the new consent boolean and current binding if the grant is restored. The browser updates its account consent/binding state while retaining the original binding of any already-open playback.
- `history-start` takes `videoId`, `mediaSessionId`, `historyBinding`, `positionMs`, `durationMs`, `rate` and explicit `consent:true`, alongside normal verified account/profile request fields. The client captures the binding before opening the media, and invokes this only after actual media time has advanced. The provider independently requires trusted evidence of active, recent successful audio/video delivery for exactly the same owner/profile/video, then creates an opaque UUID handle and private playback nonce without crediting pre-handshake progress. Rebinding the same media closes its former reporter, generates a fresh nonce/sequence/baseline, and cannot be stopped by the old handle. Starts are bounded to eight per grant per minute. Browser, trusted-media and authenticated metadata durations may differ by up to 2500ms, with reporting clamped to the shortest verified duration. A generic metadata HTTP 403 affects that start only; stats denial and explicit account/history denial retain their stricter behavior.
- `history-update` takes `handle`, sequential integer `sequence` starting at one, observed `positionMs`, `rate`, `state` (playing, paused, seeking, buffering, ended), and `consent:true`. Only contiguous forward samples supported by monotonic server elapsed time and playback speed are eligible. The initial media proof establishes a bounded lease, allowing a legitimate buffered video to continue across a period with no new segment deliveries. Seek discontinuities, buffering, expired sessions, repeated sequence numbers, revoked consent and unplayed tail receive no credit. A confirmed first interval creates the account-specific record, then reports the exact interval. Ambiguous mutations close the session without replay. Results return the next sequence and accepted (transport acknowledged), ignored, or closed status.
- `history-stop` takes the handle and discards the session without a Google request. Disconnect, profile replacement and process restart also discard sessions. The transient lease expires with its media session and is bounded by the existing two-hour media TTL, independent of the seven-day video duration bound.

The `HistoryProtocol` fixture parses authenticated player response metadata only for the exact video and allowed HTTPS tracking paths, builds the fixed-host One playback/watchtime query with a private nonce, specifies only the observed interval, and never emits a synthetic `final=1`. A 2xx/empty reply is only a transport acknowledgement and is insufficient to verify account attribution.

For this candidate, mount the same separately generated 32–128 printable ASCII service-key secret (64 hexadecimal characters recommended, no newline) into the provider and private media service at `/run/secrets/onetube_media_internal_key`, both using `ONETUBE_MEDIA_INTERNAL_KEY_FILE`. The provider sends a bounded, authenticated proof request only to `http://media:8101/internal/onetube/history-proof` on the encrypted internal service overlay. Do not expose that path through the public Web proxy. Both account and media services must be upgraded together before enabling history reporting. The history start/update route has an additional two-request limiter so account browsing retains capacity, and every reporting request still revalidates profile ownership/link inside the existing per-profile lock.

## Private container candidate

Use the existing pinned JRE 21 Jammy base in `provider/Dockerfile`. The Dockerfile packages the already-tested distribution; it does not execute Gradle or fetch dependencies during image creation. Assemble a new staging context containing only `Dockerfile` and `lib/` from `provider/build/install/provider/`. The context must contain no grant data, secret files, local state, test artifacts, or working-tree credentials.

For a Linux build from the isolated provider checkout, the following local example makes an independently hashable image context:

```sh
context=$(mktemp -d)
cp provider/Dockerfile "$context/Dockerfile"
cp -a provider/build/install/provider/lib "$context/lib"
(cd "$context" && sha256sum Dockerfile lib/*)
docker build -t onetube-web-candidate:local "$context"
docker image inspect --format '{{.Id}}' onetube-web-candidate:local
```

If the build is from an exact committed revision, include its OCI revision label. If it includes reviewed but uncommitted changes, use the exact reviewed source and distribution/context hashes in the provenance record. The local image ID is a config digest. For a private registry deployment, record the registry manifest digest after pushing the exact reviewed image and select that immutable digest in the stack. The Dockerfile's pinned base digest is retained from the existing browse service.

This image listens on port 8099 as UID/GID 65534. The candidate deployment must set a read-only root filesystem, drop all capabilities, supply a bounded writable tmpfs at `/tmp`, and retain the existing direct-egress placement. Its only durable writable volume is an isolated `/data/grants` directory owned by UID/GID 65534 with mode 0700. Mount the separately managed 32-byte Docker secret at `/run/secrets/onetube_account_store_key`, readable by that service identity (UID/GID 65534, mode 0400). Keep a single replica with stop-first replacement because the encrypted grant store takes an exclusive file lock. Keep the existing guest provider, installed clients and their production routing independent.

For the private Web candidate, explicitly set:

```yaml
ONETUBE_ACCOUNT_ENABLED: "true"
ONETUBE_TV_CONFIG_SOURCE: "public-tv"
ONETUBE_ACCOUNT_STORE_ENABLED: "true"
ONETUBE_ACCOUNT_STORE_DIR: "/data/grants"
ONETUBE_ACCOUNT_STORE_KEY_FILE: "/run/secrets/onetube_account_store_key"
ONETUBE_ACCOUNT_LINK_SYNC_ENABLED: "true"
ONETUBE_ACCOUNT_WRITES_ENABLED: "false"
ONETUBE_ACCOUNT_HISTORY_ENABLED: "false"
ONETUBE_NATIVE_ENABLED: "false"
```

These flags keep account linkage on the already-deployed atomic sync RPC and leave actual YouTube mutations disabled until the separately reviewed live test. The runtime resolves the TV client application configuration lazily only when the user selects Connect Google. Do not publish the provider port or route account APIs through an anonymous public browse hostname. The private candidate's authenticated Web service should reverse-proxy the bounded guest and account routes over its internal service network. Disable request/access logging on the account path. `/health` verifies listener availability, while an authenticated `/onetube/v1/account/status` request for a proven profile verifies that the configured account adapter is available.
