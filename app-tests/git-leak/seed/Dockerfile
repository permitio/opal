# The same digest-pinned wolfi-base as docker/Dockerfile. The build context is the bed's
# directory (docker-compose.yml), so the seed installs the bed's own lock, with every file's hash.
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:d755c5d7723c17bc9a1baed5b1461ebf50e94a39c7b306dfee2862eeb8ff4dcc
RUN apk add --no-cache python-3.14 git && python3.14 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY seed/seed_gitea.py /seed_gitea.py
ENTRYPOINT ["python", "/seed_gitea.py"]
