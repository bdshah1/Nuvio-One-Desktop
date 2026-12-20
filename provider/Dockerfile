# Build context: this Dockerfile and the reviewed provider/build/install/provider/lib/ directory.
FROM eclipse-temurin:21-jre-jammy@sha256:c49679030e6d840bd2ec87f6f0fe4bef44f788db4b80128c2b09f71563aa1a7f
WORKDIR /app
COPY lib/ /app/lib/
RUN install -d -o 65534 -g 65534 -m 0700 /data/grants
USER 65534:65534
ENV ONETUBE_BIND=0.0.0.0 \
    ONETUBE_PORT=8099 \
    ONETUBE_STATE_DIR=/tmp/onetube \
    ONETUBE_NATIVE_ENABLED=false \
    ONETUBE_ACCOUNT_ENABLED=false \
    ONETUBE_TV_CONFIG_SOURCE=public-tv \
    ONETUBE_ACCOUNT_STORE_ENABLED=false \
    ONETUBE_ACCOUNT_STORE_DIR=/data/grants \
    ONETUBE_ACCOUNT_STORE_KEY_FILE=/run/secrets/onetube_account_store_key \
    ONETUBE_ACCOUNT_LINK_SYNC_ENABLED=false \
    ONETUBE_ACCOUNT_WRITES_ENABLED=false \
    ONETUBE_ACCOUNT_HISTORY_ENABLED=false
EXPOSE 8099
HEALTHCHECK --interval=15s --timeout=5s --retries=3 CMD bash -c 'exec 3<>/dev/tcp/127.0.0.1/8099; printf "GET /health HTTP/1.0\r\n\r\n" >&3; read -r status <&3; [[ "$status" == *" 200 "* ]]'
ENTRYPOINT ["java", "-Xmx192m", "-XX:MaxMetaspaceSize=128m", "-Duser.home=/tmp", "-cp", "/app/lib/*", "home.nuvio.onetube.ServerKt"]
