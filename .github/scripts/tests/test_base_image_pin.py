"""The Wolfi base: docker/Dockerfile and the scope bed's seed image both build
FROM wolfi-base pinned by the same digest.

wolfi-base publishes :latest only, so the digest is the pin, and a fix to one of the base's own
packages (OpenSSL, glibc, busybox, ...) comes only with a new digest. Dependabot proposes the
digest bumps of the two files in separate pull requests, so a bump that moves one file alone
fails here until the other moves with it.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILES = ("docker/Dockerfile", "app-tests/git-leak/seed/Dockerfile")
WOLFI_BASE = "cgr.dev/chainguard/wolfi-base"

_FROM_WOLFI_BASE = re.compile(rf"^FROM\s+{re.escape(WOLFI_BASE)}\S*", re.MULTILINE)
_PINNED = re.compile(rf"{re.escape(WOLFI_BASE)}:latest@(sha256:[0-9a-f]{{64}})")


def wolfi_base_images(relative: str) -> list[str]:
    """The wolfi-base images a Dockerfile's FROM lines name, as written."""
    text = (ROOT / relative).read_text()
    return [line.split()[1] for line in _FROM_WOLFI_BASE.findall(text)]


def digest_of(image: str) -> str | None:
    """The index digest of a wolfi-base:latest@sha256:... reference, or None."""
    match = _PINNED.fullmatch(image)
    return match.group(1) if match else None


@pytest.mark.parametrize("relative", DOCKERFILES)
def test_builds_from_wolfi_base_latest_pinned_by_digest_once(relative):
    images = wolfi_base_images(relative)

    assert len(images) == 1, f"{relative}: want one FROM {WOLFI_BASE}, got {images}"
    assert digest_of(images[0]), (
        f"{relative}: {images[0]} is not pinned as {WOLFI_BASE}:latest@sha256:<index digest>"
    )


def test_both_build_from_the_same_wolfi_base_digest():
    digests = {
        relative: digest_of(image)
        for relative in DOCKERFILES
        for image in wolfi_base_images(relative)
    }

    assert len(set(digests.values())) == 1, (
        f"the wolfi-base digests differ: {digests}; move both files to the same digest"
    )
