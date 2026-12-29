"""The Docker Hub tags a release (on_release.yml) pushes.

A version tag is written once: publish-images refuses a tag that already names another image, as
PyPI refuses a file it already has. latest moves last, in move-latest, once every image and package
is published and verified, so it never names an incomplete release.

The steps run here as the runner runs them, against a fake skopeo whose registry is a directory.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = yaml.safe_load((ROOT / ".github" / "workflows" / "on_release.yml").read_text())
JOBS: dict[str, dict[str, Any]] = WORKFLOW["jobs"]

REPOSITORY = "permitio/opal-server"
TAG = "0.10.0"

# A tag is a file that holds its image's manifest, and an archive is such a file too.
SKOPEO = r"""
location() {
  case $1 in
    docker://*) local name=${1#docker://}; echo "$REGISTRY/${name/://}" ;;
    oci-archive:*) echo "${1#oci-archive:}" ;;
  esac
}
case $1 in
  login) echo publisher ;;
  list-tags)
    if [[ ${REGISTRY_DOWN-} ]]; then echo 'registry unreachable' >&2; exit 1; fi
    ls "$(location "${@: -1}")" | jq -R . | jq -s '{Tags: .}' ;;
  inspect) cat "$(location "${@: -1}")" ;;
  copy) cp "$(location "${@: -2:1}")" "$(location "${@: -1}")" ;;
esac
"""


class Registry:
    """The fake Docker Hub repository, and the steps that run against it."""

    def __init__(self, repo: ThrowawayRepo) -> None:
        self._repo = repo
        self._root = repo.root / "registry"
        (self._root / REPOSITORY).mkdir(parents=True)
        self.archive = repo.write("image.tar", "the tested image")
        repo.stub("skopeo", SKOPEO)

    def push(self, tag: str, image: str) -> None:
        (self._root / REPOSITORY / tag).write_text(image)

    def tags(self) -> dict[str, str]:
        return {path.name: path.read_text() for path in (self._root / REPOSITORY).iterdir()}

    def run(self, job_id: str, step_name: str, **env: str) -> ScriptRun:
        (step,) = [step for step in JOBS[job_id]["steps"] if step["name"] == step_name]
        shell = WORKFLOW["defaults"]["run"]["shell"].replace("{0}", "step.sh")
        self._repo.write("step.sh", step["run"])
        self._repo.write("run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True)
        return self._repo.run(
            "run-step.sh",
            env={
                "REGISTRY": str(self._root),
                "ARCHIVE": str(self.archive),
                "GITHUB_REPOSITORY": "permitio/opal",
                "REPOSITORY": REPOSITORY,
                "TAG": TAG,
                "RUNNER_TEMP": str(self._repo.tmp),
                **env,
            },
        )

    def publish(self, **env: str) -> ScriptRun:
        return self.run("publish-images", "Publish ${{ matrix.name }}", **env)


@pytest.fixture
def registry(throwaway_repo: ThrowawayRepo) -> Registry:
    registry = Registry(throwaway_repo)
    registry.push("latest", "the last release")
    return registry


def test_publishes_the_version_tag_and_leaves_latest(registry: Registry) -> None:
    result = registry.publish()

    assert result.returncode == 0, result.output
    assert registry.tags() == {TAG: "the tested image", "latest": "the last release"}


def test_refuses_a_version_that_names_another_image(registry: Registry) -> None:
    """Running every job again builds new images, and PyPI keeps the files it has."""
    registry.push(TAG, "the published image")

    result = registry.publish()

    assert result.returncode != 0
    assert f"::error::{REPOSITORY}:{TAG} is already published" in result.stdout
    assert registry.tags() == {TAG: "the published image", "latest": "the last release"}


def test_publishes_the_same_image_again(registry: Registry) -> None:
    """Running the failed jobs again publishes the archive the first attempt published."""
    registry.push(TAG, "the tested image")

    result = registry.publish()

    assert result.returncode == 0, result.output
    assert registry.tags()[TAG] == "the tested image"


def test_publishes_nothing_when_the_published_tags_cannot_be_read(registry: Registry) -> None:
    result = registry.publish(REGISTRY_DOWN="1")

    assert result.returncode != 0
    assert "registry unreachable" in result.stderr
    assert TAG not in registry.tags()


def test_latest_moves_to_what_the_version_tag_names(registry: Registry) -> None:
    """Also when the weekly rebuild has moved the version tag since the release pushed it."""
    registry.push(TAG, "the rebuilt image")

    result = registry.run("move-latest", "Move latest")

    assert result.returncode == 0, result.output
    assert registry.tags() == {TAG: "the rebuilt image", "latest": "the rebuilt image"}


@pytest.mark.parametrize(
    ("tag", "moves"), [(TAG, "true"), ("0.11.0-rc.1", "false"), ("0.9.10", "false")]
)
def test_only_the_latest_ga_release_moves_latest(
    throwaway_repo: ThrowawayRepo, registry: Registry, tag: str, moves: str
) -> None:
    throwaway_repo.stub("gh", f"echo {TAG}\n")
    outputs = throwaway_repo.write("outputs", "")

    result = registry.run(
        "move-latest",
        "Check that this is the latest GA release",
        TAG=tag,
        GITHUB_OUTPUT=str(outputs),
    )

    assert result.returncode == 0, result.output
    assert outputs.read_text() == f"move={moves}\n"
    assert ("::notice" in result.stdout) is (moves == "false")


def test_latest_moves_last_and_never_during_another_push() -> None:
    publish, move = JOBS["publish-images"], JOBS["move-latest"]
    _, *writes = move["steps"]

    assert "verify" in move["needs"]
    assert {"publish-images", "publish-packages"} <= set(JOBS["verify"]["needs"])
    assert move["strategy"] == publish["strategy"]
    assert move["concurrency"] == publish["concurrency"]
    assert move["environment"] == "docker-hub"
    assert [step["if"] for step in writes] == ["steps.latest.outputs.move == 'true'"] * 2
