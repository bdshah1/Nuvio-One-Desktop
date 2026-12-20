# OneTube provider trial

This headless Kotlin/JVM service adapts the upstream One Desktop SmartTube engine for the One iOS client. It binds to loopback by default and uses the existing home Nuvio account and unlocked profile to authorize signed-out public YouTube requests. The service retains short-lived continuation tokens in memory. The client uses its existing libmpv player for the returned media URLs.

## Local checks

Use JDK 21 and the included Gradle wrapper. The deterministic authorization test is separate from the live upstream probe.

```sh
./gradlew :provider:test --tests '*ProviderAuthTest' --tests '*MediaProbeTest' --tests '*PublicPlaybackDeadlineTest' :provider:installDist
./gradlew :provider:test --tests '*ProviderTrialTest'
```

The installed distribution is under `provider/build/install/provider/`. The server defaults to `127.0.0.1:8099`, with optional `ONETUBE_BIND`, `ONETUBE_PORT` and `ONETUBE_STATE_DIR` environment variables. Keep the state directory private. `/health` reports process availability.

For a permitted public video, run the headless resolution probe from the repository root, optionally passing an FFmpeg executable as the final argument to verify 30 seconds of decoding and a ten-second seek at 60 seconds:

```sh
java -cp "provider/build/install/provider/lib/*" home.nuvio.onetube.ProbeKt aqz-KE-bpKQ /path/to/ffmpeg
```

The probe emits status, resolution, range and decode measurements without signed URLs. Treat upstream authorization refusals as terminal.

All `/onetube/v1/` operations are POST requests with a Nuvio bearer token and publishable key plus a JSON `profile` field. Operations include `search` and `suggestions` with `query`, `playlist` with `playlistId`, `more` with `continuation`, `related` and `segments` with `videoId`, and `resolve` with `videoId` and optional `maxHeight`. Client response fields match the OneTube Kotlin models. Continuations expire after five minutes and belong to one account/profile. Media links are accepted only for approved HTTPS media hosts. Resolution has a 25-second response budget and the single engine worker retains its slot until an in-flight call finishes.

## Qualification status

Public search and one warmed 1080p split-track byte-range probe passed. A subsequent warmed lookup returned upstream HTTP 403 before FFmpeg could decode the media. Sustained playback, live HLS, seekability and LAN-to-cellular delivery require successful qualification. Keep the service isolated until these checks pass. No Google account tokens are required for the current trial.
