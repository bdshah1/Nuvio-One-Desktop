FROM python:3.13.17-slim-bookworm@sha256:e32be0e55814a08977501ca863271d9bd02443710db8f2afaf8372e2c4508530 AS base

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 HOME=/tmp TMPDIR=/tmp \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt YTDLP_NO_PLUGINS=1 \
    MUSIC_BIND=127.0.0.1 MUSIC_PORT=8102 MUSIC_STAGING=/downloads

WORKDIR /app
COPY web-music/requirements*.txt ./
ARG WITH_SPOTIFY=0
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && if [ "$WITH_SPOTIFY" = 1 ]; then requirements=requirements-spotify.txt; else requirements=requirements.txt; fi \
    && python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r "$requirements" \
    && mkdir /downloads && chown 65532:65532 /downloads

FROM base AS tested
COPY web-media/resolve.py web-media/media_service.py web-media/chapters.py web-media/storyboard.py ./
COPY web-music/catalog.py web-music/youtube_download.py web-music/music_service.py web-music/spotify_import.py web-music/cast_service.py web-music/ha_dlna.py web-music/cast_range.py web-music/cast_sources.py web-music/cast_audio.py web-music/retained_music.py web-music/voice_service.py web-music/playlist_library.py web-music/shared_music.py web-music/test_cast_service.py web-music/test_music_service.py web-music/test_voice_service.py web-music/test_playlist_library.py web-music/test_shared_music.py ./
USER 65532:65532
RUN MUSIC_TEST_FFMPEG=ffmpeg MUSIC_TEST_FFPROBE=ffprobe python -m unittest -v test_music_service test_cast_service test_voice_service test_playlist_library test_shared_music

FROM base AS runtime
COPY --from=tested /app/resolve.py /app/media_service.py /app/chapters.py /app/storyboard.py /app/catalog.py /app/youtube_download.py /app/music_service.py /app/spotify_import.py /app/cast_service.py /app/ha_dlna.py /app/cast_range.py /app/cast_sources.py /app/cast_audio.py /app/retained_music.py /app/voice_service.py /app/playlist_library.py /app/shared_music.py ./
USER 65532:65532
EXPOSE 8102 8103
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import http.client, os, sys; c=http.client.HTTPConnection('127.0.0.1', int(os.environ.get('MUSIC_PORT','8102')), timeout=3); c.request('GET','/music/web/healthz'); sys.exit(0 if c.getresponse().status==200 else 1)"]
ENTRYPOINT ["python", "/app/music_service.py"]
