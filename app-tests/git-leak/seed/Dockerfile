# The same digest-pinned wolfi-base as docker/Dockerfile. The build context is the bed's
# directory (docker-compose.yml), so the seed installs the bed's own lock, with every file's hash.
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:349d1adbd25aa286f696c7b98fecf82e61949dffb6bc10f408958125ef678464
RUN apk add --no-cache python-3.14 git && python3.14 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY seed/seed_gitea.py /seed_gitea.py
ENTRYPOINT ["python", "/seed_gitea.py"]
