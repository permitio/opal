# UV ------------------------------------------------
# The uv that exports the bed's lock from uv.lock at build time. The official image, pinned by its
# index digest, as docker/Dockerfile pins it.
# ---------------------------------------------------
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

# The same digest-pinned wolfi-base as docker/Dockerfile. The build context is the repository root
# (docker-compose.yml's seed service), so the seed exports the git-leak group from the root uv.lock
# with every file's hash, as docker/Dockerfile exports the images' lock.
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:349d1adbd25aa286f696c7b98fecf82e61949dffb6bc10f408958125ef678464
COPY --from=uv /uv /usr/local/bin/uv
RUN apk add --no-cache python-3.14 git && python3.14 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /lock
COPY pyproject.toml uv.lock ./
COPY packages/opal-common/pyproject.toml ./packages/opal-common/pyproject.toml
COPY packages/opal-client/pyproject.toml ./packages/opal-client/pyproject.toml
COPY packages/opal-server/pyproject.toml ./packages/opal-server/pyproject.toml
RUN UV_NO_CACHE=1 uv export --frozen --only-group git-leak --no-emit-workspace \
    --format requirements.txt --output-file /tmp/requirements.txt && \
  pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && \
  rm /tmp/requirements.txt
COPY app-tests/git-leak/seed/seed_gitea.py /seed_gitea.py
ENTRYPOINT ["python", "/seed_gitea.py"]
