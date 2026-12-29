"""The images that build and describe the release's bytes are pinned.

The release's build-images job (on_release.yml) and the weekly rebuild's
build job (rebuild_images.yml) run three images besides the build itself:
binfmt, which setup-qemu-action runs privileged to install the arm64
emulator; BuildKit, the daemon setup-buildx-action starts, which builds every
image and writes its SLSA provenance; and the syft scanner BuildKit runs for
the SBOM. Each is named by a version tag and its index digest, as the
workflows' service images are: a tag alone can be pushed again. Dependabot
does not read these, so their digests move by hand, in both workflows at
once. Every other job that builds an image, in tests.yml and e2e-github.yml,
runs the same BuildKit.

The provenance asks for SLSA v1, which verify_release.py reads, rather than
relying on BuildKit's default.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"

# Per workflow: the job that builds the images.
BUILD_JOBS = {"on_release.yml": "build-images", "rebuild_images.yml": "build"}

DIGEST = r"@sha256:[0-9a-f]{64}"
BINFMT = re.compile(rf"docker\.io/tonistiigi/binfmt:qemu-v\d+\.\d+\.\d+{DIGEST}")
BUILDKIT = re.compile(rf"image=moby/buildkit:v\d+\.\d+\.\d+{DIGEST}")
SYFT = re.compile(rf"generator=docker/buildkit-syft-scanner:\d+\.\d+\.\d+{DIGEST}")


def build_job(file_name: str) -> dict[str, Any]:
    jobs = yaml.safe_load((WORKFLOWS / file_name).read_text())["jobs"]
    return jobs[BUILD_JOBS[file_name]]


def with_of(job: dict[str, Any], action: str) -> dict[str, Any]:
    (step,) = [
        step for step in job.get("steps") or [] if step.get("uses", "").startswith(f"{action}@")
    ]
    return step.get("with") or {}


def pins(file_name: str) -> tuple[Any, Any, Any]:
    """The binfmt image, the BuildKit driver option and the SBOM generator."""
    job = build_job(file_name)
    (generator,) = re.findall(
        r"generator=[^' ]+", str(with_of(job, "docker/build-push-action")["sbom"])
    )
    return (
        with_of(job, "docker/setup-qemu-action")["image"],
        with_of(job, "docker/setup-buildx-action")["driver-opts"],
        generator,
    )


@pytest.fixture(params=sorted(BUILD_JOBS))
def file_name(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def test_runs_binfmt_by_version_and_digest_for_arm64_only(file_name: str) -> None:
    """setup-qemu-action's own cache of the image is off: it is pulled by its digest."""
    qemu = with_of(build_job(file_name), "docker/setup-qemu-action")

    assert BINFMT.fullmatch(qemu["image"]), qemu["image"]
    assert qemu["platforms"] == "arm64"
    assert qemu["cache-image"] is False


def test_builds_with_buildkit_by_version_and_digest(file_name: str) -> None:
    buildx = with_of(build_job(file_name), "docker/setup-buildx-action")

    assert BUILDKIT.fullmatch(buildx["driver-opts"]), buildx["driver-opts"]


def test_writes_the_sbom_with_the_syft_scanner_by_version_and_digest(file_name: str) -> None:
    _, _, generator = pins(file_name)

    assert SYFT.fullmatch(generator), generator


def test_asks_for_the_slsa_provenance_version_verify_reads(file_name: str) -> None:
    provenance = str(with_of(build_job(file_name), "docker/build-push-action")["provenance"])

    assert re.findall(r"mode=max[^' ]*", provenance) == ["mode=max,version=v1"]


def test_the_release_and_the_rebuild_pin_the_same_images() -> None:
    assert pins("on_release.yml") == pins("rebuild_images.yml")


def buildx_steps() -> list[tuple[str, str, dict[str, Any]]]:
    """Each setup-buildx-action step of every workflow, as (workflow, job, its with:)."""
    return [
        (path.name, job_id, step.get("with") or {})
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        for job_id, job in yaml.safe_load(path.read_text())["jobs"].items()
        for step in job.get("steps") or []
        if step.get("uses", "").startswith("docker/setup-buildx-action@")
    ]


def test_every_build_of_ci_runs_the_buildkit_the_release_runs() -> None:
    """The images the pull request tests are built by the BuildKit that builds the release's."""
    _, release, _ = pins("on_release.yml")
    steps = buildx_steps()

    assert {workflow for workflow, _, _ in steps} >= {"tests.yml", "e2e-github.yml"}
    assert [
        (workflow, job_id)
        for workflow, job_id, options in steps
        if options.get("driver-opts") != release
    ] == []


@pytest.mark.parametrize(
    "image",
    [
        "docker.io/tonistiigi/binfmt:latest",
        "docker.io/tonistiigi/binfmt:qemu-v10.2.3",
        "docker.io/tonistiigi/binfmt@sha256:" + "a" * 64,
        "docker.io/tonistiigi/binfmt:latest@sha256:" + "a" * 64,
    ],
)
def test_a_floating_or_undigested_binfmt_is_not_pinned(image: str) -> None:
    assert not BINFMT.fullmatch(image)


@pytest.mark.parametrize(
    "option",
    [
        "image=moby/buildkit:buildx-stable-1",
        "image=moby/buildkit:buildx-stable-1@sha256:" + "a" * 64,
        "image=moby/buildkit:v0.35.2",
        "image=moby/buildkit:v0.35.2@sha256:" + "A" * 64,
    ],
)
def test_a_floating_or_undigested_buildkit_is_not_pinned(option: str) -> None:
    assert not BUILDKIT.fullmatch(option)
