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

## Offline account watch-history proof

The pinned One Desktop `YouTubeEngine.updateHistoryPosition` calls `YouTubeMediaItemService.updateHistoryPosition`. Its `FormatInfoWrapper.syncWithAuthInfoIfNeeded` requests signed-in video metadata using the engine's `TV_DOWNGRADED` client, version `5.20260901`; `VideoInfo.parseTrackingParams` extracts the watchtime URL's `ei`, `vm`, and `of`. Its singleton `TrackingService` creates a playback record and then reports a watchtime range using a playback nonce from singleton `AppService`. Those global account and nonce objects cannot serve an isolated multi-user Web account service. One's public media resolution plus authenticated metadata is conceptually compatible, subject to obtaining valid selected-account tracking metadata. The retained SmartTubeIOS source also describes a WEB-authenticated tracking-URL request with optional Bearer fallback; its TV 7.x tracking metadata and actual credit were reported inconsistently. Neither establishes that the current Web grant provides credited history reporting.

The local test adapter implements the scoped contract without executing a Google tracking request. An independent `ONETUBE_ACCOUNT_HISTORY_ENABLED` flag defaults off. Even when set, the actual TV transport advertises no tracking capability and no trusted media verifier is configured. The existing public relay does not attest media delivery to this account provider. Google has no supported public history-write API or reliable paused-history read in the retained One implementation. Permission for the undocumented tracking interface, authenticated TV metadata availability, the account's paused-history behavior, and actual Google History acceptance all require separate qualification. The adapter does not import browser cookies or send tracking pings, alter paused-history settings, or replay existing self-hosted Nuvio progress.

The fixture-qualified route contract is:

- `status.capabilities.history` is false unless the flag, qualified transport and trusted media verifier are present.
- `history-start` takes `videoId`, `mediaSessionId`, `positionMs`, `durationMs`, `rate` and explicit `consent:true`, alongside normal verified account/profile request fields. The client invokes this only after actual media time has advanced. The provider independently requires trusted evidence of active, recent media delivery for the same owner/profile/video, then creates an opaque UUID handle and private playback nonce, without crediting pre-handshake progress. A paused or unverified account policy yields `paused` or `unavailable`.
- `history-update` takes `handle`, sequential integer `sequence` starting at one, observed `positionMs`, `rate`, `state` (playing, paused, seeking, buffering, ended), and `consent:true`. Only contiguous forward samples supported by monotonic server elapsed time and playback speed are eligible. Seek discontinuities, buffering, expired proof, repeated sequence numbers, paused/unknown history and unplayed tail receive no credit. A confirmed first interval creates the account-specific record, then reports the exact interval. Ambiguous mutations close the session without replay. Results return the next sequence and accepted, ignored, or closed status.
- `history-stop` takes the handle and discards the session without a Google request. Disconnect, profile replacement and process restart also discard sessions. The transient session lifetime is at most 90 minutes, independent of the seven-day media duration bound.

The pure `HistoryProtocol` fixture parses authenticated player response metadata only for the exact video and allowed HTTPS tracking paths, builds the fixed-host One playback/watchtime query with a private nonce, specifies only the observed interval, and never emits a synthetic `final=1`. A 2xx/empty reply is only a transport acknowledgement and is insufficient to verify account attribution. The current production implementation intentionally has no HTTP tracking execution.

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
