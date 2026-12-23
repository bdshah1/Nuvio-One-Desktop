FROM python:3.13.17-slim-bookworm@sha256:e32be0e55814a08977501ca863271d9bd02443710db8f2afaf8372e2c4508530 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONNOUSERSITE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    YTDLP_NO_PLUGINS=1 \
    ONETUBE_MEDIA_BIND=127.0.0.1 \
    ONETUBE_MEDIA_PORT=8101

WORKDIR /app
COPY requirements.txt ./
RUN test -s /etc/ssl/certs/ca-certificates.crt \
    && python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.txt

FROM base AS tested
COPY chapters.py storyboard.py resolve.py media_service.py test_media_service.py ./
RUN python -m unittest -q

FROM base AS runtime
COPY --from=tested /app/chapters.py /app/storyboard.py /app/resolve.py /app/media_service.py ./

USER 65532:65532
EXPOSE 8101
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import http.client, os, sys; c=http.client.HTTPConnection('127.0.0.1', int(os.environ.get('ONETUBE_MEDIA_PORT','8101')), timeout=3); c.request('GET','/onetube/web/media/healthz'); sys.exit(0 if c.getresponse().status==200 else 1)"]
ENTRYPOINT ["python", "/app/media_service.py"]
