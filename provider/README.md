# OneTube provider trial

This headless Kotlin/JVM service adapts the upstream One Desktop SmartTube engine for the One iOS client. It binds to loopback by default. Public metadata browsing works for a local guest profile, while experimental native-media requests require a verified home Nuvio account and unlocked profile. The service retains short-lived continuation tokens in memory. The iOS client uses the official embedded player for qualified public playback.

## Local checks

Use JDK 21 and the included Gradle wrapper. The deterministic authorization test is separate from the live upstream probe.

```sh
./gradlew :provider:test --tests '*ProviderAuthTest' --tests '*MediaProbeTest' --tests '*PublicPlaybackDeadlineTest' :provider:installDist
./gradlew :provider:test --tests '*ProviderTrialTest'
```

The installed distribution is under `provider/build/install/provider/`. The server defaults to `127.0.0.1:8099`, with optional `ONETUBE_BIND`, `ONETUBE_PORT` and `ONETUBE_STATE_DIR` environment variables. Native media routes require the explicit local-trial flag `ONETUBE_NATIVE_ENABLED=true`; browse-only is the default. Keep the state directory private. `/health` reports process availability.

For a permitted public video, run the headless resolution probe from the repository root, optionally passing an FFmpeg executable as the final argument to verify 30 seconds of decoding and a ten-second seek at 60 seconds:

```sh
java -cp "provider/build/install/provider/lib/*" home.nuvio.onetube.ProbeKt aqz-KE-bpKQ /path/to/ffmpeg
```

The probe emits status, resolution, range and decode measurements without signed URLs. Treat upstream authorization refusals as terminal.

The `/onetube/v1/guest/` POST routes take a pseudonymous local installation header `X-OneTube-Guest` and JSON `profile`. Public operations are `home`, `feed` with `section`, `search` and `suggestions` with `query`, `channel` with `channelId`, `playlist` with `playlistId`, `more` with `continuation`, and `related` with `videoId`. The authenticated `/onetube/v1/` routes require a verified bearer and publishable key. `segments` and `resolve` are disabled in the browse-only deployment. Client response fields match the OneTube Kotlin models. Continuations expire after five minutes and are scoped to the requesting guest or account/profile. Requests are bounded and the single engine worker retains its slot until an in-flight call finishes.

## Qualification status

Public guest Live (17 cards) and search (20 cards) passed locally and in the Linux browse-only service. Signed-out Home may be empty, so the client offers the public Live feed. One warmed 1080p split-track byte-range probe passed; later Lookups returned upstream HTTP 403 before FFmpeg decode. Sustained native playback, live HLS, seekability and LAN-to-cellular delivery require separate qualification. The existing home hostname exposes only guest metadata routes. No Google account tokens are required.
