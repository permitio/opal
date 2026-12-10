# syntax=docker/dockerfile:1.19@sha256:b6afd42430b15f2d2a4c5a02b919e98a525b785b1aaff16747d2f623364e39b6
# The syntax line must stay first. COPY --exclude below needs dockerfile frontend 1.19 or later
# (1.17 and 1.18 reject the flag). The digest pins the frontend that builds every image; when
# you change the tag, update the digest with it (docker buildx imagetools inspect <tag>).
# Every image builds on Wolfi, with Wolfi's own Python package: PYTHON_VERSION, the one Python
# the packages' python_requires admits, is declared once here for the whole file.
ARG PYTHON_VERSION=3.14

# WOLFI BASE ----------------------------------------
# The one base of every stage below. wolfi-base publishes :latest only and rebuilds it daily, so
# it is pinned by digest; Dependabot proposes digest bumps. Its /etc/apk/world pins each of its
# own packages (glibc, openssl, busybox, ...) to the version it ships, so apk upgrade cannot move
# them: a fix to one of them comes with a new digest. app-tests/git-leak/seed/Dockerfile builds on
# the same digest; move both together (.github/scripts/tests/test_base_image_pin.py checks it).
# ---------------------------------------------------
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:d755c5d7723c17bc9a1baed5b1461ebf50e94a39c7b306dfee2862eeb8ff4dcc AS wolfi-base

# PYTHON BASE ---------------------------------------
# ---------------------------------------------------
FROM wolfi-base AS python-base
ARG PYTHON_VERSION
# The ca-certificates floor (20261020-r0) drops the root of the compromised eMudhra CAs; declared
# to apk, so a stale index fails here with apk's own version error.
RUN apk add --no-cache "python-${PYTHON_VERSION}" bash 'ca-certificates-bundle>=20261020-r0'

# BUILD STAGE ---------------------------------------
# split this stage to save time and reduce image size
# ---------------------------------------------------
FROM python-base AS build-stage
ARG PYTHON_VERSION
# from now on, work in the /app directory
WORKDIR /app/
# The packages' requirements.txt files are ranges, which would take the newest release each build.
# The images install docker/lock/requirements.txt instead (see docker/lock/requirements.in): one
# version of every package, with its files' hashes, so every build of a commit installs the same
# packages and a new release reaches them only through a reviewed change of the lock.
COPY docker/lock/requirements.txt ./requirements.txt
# OPAL and its dependencies go into a venv, apart from the packages apk owns.
# --system-site-packages keeps the user site on sys.path, so `pip install --user` in an image
# built FROM these (the documented way to add a fetch provider) keeps working.
RUN "python${PYTHON_VERSION}" -m venv --system-site-packages /opt/venv
ENV PATH=/opt/venv/bin:$PATH
# --require-hashes refuses a file whose hash the lock does not list, and --no-deps installs the
# lock as it is, resolving nothing. --only-binary :all: runs no package's build code here: a build
# from an sdist would also fetch its build backend, unhashed. The lock holds setuptools as well,
# which a new venv lacks and the OPAL package installs below build with, so a setuptools major
# (82 dropped pkg_resources) arrives only as a lock change whose image build tests it.
RUN pip install --no-cache-dir --require-hashes --no-deps --only-binary :all: -r ./requirements.txt

# COMMON IMAGE --------------------------------------
# ---------------------------------------------------
FROM python-base AS common

# copy the venv from the build stage (without the tools only the build needed)
COPY --from=build-stage /opt/venv /opt/venv
# The venv's bin before /usr/bin, so `python` and `pip` are the venv's (docker exec too), and
# /opal/.local/bin for what `pip install --user` adds in an image built FROM these.
ENV PATH=/opal:/opal/.local/bin:/opt/venv/bin:$PATH

# Add the non-root user opal: uid and gid 1000, home /opal. Its /etc/passwd entry is what ssh
# needs to fetch a policy repo over SSH; under a uid with no entry, ssh refuses to run.
RUN addgroup -g 1000 opal && adduser -D -u 1000 -G opal -h /opal -s /bin/bash opal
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
# check_trust_store.py fails the build if the system bundle or certifi's still trusts the
# compromised eMudhra CAs; it runs after every step that installs OS packages, and stays in the
# image for re-checking it.
COPY scripts/check_trust_store.py .
RUN apk add --no-cache netcat-openbsd jq wget && \
  python check_trust_store.py

# copy startup script (create link at old path to maintain backward compatibility)
COPY ./scripts/start.sh .
RUN chmod +x ./start.sh
RUN ln -s /opal/start.sh /start.sh
# copy gunicorn_config
COPY ./scripts/gunicorn_conf.py .
# copy app code

COPY ./README.md .
# The packages without their tests, which no image runs (server-test mounts them from a
# checkout). --exclude as well as .dockerignore: a build from a Git context
# (docker build <git-url>) skips .dockerignore.
COPY --exclude=**/tests ./packages ./packages/
# Install the opal-common package. --no-deps installs none of its requirements: they all come
# from the lock, whose setuptools builds it (--no-build-isolation). The build's leftovers go in
# the same layer. pip check fails the build when a requirements.txt range admits no version the
# lock pins, or names a package the lock lacks.
RUN cd ./packages/opal-common && \
  pip install --no-cache-dir --no-deps --no-build-isolation . && \
  rm -rf build ./*.egg-info && \
  pip check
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
# install the opal-client package, as opal-common above
RUN cd ./packages/opal-client && \
  pip install --no-cache-dir --no-deps --no-build-isolation . && \
  rm -rf build ./*.egg-info && \
  pip check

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
FROM wolfi-base AS opa-extractor
USER root

# busybox's tar and find lack the flags the copy below uses
RUN apk add --no-cache skopeo gnutar findutils
WORKDIR /opal

# copy opa from official docker image. `opa_image` / `opa_tag` are documented build
# args (#322) for supplying your own OPA image, so this stays a skopeo copy rather than
# a `FROM`. `--override-arch` picks the TARGET architecture explicitly, so the binary
# is right for arm64 even if this stage ever runs on the build host's platform.
#
# 1.23.2: the 1.23.1 code (built with Go 1.27.5, klauspost/compress 1.20.5) with a fix for
# GHSA-3286-9922-cjp3, a policy that could change the shared empty set of later evaluations.
# Accepted before the 7-day release age, by exception. Was 1.22.3; before that 1.21.4, then 1.9.0.
# OPA 1.19-1.23 tightened the compiler, so a policy that compiled on an older OPA can be
# rejected at load time: see
# documentation/docs/tutorials/opa-version-migration.mdx ("OPA bundled in the client image").
#
# The default is pinned by digest (the multi-arch index of `${opa_image}:${opa_tag}`).
# When you override opa_image or opa_tag, pass the new image's digest as opa_digest, or an
# empty opa_digest to take the tag as it resolves.
ARG opa_image=openpolicyagent/opa
ARG opa_tag=1.23.2-static
ARG opa_digest=sha256:b80fa434c2b3bc6ebe218cb5d49dc4569eaf9fa2c17f49240345c87e63983de3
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
FROM wolfi-base AS eopa-extractor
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
# permitio/cedar-agent:0.2.2); change it with the tag.
FROM permitio/cedar-agent:0.2.2@sha256:2a7713bce95220eb2ad870ba311f1ae8a4d6e607d13720747d75b96cb0c551ca AS cedar-extractor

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

# git and ssh run the git command-line fetch backend; ssh-keyscan fills known_hosts below for a
# POLICY_REPO_HOST other than github.com, and the libgit2 backend runs it.
RUN apk add --no-cache git openssh-client openssh-keyscan && \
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

# install the opal-server package, as opal-common above
RUN cd ./packages/opal-server && \
  pip install --no-cache-dir --no-deps --no-build-isolation . && \
  rm -rf build ./*.egg-info && \
  pip check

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

# SERVER TEST IMAGE ---------------------------------
# For CI only, never published: the server image plus what the git command-line tests need to
# run in it, under its busybox sh, git and ssh. git-daemon serves git:// and brings git-shell,
# which the tests' sshd runs; openssl makes their TLS certificates. The tests and their
# conftest.py come from a checkout mounted at run time.
# ---------------------------------------------------
FROM server AS server-test
USER root
COPY docker/server-test/requirements.txt /tmp/server-test-requirements.txt
RUN apk add --no-cache git-daemon openssh-server openssh-keygen openssl && \
  python check_trust_store.py && \
  pip install --no-cache-dir --require-hashes -r /tmp/server-test-requirements.txt
USER opal

# DEFAULT IMAGE -------------------------------------
# A build with no --target builds the last stage: the server image, not server-test.
# ---------------------------------------------------
FROM server
