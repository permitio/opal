# The same digest-pinned wolfi-base as docker/Dockerfile.
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:d755c5d7723c17bc9a1baed5b1461ebf50e94a39c7b306dfee2862eeb8ff4dcc
RUN apk add --no-cache python-3.14 git && python3.14 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
RUN pip install --no-cache-dir requests==2.34.2 GitPython==3.2.1
COPY seed_gitea.py /seed_gitea.py
ENTRYPOINT ["python", "/seed_gitea.py"]
