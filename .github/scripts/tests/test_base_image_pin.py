"""Checks the wolfi-base pin and the OpenSSH and OpenSSL floors of docker/Dockerfile.

docker/Dockerfile and the scope bed's seed image both build
FROM wolfi-base pinned by the same digest, and docker/Dockerfile states the
OpenSSH and OpenSSL versions its images need.

wolfi-base publishes :latest only, so the digest is the pin, and a fix to one of the base's own
packages (OpenSSL, glibc, busybox, ...) comes only with a new digest. Dependabot proposes the
digest bumps of the two files in separate pull requests, so a bump that moves one file alone
fails here until the other moves with it.

The server's git fetches run ssh and OpenSSL: the server stage asks apk for openssh-client 10 or
later, so a stale package index fails the build, and python-base fails the build when Python's
ssl reports an OpenSSL older than 3.5 (the OpenSSL that wolfi-base pins, which git and ssh link
as well).
"""

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = "docker/Dockerfile"
DOCKERFILES = (DOCKERFILE, "app-tests/git-leak/seed/Dockerfile")
WOLFI_BASE = "cgr.dev/chainguard/wolfi-base"
CHECK_TIMEOUT_SECONDS = 30

_FROM_WOLFI_BASE = re.compile(rf"^FROM\s+{re.escape(WOLFI_BASE)}\S*", re.MULTILINE)
_PINNED = re.compile(rf"{re.escape(WOLFI_BASE)}:latest@(sha256:[0-9a-f]{{64}})")
_STAGE = re.compile(r"^FROM\s+\S+\s+AS\s+(\S+)$", re.IGNORECASE)
_APK_ADD = re.compile(r"\bapk add ([^&;]*)")
_OPENSSH_CLIENT_FLOOR = re.compile(r"openssh-client>=(\d+)(\.\d+)*(_p\d+)?(-r\d+)?")


def wolfi_base_images(relative: str) -> list[str]:
    """The wolfi-base images a Dockerfile's FROM lines name, as written."""
    text = (ROOT / relative).read_text()
    return [line.split()[1] for line in _FROM_WOLFI_BASE.findall(text)]


def digest_of(image: str) -> str | None:
    """The index digest of a wolfi-base:latest@sha256:... reference, or None."""
    match = _PINNED.fullmatch(image)
    return str(match.group(1)) if match else None


def instructions(relative: str) -> list[str]:
    """Returns a Dockerfile's instructions as Docker reads them.

    Comment lines are dropped, and each line that ends in a backslash is joined to the
    next without it.
    """
    joined: list[str] = []
    pending = ""
    for line in (ROOT / relative).read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            pending += stripped[:-1]
            continue
        instruction = (pending + line).strip()
        pending = ""
        if instruction:
            joined.append(instruction)
    return joined


def stage_instructions(relative: str, stage: str) -> list[str]:
    """The instructions of one named stage of a Dockerfile, after its FROM line."""
    stages: dict[str, list[str]] = {}
    current: list[str] | None = None
    for instruction in instructions(relative):
        if instruction.upper().startswith("FROM "):
            match = _STAGE.match(instruction)
            current = stages.setdefault(match.group(1), []) if match else None
        elif current is not None:
            current.append(instruction)
    assert stage in stages, f"{relative} has no stage {stage!r}; its stages: {sorted(stages)}"
    return stages[stage]


def apk_add_packages(relative: str, stage: str) -> list[str]:
    """The packages a stage's apk add commands name, unquoted, without apk's options."""
    packages: list[str] = []
    for instruction in stage_instructions(relative, stage):
        if not instruction.startswith("RUN "):
            continue
        for arguments in _APK_ADD.findall(instruction):
            packages += [word for word in shlex.split(arguments) if not word.startswith("-")]
    return packages


def python_c_code(relative: str, stage: str) -> list[str]:
    """The code of a stage's RUN instructions that run "python... -c '<code>'"."""
    code = []
    for instruction in stage_instructions(relative, stage):
        if not instruction.startswith("RUN "):
            continue
        words = shlex.split(instruction.removeprefix("RUN "))
        if len(words) == 3 and words[0].startswith("python") and words[1] == "-c":
            code.append(words[2])
    return code


@pytest.mark.parametrize("relative", DOCKERFILES)
def test_builds_from_wolfi_base_latest_pinned_by_digest_once(relative: str) -> None:
    images = wolfi_base_images(relative)

    assert len(images) == 1, f"{relative}: want one FROM {WOLFI_BASE}, got {images}"
    assert digest_of(images[0]) is not None, (
        f"{relative}: {images[0]} is not pinned as {WOLFI_BASE}:latest@sha256:<index digest>"
    )


def test_both_build_from_the_same_wolfi_base_digest() -> None:
    digests = {
        relative: digest_of(image)
        for relative in DOCKERFILES
        for image in wolfi_base_images(relative)
    }

    assert len(set(digests.values())) == 1, (
        f"the wolfi-base digests differ: {digests}; move both files to the same digest"
    )


def test_the_server_asks_apk_for_openssh_client_10_or_later() -> None:
    """Asks apk for an OpenSSH floor it knows about.

    A stale package index fails the build with apk's own version error rather than
    installing an older ssh.
    """
    specs = [
        package
        for package in apk_add_packages(DOCKERFILE, "server")
        if package.startswith("openssh-client")
    ]

    assert len(specs) == 1, f"the server stage's apk add names openssh-client as {specs}"
    floor = _OPENSSH_CLIENT_FLOOR.fullmatch(specs[0])
    assert floor, f"the server stage asks apk for {specs[0]!r}; want openssh-client>=10.0"
    assert int(floor.group(1)) >= 10, f"{specs[0]!r} admits an OpenSSH older than 10"


@pytest.mark.parametrize(
    ("version_info", "version", "passes"),
    [
        pytest.param((1, 1, 1, 23, 15), "OpenSSL 1.1.1w  11 Sep 2023", False, id="1.1.1w"),
        pytest.param((3, 0, 0, 15, 0), "OpenSSL 3.0.15 3 Sep 2024", False, id="3.0.15"),
        pytest.param((3, 4, 0, 3, 0), "OpenSSL 3.4.3 30 Sep 2025", False, id="3.4.3"),
        pytest.param((3, 5, 0, 0, 0), "OpenSSL 3.5.0 8 Apr 2025", True, id="3.5.0"),
        pytest.param((3, 6, 0, 5, 0), "OpenSSL 3.6.5 1 Oct 2026", True, id="3.6.5"),
        pytest.param((4, 0, 0, 4, 0), "OpenSSL 4.0.4 1 Oct 2026", True, id="4.0.4"),
    ],
)
def test_python_base_fails_the_build_below_openssl_3_5(
    tmp_path: Path, version_info: tuple[int, ...], version: str, *, passes: bool
) -> None:
    """Runs python-base's OpenSSL check against a fake ssl module.

    The check exits non-zero below 3.5, naming the floor and the version it found,
    and exits 0 from 3.5 on.
    """
    checks = [code for code in python_c_code(DOCKERFILE, "python-base") if "ssl" in code]
    assert len(checks) == 1, f"python-base: want one python -c check of ssl's OpenSSL: {checks}"
    (tmp_path / "ssl.py").write_text(
        f"OPENSSL_VERSION_INFO = {version_info!r}\nOPENSSL_VERSION = {version!r}\n"
    )
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}

    run = subprocess.run(  # noqa: S603  # this interpreter, with a fixed argv
        [sys.executable, "-c", checks[0]],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
        check=False,
    )

    if passes:
        assert (run.returncode, run.stderr) == (0, "")
    else:
        assert run.returncode != 0
        assert "OpenSSL 3.5 or later" in run.stderr
        assert version in run.stderr
