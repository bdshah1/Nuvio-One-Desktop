# OneTube provider trial

This headless Kotlin/JVM service adapts the upstream One Desktop SmartTube engine for the One iOS client. It binds to loopback by default and uses the existing home Nuvio account and unlocked profile to authorize signed-out public YouTube requests. The service retains short-lived continuation tokens in memory. The client uses its existing libmpv player for the returned media URLs.

## Local checks

Use JDK 21 and the included Gradle wrapper. The deterministic authorization test is separate from the live upstream probe.

```sh
./gradlew :provider:test --tests '*ProviderAuthTest' :provider:installDist
./gradlew :provider:test --tests '*ProviderTrialTest'
```

The installed distribution is under `provider/build/install/provider/`. The server defaults to `127.0.0.1:8099`, with optional `ONETUBE_BIND`, `ONETUBE_PORT` and `ONETUBE_STATE_DIR` environment variables. Keep the state directory private. `/health` reports process availability.

All `/onetube/v1/` operations are POST requests with a Nuvio bearer token and publishable key plus a JSON `profile` field. Operations include `search` and `suggestions` with `query`, `playlist` with `playlistId`, `more` with `continuation`, `related` and `segments` with `videoId`, and `resolve` with `videoId` and optional `maxHeight`. Client response fields match the OneTube Kotlin models. Continuations expire after five minutes and belong to one account/profile. Media links are accepted only for approved HTTPS media hosts. Resolution has a 25-second response budget and the single engine worker retains its slot until an in-flight call finishes.

## Qualification status

Public search and a first split-track byte-range probe passed. Subsequent format resolution and repeat range reads failed upstream. Sustained playback, live HLS, seekability and LAN-to-cellular delivery require successful qualification. Keep the service isolated until these checks pass. No Google account tokens are required for the current trial.
