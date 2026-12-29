"""What CI pulls is pinned, by version and digest.

Every third-party image of the stacks that CI runs and every service image of a workflow is a
version tag with its index digest. Both Dockerfiles that build OPAL's images name one Dockerfile
frontend by its version and digest. No image build takes layers from a published image, and no
workflow downloads OPA outside .github/binaries.lock.

A tag alone can be pushed again, so the same run could pull other bytes tomorrow. With the digest
the tag says which version it is, and the digest is what Docker pulls.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW_FILES = sorted(WORKFLOWS.glob("*.y*ml"))

# The compose files whose stacks CI runs: the E2E stack (tests.yml and e2e-github.yml) and its
# Redis broadcast channel (tests.yml), the scope bed (tests.yml) and the example stack (the
# release's test-images job and the weekly rebuild). The other example compose files under
# docker/ are documentation that no job runs.
CI_COMPOSE_FILES = (
    "app-tests/docker-compose.yml",
    "app-tests/docker-compose-redis.yml",
    "app-tests/git-leak/docker-compose.yml",
    "docker/docker-compose-example.yml",
)

# OPAL's own images: each job builds them or names the tag it tests.
OWN_IMAGE = re.compile(r"^permitio/opal-[a-z][a-z-]*:")
PINNED_IMAGE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9._/-]*):(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"@sha256:[0-9a-f]{64}$"
)
# A version tag starts with the version's number, such as 19.0-alpine or 8.10.3.
VERSION_TAG = re.compile(r"^\d+(?:\.\d+)*(?:-[A-Za-z0-9._-]+)?$")

# The Dockerfiles that build OPAL's images: the release and pull request images, and the weekly
# rebuild of a release image. Their first line names the Dockerfile frontend that builds them.
FRONTEND_DOCKERFILES = ("docker/Dockerfile", ".github/rebuild/Dockerfile")
FRONTEND_SYNTAX = re.compile(
    r"^# syntax=docker/dockerfile:(?P<version>\d+(?:\.\d+)*)@sha256:[0-9a-f]{64}$"
)
# Frontends before 1.27.1 have a defect, fixed in 1.27.1, in how they read a build context.
FRONTEND_FLOOR = (1, 27, 1)


def load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def third_party_compose_images() -> list[tuple[str, str, str]]:
    """Each third-party image of a service of the CI compose files, as (file, service, image)."""
    found: list[tuple[str, str, str]] = []
    for relative in CI_COMPOSE_FILES:
        for service, spec in load(ROOT / relative)["services"].items():
            image = spec.get("image")
            if image is not None and not OWN_IMAGE.match(image):
                found.append((relative, service, image))
    return found


def workflow_service_images() -> list[tuple[str, str, str]]:
    """Each service or container image of a workflow job, as (workflow, job and service, image)."""
    found: list[tuple[str, str, str]] = []
    for path in WORKFLOW_FILES:
        for job_id, job in load(path)["jobs"].items():
            for service, spec in (job.get("services") or {}).items():
                found.append((path.name, f"{job_id}.{service}", spec["image"]))
            container = job.get("container")
            if container is not None:
                image = container if isinstance(container, str) else container["image"]
                found.append((path.name, f"{job_id}.container", image))
    return found


def assert_pinned(image: str) -> None:
    match = PINNED_IMAGE.match(image)
    assert match, f"{image} is not name:tag@sha256:<64 hex digits>"
    assert VERSION_TAG.match(match["tag"]), (
        f"{image}: the tag {match['tag']} does not name a version; pin the version tag "
        "that the digest belongs to"
    )


def frontend_line(relative: str) -> str:
    """The first line of a Dockerfile, where its syntax directive must be."""
    return (ROOT / relative).read_text().splitlines()[0]


def frontend_version(line: str) -> tuple[int, ...]:
    """The frontend version of a syntax line that pins a version tag by its digest."""
    match = FRONTEND_SYNTAX.match(line)
    assert match, f"{line!r} is not # syntax=docker/dockerfile:<version>@sha256:<64 hex digits>"
    return tuple(int(part) for part in match["version"].split("."))


def test_finds_the_images() -> None:
    compose = third_party_compose_images()
    files = {relative for relative, _, _ in compose}

    assert files == set(CI_COMPOSE_FILES)
    assert len(compose) == 9
    assert [(file, job) for file, job, _ in workflow_service_images()] == [
        ("tests.yml", "build.redis")
    ]


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(image, id=f"{relative} {service}")
        for relative, service, image in third_party_compose_images()
    ],
)
def test_a_ci_stack_pulls_a_version_by_its_digest(image: str) -> None:
    assert_pinned(image)


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(image, id=f"{workflow} {service}")
        for workflow, service, image in workflow_service_images()
    ],
)
def test_a_workflow_service_pulls_a_version_by_its_digest(image: str) -> None:
    """Dependabot does not update a service image of a workflow, so its digest moves by hand."""
    assert_pinned(image)


@pytest.mark.parametrize(
    "image",
    [
        "postgres:alpine",
        "postgres:alpine@sha256:" + "a" * 64,
        "gitea/gitea:latest-rootless@sha256:" + "a" * 64,
        "redis:8.10.3",
        "redis:8.10.3@sha256:" + "A" * 64,
        "redis@sha256:" + "a" * 64,
    ],
)
def test_a_floating_or_undigested_image_is_not_pinned(image: str) -> None:
    with pytest.raises(AssertionError):
        assert_pinned(image)


@pytest.mark.parametrize("relative", FRONTEND_DOCKERFILES)
def test_a_dockerfile_pins_a_frontend_of_1_27_1_or_later(relative: str) -> None:
    version = frontend_version(frontend_line(relative))

    assert version >= FRONTEND_FLOOR, (
        f"{relative} pins dockerfile frontend {'.'.join(map(str, version))}; want 1.27.1 "
        "or later, with its index digest (docker buildx imagetools inspect <tag>)"
    )


def test_both_dockerfiles_pin_the_same_frontend() -> None:
    lines = {relative: frontend_line(relative) for relative in FRONTEND_DOCKERFILES}

    assert len(set(lines.values())) == 1, (
        f"the syntax lines differ: {lines}; move both files to the same frontend"
    )


@pytest.mark.parametrize(
    "line",
    [
        "# syntax=docker/dockerfile:1.29",
        "# syntax=docker/dockerfile:1",
        "# syntax=docker/dockerfile:latest@sha256:" + "a" * 64,
        "# syntax=docker/dockerfile:1.29-labs@sha256:" + "a" * 64,
        "# syntax=docker/dockerfile:1.29@sha256:" + "A" * 64,
        "# syntax=docker/dockerfile:1.29@sha256:" + "a" * 63,
        "# syntax=docker/dockerfile-upstream:1.29@sha256:" + "a" * 64,
        "FROM cgr.dev/chainguard/wolfi-base:latest@sha256:" + "a" * 64,
    ],
)
def test_a_floating_or_undigested_frontend_is_not_pinned(line: str) -> None:
    with pytest.raises(AssertionError):
        frontend_version(line)


@pytest.mark.parametrize(
    ("tag", "meets_floor"),
    [
        pytest.param("1.19", False, id="1.19"),
        pytest.param("1.27", False, id="1.27, which once named 1.27.0"),
        pytest.param("1.27.0", False, id="1.27.0"),
        pytest.param("1.27.1", True, id="1.27.1"),
        pytest.param("1.28.0", True, id="1.28.0"),
        pytest.param("1.29", True, id="1.29"),
        pytest.param("2", True, id="2"),
    ],
)
def test_the_floor_is_1_27_1(tag: str, *, meets_floor: bool) -> None:
    line = f"# syntax=docker/dockerfile:{tag}@sha256:" + "a" * 64

    assert (frontend_version(line) >= FRONTEND_FLOOR) is meets_floor


def build_steps() -> list[tuple[str, str, dict[str, Any]]]:
    """Each docker/build-push-action step of every workflow, as (workflow, job, with:)."""
    return [
        (path.name, job_id, step.get("with") or {})
        for path in WORKFLOW_FILES
        for job_id, job in load(path)["jobs"].items()
        for step in job.get("steps") or []
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]


def test_no_image_build_takes_layers_from_a_published_image() -> None:
    """A pull request's build must not import layers from a registry image.

    What it tests is what its own Dockerfile builds.
    """
    assert build_steps(), "no workflow builds with docker/build-push-action"
    from_registry = [
        (workflow, job)
        for workflow, job, with_ in build_steps()
        if "type=registry" in str(with_.get("cache-from", ""))
    ]

    assert from_registry == []


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_no_workflow_downloads_opa_from_its_website(path: Path) -> None:
    """OPA comes from .github/binaries.lock, through fetch-tool.sh.

    fetch-tool.sh checks the sha256 before it installs.
    """
    assert "openpolicyagent.org" not in path.read_text()
