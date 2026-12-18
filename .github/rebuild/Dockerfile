# syntax=docker/dockerfile:1.19@sha256:b6afd42430b15f2d2a4c5a02b919e98a525b785b1aaff16747d2f623364e39b6
# check=skip=InvalidDefaultArgInFrom
# The weekly rebuild (.github/workflows/rebuild_images.yml): a published release image with its OS
# packages upgraded. Only the OS packages move; the Python packages, OPAL's code, known_hosts and
# everything else stay as released. RELEASE_IMAGE is the release's own image, by digest, never an
# earlier rebuild, so layers never stack. It has no default on purpose, hence the check skipped
# above: a build without it must fail rather than rebuild another image. The images run as opal
# from 0.10.0 on, the first release this rebuilds.
ARG RELEASE_IMAGE

# The Debian (trixie) images.
FROM ${RELEASE_IMAGE} AS rebuild-debian
ARG RELEASE_IMAGE
USER root
RUN apt-get update && apt-get upgrade -y && apt-get clean && rm -rf /var/lib/apt/lists/* && \
  python /opal/check_trust_store.py
LABEL ac.opal.rebuilt-from="${RELEASE_IMAGE}"
USER opal

# The Alpine images (the -alpine tags).
FROM ${RELEASE_IMAGE} AS rebuild-alpine
ARG RELEASE_IMAGE
USER root
RUN apk upgrade --no-cache && python /opal/check_trust_store.py
LABEL ac.opal.rebuilt-from="${RELEASE_IMAGE}"
USER opal
