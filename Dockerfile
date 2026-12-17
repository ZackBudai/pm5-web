# pm5_web: the Proxmark3 client (headless, with Python scripting) plus the
# pm5_web companion script, run in remote mode behind an HTTPS reverse proxy.

ARG DEBIAN_TAG=bookworm-slim

# ---- build the proxmark3 client --------------------------------------------
FROM debian:${DEBIAN_TAG} AS build

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential pkg-config git ca-certificates \
        python3-dev libbz2-dev liblz4-dev zlib1g-dev libreadline-dev \
    && rm -rf /var/lib/apt/lists/*

# Branch, tag or commit of https://github.com/RfidResearchGroup/proxmark3
ARG PM3_REPO=https://github.com/RfidResearchGroup/proxmark3.git
ARG PM3_REF=master

WORKDIR /src
RUN git clone --filter=blob:none "$PM3_REPO" proxmark3 \
    && git -C proxmark3 checkout "$PM3_REF" \
    && git -C proxmark3 log -1 --format='proxmark3 %h %cd' > /src/pm3-version

# Build through the top-level Makefile: it writes the platform cache the
# client Makefile checks. PLATFORM=PM5 makes the client default to a PM5.
RUN make -C proxmark3 client -j"$(nproc)" PLATFORM=PM5 \
        SKIPQT=1 SKIPBT=1 SKIPGD=1 FORCEPYTHON=1 \
    && rm -rf proxmark3/client/obj

COPY pm5_web.py proxmark3/client/pyscripts/pm5_web.py

# ---- runtime ---------------------------------------------------------------
FROM debian:${DEBIAN_TAG}

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 libpython3.11 libbz2-1.0 liblz4-1 zlib1g libreadline8 tini \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /src/proxmark3/client /opt/proxmark3/client
COPY --from=build /src/pm3-version /opt/proxmark3/VERSION

# fail the build now rather than at start-up if a shared library is missing
RUN if ldd /opt/proxmark3/client/proxmark3 | grep "not found"; then exit 1; fi

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh

# Runs as this user by default; Pterodactyl runs it as its own uid with
# HOME=/home/container, which also works (nothing in /opt is written to).
RUN useradd --create-home --home-dir /home/pm3 --uid 10001 pm3
USER pm3
ENV HOME=/home/pm3 \
    PM5_WEB_BEHIND_PROXY=1

WORKDIR /opt/proxmark3/client
EXPOSE 8765

# tini forwards SIGINT/SIGTERM so the server stops cleanly.
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/docker-entrypoint.sh"]

# PM5_WEB_PASSWORD must be set (see .env.example). stdin is not a TTY in the
# container, so the script keeps serving until the container is stopped.
CMD ["./proxmark3", "-c", "script run pm5_web --host 0.0.0.0 --port 8765 --remote --behind-proxy"]
