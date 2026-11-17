# syntax=docker/dockerfile:1.19@sha256:b6afd42430b15f2d2a4c5a02b919e98a525b785b1aaff16747d2f623364e39b6
# The syntax line must stay first. COPY --exclude below needs dockerfile frontend 1.19 or later
# (1.17 and 1.18 reject the flag). The digest pins the frontend that builds every image; when
# you change the tag, update the digest with it (docker buildx imagetools inspect <tag>).
# Python 3.12 in every image (all four FROM lines, and the site-packages paths below). 3.10 reached
# end of life on 2026-10-01 and gets no more security fixes; CPython fixes such as CVE-2026-115557
# ship for 3.11 and later only, and dnspython 2.9 (CVE-2026-114605) needs 3.11. opal-server's
# python_requires (<3.13: its tests run on 3.11 and 3.12 only) rules out 3.13. opal-server
# supports 3.11 and 3.12, opal-client and opal-common 3.11 to 3.13; 0.10 dropped 3.10.
# The Debian images are on Debian 13 (trixie), which gets security fixes that 12 (bookworm) no
# longer gets for many packages; the paths, the opal user and the apt toolchain are as on 12, so
# an image built FROM these keeps working.
# BUILD STAGE ---------------------------------------
# split this stage to save time and reduce image size
# ---------------------------------------------------
FROM python:3.12-trixie AS build-stage
# from now on, work in the /app directory
WORKDIR /app/
# Layer dependency install (for caching)
COPY ./packages/requirements.txt ./base_requires.txt
COPY ./packages/opal-common/requirements.txt ./common_requires.txt
COPY ./packages/opal-client/requirements.txt ./client_requires.txt
COPY ./packages/opal-server/requirements.txt ./server_requires.txt
# install python deps. setuptools is installed explicitly, at packages/requirements.txt's floor or
# newer, since the python:3.12 base images ship none.
# Capped at the major: the images still install OPAL with the deprecated `setup.py install`, so
# a new setuptools major could break an unchanged rebuild (82 already dropped pkg_resources).
RUN pip install --no-cache-dir --upgrade pip 'setuptools>=84.1.0,<85' && pip install --no-cache-dir -r ./base_requires.txt -r ./common_requires.txt -r ./client_requires.txt -r ./server_requires.txt

# COMMON IMAGE --------------------------------------
# ---------------------------------------------------
FROM python:3.12-slim-trixie AS common

# copy libraries from build stage (This won't copy redundant libraries we used in build-stage)
# also remove the default python site-packages that has older versions of packages that won't be overridden
RUN rm -r /usr/local/lib/python3.12/site-packages
COPY --from=build-stage /usr/local /usr/local

# Add non-root user (with home dir at /opal)
RUN useradd -m -b / -s /bin/bash opal
WORKDIR /opal
# Settings files: OPAL reads a .env or settings.ini from OPAL_CONFIG_FILE_DIR, here /etc/opal,
# which root owns and the opal user cannot write; not from /opal, opal's home and the working
# directory, which the server writes to. Mount your settings file at /etc/opal/.env (or
# /etc/opal/settings.ini, which wins); the image ships an empty /etc/opal/.env so that a container
# without one starts. A file left in /opal is not read, and the startup log says so.
RUN mkdir -p /etc/opal && touch /etc/opal/.env && chmod 0755 /etc/opal && chmod 0644 /etc/opal/.env
ENV OPAL_CONFIG_FILE_DIR=/etc/opal

# copy wait-for script (create link at old path to maintain backward compatibility)
COPY scripts/wait-for.sh .
RUN chmod +x ./wait-for.sh
RUN ln -s /opal/wait-for.sh /usr/wait-for.sh

# netcat (nc) is used by the wait-for.sh script.
# ca-certificates is listed to UPGRADE it: the base image's copy trusts the compromised
# eMudhra CAs (CVE-2026-111943), fixed in 20250419+deb13u1 from trixie-security. apt
# cannot express a floor, so the version is checked right after the install: a mirror or
# sources list without trixie-security fails here, naming the cause.
# check_trust_store.py fails the build if this or certifi's bundle still trusts them; it runs
# after every step that installs OS packages, and stays in the image for re-checking it.
COPY scripts/check_trust_store.py .
# apt-get upgrade picks up Debian security updates the base image predates (openssl, for one)
RUN apt-get update && apt-get upgrade -y && apt-get install -y netcat-traditional jq wget ca-certificates && apt-get clean && \
  v="$(dpkg-query -W -f='${Version}' ca-certificates)" && \
  { dpkg --compare-versions "$v" ge '20250419+deb13u1' || \
    { echo "ca-certificates $v is below 20250419+deb13u1 (CVE-2026-111943): is trixie-security reachable?" >&2; exit 1; }; } && \
  python check_trust_store.py

# copy startup script (create link at old path to maintain backward compatibility)
COPY ./scripts/start.sh .
RUN chmod +x ./start.sh
RUN ln -s /opal/start.sh /start.sh
# copy gunicorn_config
COPY ./scripts/gunicorn_conf.py .
# copy app code

COPY ./README.md .
# The packages without their tests, which no image runs. --exclude as well as .dockerignore: a
# build from a Git context (docker build <git-url>) skips .dockerignore.
COPY --exclude=**/tests ./packages ./packages/
# install the opal-common package
RUN cd ./packages/opal-common && python setup.py install
# Make sure scripts in .local are usable:
ENV PATH=/opal:/root/.local/bin:$PATH
# With OPAL_ENABLE_DATADOG_APM, start.sh runs gunicorn under ddtrace-run. ddtrace 4 traces every
# websocket message by default (3.x did not), which would turn each pub/sub update into spans.
# Keep the 3.x behaviour; set it to true to opt in. configure_apm applies the same default.
ENV DD_TRACE_WEBSOCKET_MESSAGES_ENABLED=false
# run gunicorn
CMD ["./start.sh"]


# STANDALONE IMAGE ----------------------------------
# ---------------------------------------------------
FROM common AS client-standalone
# uvicorn config ------------------------------------
# install the opal-client package
RUN cd ./packages/opal-client && python setup.py install

# WARNING: do not change the number of workers on the opal client!
# only one worker is currently supported for the client.

# number of uvicorn workers
ENV UVICORN_NUM_WORKERS=1
# uvicorn asgi app
ENV UVICORN_ASGI_APP=opal_client.main:app
# uvicorn port
ENV UVICORN_PORT=7000
# disable inline OPA
ENV OPAL_INLINE_OPA_ENABLED=false

# expose opal client port
EXPOSE 7000
USER opal

RUN mkdir -p /opal/backup
VOLUME /opal/backup


# IMAGE to extract OPA from official image ----------
# ---------------------------------------------------
# The extractor stages' Alpine is pinned by version and by digest (the multi-arch index of
# alpine:3.24.4); change both together.
FROM alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS opa-extractor
USER root

RUN apk update && apk add skopeo tar
WORKDIR /opal

# copy opa from official docker image. `opa_image` / `opa_tag` are documented build
# args (#322) for supplying your own OPA image, so this stays a skopeo copy rather than
# a `FROM`. `--override-arch` picks the TARGET architecture explicitly, so the binary
# is right for arm64 even if this stage ever runs on the build host's platform.
#
# 1.22.3 (built with Go 1.27.3): the first OPA release with klauspost/compress 1.20.2 or later
# (CVE-2026-116591), which 1.21.4 lacked. It still links golang.org/x/net 0.60.0
# (CVE-2026-78661, fixed in 0.62; no OPA release has it yet) and Go 1.27.3 (CVE-2026-97054,
# fixed in OPA 1.22.4, released 2026-11-12 and not yet 7 days old when this was chosen).
# Was 1.21.4; before that 1.9.0. OPA 1.19-1.22 tightened the compiler, so a policy that
# compiled on an older OPA can be rejected at load time: see
# documentation/docs/tutorials/opa-version-migration.mdx ("OPA bundled in the client image").
#
# The default is pinned by digest (the multi-arch index of `${opa_image}:${opa_tag}`).
# When you override opa_image or opa_tag, pass the new image's digest as opa_digest, or an
# empty opa_digest to take the tag as it resolves.
ARG opa_image=openpolicyagent/opa
ARG opa_tag=1.22.3-static
ARG opa_digest=sha256:a6ccb6e0cc91b2d1807b1b65a844b189249b9ab33d126e0bca30c0cf43b0ae07
ARG TARGETARCH
RUN src="docker://${opa_image}:${opa_tag}" && \
  if [ -n "${opa_digest}" ]; then \
    skopeo inspect --raw "${src}" > manifest.json && \
    got="sha256:$(sha256sum manifest.json | cut -d' ' -f1)" && \
    { [ "${got}" = "${opa_digest}" ] || { echo "${opa_image}:${opa_tag} is ${got}, expected ${opa_digest}; pass --build-arg opa_digest=<digest> (or an empty one) when overriding opa_image or opa_tag" >&2; exit 1; }; } && \
    src="docker://${opa_image}@${opa_digest}"; \
  fi && \
  skopeo copy --override-arch "${TARGETARCH}" "${src}" docker-archive:./image.tar && \
  mkdir image && tar xf image.tar -C ./image && cat image/*.tar | tar xf - -C ./image -i && \
  find image/ -name "opa*" -type f -executable -print0 | xargs -0 -I "{}" cp {} ./opa && chmod 755 ./opa && \
  rm -rf image image.tar manifest.json


# OPA CLIENT IMAGE ----------------------------------
# Using standalone image as base --------------------
# ---------------------------------------------------
FROM client-standalone AS client

# Temporarily move back to root for additional setup
USER root

# copy opa from opa-extractor
COPY --from=opa-extractor /opal/opa ./opa

# enable inline OPA
ENV OPAL_INLINE_OPA_ENABLED=true
ENV OPAL_INLINE_OPA_EXEC_PATH=/opal/opa
# expose opa port
EXPOSE 8181
USER opal

# EOPA BINARY DOWNLOAD STAGE ------------------------
# ---------------------------------------------------
FROM alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS eopa-extractor
USER root

# Install download dependencies
RUN apk add --no-cache wget

# Set working directory
WORKDIR /download

# Download the pre-built EOPA binary for the target architecture, checked against
# the release's own checksums.txt. Bump the tag and both sums together.
#
# v1.45.1 is the LAST EOPA release: open-policy-agent/eopa is archived upstream,
# so nothing newer will ship. That binary is built with go1.25.4 on OPA v1.10.1 and
# bundles jackc/pgx/v5 v5.7.6, so in the EOPA client image these stay unfixed for
# good: every pgx advisory fixed after 5.7.6 (5.9.x and later), every Go stdlib CVE
# fixed after 1.25.4, and every OPA server fix after 1.10.1 (e.g. 1.11.1's gzip-header
# memory exhaustion, 1.19.0's Compile API fix). The EOPA images are deprecated: 0.10 still
# publishes them and a later release drops them; the release notes and the user docs, where
# they offer opal-client-eopa, say so.
ARG eopa_tag=v1.45.1
ARG EOPA_SHA256_x86_64=588ba9c7149b74ba0c497293615abca2aef668c29dbdef7cfe8a449829bf83fe
ARG EOPA_SHA256_arm64=1e8ed5b4f97d133f932a0af98656136f2ecda9bfdc68c82b3c63a999a43345d4
ARG TARGETARCH
RUN case "${TARGETARCH}" in \
        "amd64") EOPA_ARCH="x86_64"; EOPA_SHA256="${EOPA_SHA256_x86_64}" ;; \
        "arm64") EOPA_ARCH="arm64"; EOPA_SHA256="${EOPA_SHA256_arm64}" ;; \
        *) echo "Unsupported architecture: ${TARGETARCH}" && exit 1 ;; \
    esac && \
    echo "Downloading EOPA ${eopa_tag} for Linux_${EOPA_ARCH}" && \
    wget -O eopa "https://github.com/open-policy-agent/eopa/releases/download/${eopa_tag}/eopa_Linux_${EOPA_ARCH}" && \
    echo "${EOPA_SHA256}  eopa" | sha256sum -c - && \
    chmod +x eopa

# EOPA CLIENT IMAGE ---------------------------------
# Using standalone image as base --------------------
# ---------------------------------------------------
FROM client-standalone AS client-eopa

# Temporarily move back to root for additional setup
USER root

# copy eopa from eopa-extractor
COPY --from=eopa-extractor /download/eopa ./eopa

# enable inline EOPA
ENV OPAL_POLICY_STORE_TYPE=OPA
ENV OPAL_INLINE_OPA_ENABLED=true
ENV OPAL_INLINE_OPA_EXEC_PATH=/opal/eopa
# expose eopa port (same as OPA)
EXPOSE 8181
USER opal

# CEDAR CLIENT IMAGE --------------------------------
# Using standalone image as base --------------------
# ---------------------------------------------------
# Extract the Cedar Agent binary from the existing image
# CEDAR AGENT DOWNLOAD STAGE -----------------------
# Stage to locate and extract the cedar-agent binary. Pinned by digest (the multi-arch index of
# permitio/cedar-agent:0.2.1); change it with the tag.
FROM permitio/cedar-agent:0.2.1@sha256:82779700b9d6f24398c68fb2000a482e169e1cee472844d8e94be5063b29598c AS cedar-extractor

FROM client-standalone AS client-cedar

# Temporarily move back to root for additional setup
USER root

COPY --from=cedar-extractor /agent/cedar-agent /bin/cedar-agent
RUN chmod +x /bin/cedar-agent

# enable inline Cedar agent
ENV OPAL_POLICY_STORE_TYPE=CEDAR
ENV OPAL_INLINE_CEDAR_ENABLED=true
ENV OPAL_INLINE_CEDAR_EXEC_PATH=/bin/cedar-agent
ENV OPAL_INLINE_CEDAR_CONFIG='{"addr": "0.0.0.0:8180"}'
ENV OPAL_POLICY_STORE_URL=http://localhost:8180
# expose cedar port
EXPOSE 8180
USER opal

# SERVER IMAGE --------------------------------------
# ---------------------------------------------------
FROM common AS server

RUN apt-get update && apt-get install -y openssh-client git && apt-get clean && \
  python check_trust_store.py
# --system, for every user: the server runs as opal, and --global would set it for root only.
RUN git config --system core.symlinks false # Mitigate CVE-2024-32002

USER opal

# Trust the POLICY REPO HOST's ssh host keys -------
# opal tracks a remote (git) repository and fetches policy (e.g rego) from it. If the policy
# repo uses an ssh url scheme, ssh to its host (i.e: github.com) asks whether to trust the
# host's key unless the key is in ~/.ssh/known_hosts:
#   The authenticity of host 'github.com (192.30.252.131)' can't be established.
#   Are you sure you want to continue connecting (yes/no)?
# With the build arg TRUST_POLICY_REPO_HOST_SSH_FINGERPRINT=true (default), /opal/.ssh/known_hosts
# holds the keys of the host the build arg POLICY_REPO_HOST names. For github.com (default) they
# are the keys GitHub publishes, from scripts/github_known_hosts (its test checks them against
# GitHub's published fingerprints); no build scans them. For any other host the build scans its
# keys with ssh-keyscan, trusting what the build's network answers.
ARG TRUST_POLICY_REPO_HOST_SSH_FINGERPRINT="true"
ARG POLICY_REPO_HOST="github.com"

RUN --mount=type=bind,source=scripts/github_known_hosts,target=/tmp/github_known_hosts \
  if [ "$TRUST_POLICY_REPO_HOST_SSH_FINGERPRINT" = "true" ] ; then \
    mkdir -p ~/.ssh && \
    chmod 0700 ~/.ssh && \
    if [ "$POLICY_REPO_HOST" = "github.com" ] ; then \
      cp /tmp/github_known_hosts ~/.ssh/known_hosts ; \
    else \
      ssh-keyscan -t ed25519,ecdsa,rsa "$POLICY_REPO_HOST" >> ~/.ssh/known_hosts ; \
    fi ; \
  fi

USER root

# install the opal-server package
RUN cd ./packages/opal-server && python setup.py install

# uvicorn config ------------------------------------

# number of uvicorn workers
ENV UVICORN_NUM_WORKERS=1
# uvicorn asgi app
ENV UVICORN_ASGI_APP=opal_server.main:app
# uvicorn port
ENV UVICORN_PORT=7002

# opal configuration --------------------------------
# if you are not setting OPAL_DATA_CONFIG_SOURCES for some reason,
# override this env var with the actual public address of the server
# container (i.e: if you are running in docker compose and the server
# host is `opalserver`, the value will be: http://opalserver:7002/policy-data)
# `host.docker.internal` value will work better than `localhost` if you are
# running dockerized opal server and client on the same machine
ENV OPAL_ALL_DATA_URL=http://host.docker.internal:7002/policy-data
# Use fixed path for the policy repo - so new leader would use the same directory without re-cloning it.
# That's ok when running in docker and fs is ephemeral (repo in a bad state would be fixed by restarting container).
ENV OPAL_POLICY_REPO_REUSE_CLONE_PATH=true

# expose opal server port
EXPOSE 7002
USER opal

# ===================== ALPINE VARIANTS =====================
# BUILD STAGE (ALPINE) --------------------------------------
# -----------------------------------------------------------
FROM python:3.12-alpine AS build-stage-alpine
# The libgit2 source the build compiles, checked against its sha256 (of GitHub's archive of the
# tag); change both together. 1.9.7 is the libgit2 that opal-server's pygit2 (1.21) bundles: pip
# installs pygit2's musllinux wheel, with its own copy, and builds against this one only when it
# falls back to pygit2's source.
ARG LIBGIT2_VERSION=1.9.7
ARG LIBGIT2_SHA256=1a4fbe7589e814777ae76b64734ad80f4ecad22cd33a22682a2aaea4ae5375e7
WORKDIR /app/
RUN apk add --no-cache \
  bash \
  build-base \
  musl-dev \
  libffi-dev \
  openssl-dev \
  pkgconfig \
  cmake \
  libssh2-dev \
  http-parser-dev \
  linux-headers \
  git \
  openssh-client \
  jq \
  wget
RUN wget -O /tmp/libgit2.tar.gz https://github.com/libgit2/libgit2/archive/refs/tags/v${LIBGIT2_VERSION}.tar.gz && \
  echo "${LIBGIT2_SHA256}  /tmp/libgit2.tar.gz" | sha256sum -c - && \
  tar -xzf /tmp/libgit2.tar.gz -C /tmp && \
  cd /tmp/libgit2-${LIBGIT2_VERSION} && \
  cmake -S . -B build \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX=/usr/local \
    -DBUILD_SHARED_LIBS=ON \
    -DBUILD_TESTS=OFF \
    -DUSE_SSH=ON && \
  cmake --build build --config Release --target install && \
  rm -rf /tmp/libgit2*
COPY ./packages/requirements.txt ./base_requires.txt
COPY ./packages/opal-common/requirements.txt ./common_requires.txt
COPY ./packages/opal-client/requirements.txt ./client_requires.txt
COPY ./packages/opal-server/requirements.txt ./server_requires.txt
# setuptools installed explicitly, as in build-stage above
RUN pip install --no-cache-dir --upgrade pip 'setuptools>=84.1.0,<85' && pip install --no-cache-dir -r ./base_requires.txt -r ./common_requires.txt -r ./client_requires.txt -r ./server_requires.txt

# COMMON IMAGE (ALPINE) -------------------------------------
# -----------------------------------------------------------
FROM python:3.12-alpine AS common-alpine
RUN rm -r /usr/local/lib/python3.12/site-packages || true
COPY --from=build-stage-alpine /usr/local /usr/local
# apk upgrade picks up Alpine security updates the base image predates (zlib, for one)
RUN apk upgrade --no-cache
RUN adduser -D -h /opal -s /bin/bash opal && apk add --no-cache bash netcat-openbsd jq wget
# Settings files are read from /etc/opal, as in the common stage above.
RUN mkdir -p /etc/opal && touch /etc/opal/.env && chmod 0755 /etc/opal && chmod 0644 /etc/opal/.env
ENV OPAL_CONFIG_FILE_DIR=/etc/opal
RUN apk add --no-cache libssh2 http-parser
WORKDIR /opal
# Floors ca-certificates and ca-certificates-bundle at 20261020-r0, which drops the root of the
# compromised eMudhra CAs (CVE-2026-111943). Declared to apk, so a stale index fails here with
# apk's own version error, and /etc/apk/world keeps the floor for any later `apk add`. Both
# packages are named: `apk add --upgrade ca-certificates` alone leaves -bundle behind.
# check_trust_store.py fails the build if they or certifi's bundle still trust the CAs.
COPY scripts/check_trust_store.py .
RUN apk add --no-cache 'ca-certificates>=20261020-r0' 'ca-certificates-bundle>=20261020-r0' && \
  python check_trust_store.py
COPY scripts/wait-for.sh .
RUN chmod +x ./wait-for.sh
RUN ln -s /opal/wait-for.sh /usr/wait-for.sh
COPY ./scripts/start.sh .
RUN chmod +x ./start.sh
RUN ln -s /opal/start.sh /start.sh
COPY ./scripts/gunicorn_conf.py .
COPY ./README.md .
# The packages without their tests, as in the common stage above
COPY --exclude=**/tests ./packages ./packages/
RUN cd ./packages/opal-common && python setup.py install
ENV PATH=/opal:/root/.local/bin:$PATH
# With OPAL_ENABLE_DATADOG_APM, start.sh runs gunicorn under ddtrace-run. ddtrace 4 traces every
# websocket message by default (3.x did not), which would turn each pub/sub update into spans.
# Keep the 3.x behaviour; set it to true to opt in. configure_apm applies the same default.
ENV DD_TRACE_WEBSOCKET_MESSAGES_ENABLED=false
CMD ["./start.sh"]


# STANDALONE IMAGE (ALPINE) ---------------------------------
# -----------------------------------------------------------
FROM common-alpine AS client-standalone-alpine
RUN cd ./packages/opal-client && python setup.py install
ENV UVICORN_NUM_WORKERS=1
ENV UVICORN_ASGI_APP=opal_client.main:app
ENV UVICORN_PORT=7000
ENV OPAL_INLINE_OPA_ENABLED=false
EXPOSE 7000
USER opal
RUN mkdir -p /opal/backup
VOLUME /opal/backup


# OPA CLIENT IMAGE (ALPINE) -------------------------
# Using standalone image as base --------------------
# ---------------------------------------------------
FROM client-standalone-alpine AS client-alpine
USER root
COPY --from=opa-extractor /opal/opa ./opa
ENV OPAL_INLINE_OPA_ENABLED=true
ENV OPAL_INLINE_OPA_EXEC_PATH=/opal/opa
EXPOSE 8181
# Runs as opal, as the Debian client image does: root owns the OPA binary, which opal can run but
# not change, and opal owns its home (/opal) and /opal/backup.
USER opal


# EOPA CLIENT IMAGE (ALPINE) ------------------------
# Using standalone image as base --------------------
# ---------------------------------------------------
FROM client-standalone-alpine AS client-eopa-alpine
USER root
COPY --from=eopa-extractor /download/eopa ./eopa
ENV OPAL_POLICY_STORE_TYPE=OPA
ENV OPAL_INLINE_OPA_ENABLED=true
ENV OPAL_INLINE_OPA_EXEC_PATH=/opal/eopa
EXPOSE 8181
USER opal


# CEDAR CLIENT IMAGE (ALPINE) -----------------------
# Using standalone image as base --------------------
# ---------------------------------------------------
FROM client-standalone-alpine AS client-cedar-alpine
USER root
COPY --from=cedar-extractor /agent/cedar-agent /bin/cedar-agent
RUN chmod +x /bin/cedar-agent
ENV OPAL_POLICY_STORE_TYPE=CEDAR
ENV OPAL_INLINE_CEDAR_ENABLED=true
ENV OPAL_INLINE_CEDAR_EXEC_PATH=/bin/cedar-agent
ENV OPAL_INLINE_CEDAR_CONFIG='{"addr": "0.0.0.0:8180"}'
ENV OPAL_POLICY_STORE_URL=http://localhost:8180
EXPOSE 8180
USER opal


# SERVER IMAGE (ALPINE) -----------------------------
# ---------------------------------------------------
FROM common-alpine AS server-alpine
RUN apk add --no-cache openssh-client git libssh2 && python check_trust_store.py
RUN git config --system core.symlinks false # as in the server stage above
USER opal
# known_hosts as in the server stage above
ARG TRUST_POLICY_REPO_HOST_SSH_FINGERPRINT="true"
ARG POLICY_REPO_HOST="github.com"
RUN --mount=type=bind,source=scripts/github_known_hosts,target=/tmp/github_known_hosts \
  if [ "$TRUST_POLICY_REPO_HOST_SSH_FINGERPRINT" = "true" ] ; then \
    mkdir -p ~/.ssh && \
    chmod 0700 ~/.ssh && \
    if [ "$POLICY_REPO_HOST" = "github.com" ] ; then \
      cp /tmp/github_known_hosts ~/.ssh/known_hosts ; \
    else \
      ssh-keyscan -t ed25519,ecdsa,rsa "$POLICY_REPO_HOST" >> ~/.ssh/known_hosts ; \
    fi ; \
  fi
USER root
RUN cd ./packages/opal-server && python setup.py install
ENV UVICORN_NUM_WORKERS=1
ENV UVICORN_ASGI_APP=opal_server.main:app
ENV UVICORN_PORT=7002
ENV OPAL_ALL_DATA_URL=http://host.docker.internal:7002/policy-data
ENV OPAL_POLICY_REPO_REUSE_CLONE_PATH=true
EXPOSE 7002
USER opal
