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
