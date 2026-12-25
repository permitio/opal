"""The release and the weekly rebuild publish exactly the artifacts their build jobs uploaded.

The release (on_release.yml) and the weekly rebuild (rebuild_images.yml) test and publish exactly
the artifacts their build jobs uploaded.

A build job uploads each image archive, and the release's packages, as an artifact. Any job of the
run can delete an artifact and upload another under the same name, but not change an uploaded one,
and the new one gets a new ID. So each build job passes the IDs its uploads returned on as job
outputs, which no later job can change, and every job that tests or publishes an archive or the
packages downloads them by those IDs, never by name or pattern. Its download fails when an ID is
gone, and download-artifact fails on a digest that is not the upload's.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"

IMAGES = ["client", "client-standalone", "client-cedar", "server"]


def load(file_name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / file_name).read_text())


def steps_of(job: dict[str, Any]) -> list[dict[str, Any]]:
    return job.get("steps") or []


def needs_of(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def steps_using(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [step for step in steps_of(job) if step.get("uses", "").startswith(f"{action}@")]


def ids_of(artifact_ids: str) -> list[str]:
    """The IDs of an artifact-ids input, as download-artifact splits them."""
    return [found.strip() for found in artifact_ids.split(",") if found.strip()]


# Per workflow: each job that tests or publishes a build's artifacts, the build job, and the
# artifact IDs its download names.
CONSUMERS = {
    "on_release.yml": {
        "test-images": (
            "build-images",
            [f"${{{{ needs.build-images.outputs.{name} }}}}" for name in IMAGES],
        ),
        "publish-images": (
            "build-images",
            ["${{ needs.build-images.outputs[matrix.name] }}"],
        ),
        "test-packages": (
            "build-packages",
            ["${{ needs.build-packages.outputs.packages }}"],
        ),
        "publish-packages": (
            "build-packages",
            ["${{ needs.build-packages.outputs.packages }}"],
        ),
        "verify": (
            "build-packages",
            ["${{ needs.build-packages.outputs.packages }}"],
        ),
        "attest-packages": (
            "build-packages",
            ["${{ needs.build-packages.outputs.packages }}"],
        ),
    },
    "rebuild_images.yml": {
        "test": (
            "build",
            [f"${{{{ needs.build.outputs.{name} }}}}" for name in IMAGES],
        ),
        "publish": ("build", ["${{ needs.build.outputs[matrix.name] }}"]),
    },
}

# Per workflow: each build job, and the outputs it passes on, one per artifact it uploads.
BUILDS = {
    "on_release.yml": {"build-images": IMAGES, "build-packages": ["packages"]},
    "rebuild_images.yml": {"build": IMAGES},
}

CASES = [(file_name, job_id) for file_name, consumers in CONSUMERS.items() for job_id in consumers]
BUILD_CASES = [(file_name, job_id) for file_name, builds in BUILDS.items() for job_id in builds]


@pytest.mark.parametrize(("file_name", "job_id"), CASES)
def test_downloads_what_its_build_uploaded_by_id(file_name: str, job_id: str) -> None:
    """Every download but verify's of the pushed digests, which goes by pattern, is a build's."""
    job = load(file_name)["jobs"][job_id]
    build, expected = CONSUMERS[file_name][job_id]
    (download,) = [
        step
        for step in steps_using(job, "actions/download-artifact")
        if not str(step["with"].get("pattern", "")).startswith("digest-")
    ]

    assert build in needs_of(job)
    assert "name" not in download["with"]
    assert "pattern" not in download["with"]
    assert ids_of(download["with"]["artifact-ids"]) == expected


@pytest.mark.parametrize(("file_name", "job_id"), BUILD_CASES)
def test_passes_on_the_id_of_each_upload(file_name: str, job_id: str) -> None:
    """A matrix job's outputs are combined from its legs.

    An empty output does not override another leg's: each leg sets only its own.
    """
    job = load(file_name)["jobs"][job_id]
    (upload,) = steps_using(job, "actions/upload-artifact")
    steps = steps_of(job)
    (passes,) = [step for step in steps if step.get("id") == "artifact"]

    assert job["outputs"] == {
        name: f"${{{{ steps.artifact.outputs.{name} }}}}" for name in BUILDS[file_name][job_id]
    }
    assert steps.index(passes) > steps.index(upload)
    assert passes["env"]["ARTIFACT_ID"] == (f"${{{{ steps.{upload['id']}.outputs.artifact-id }}}}")
    expected_name = "${{ matrix.name }}" if "strategy" in job else "packages"
    assert passes["env"]["NAME"] == expected_name


@pytest.mark.parametrize("file_name", sorted(CONSUMERS))
def test_no_job_downloads_a_build_artifact_by_name(file_name: str) -> None:
    """Artifacts are fetched by ID, except the digests.

    The digests publish uploads for verify and attest-images are the only artifacts fetched by name.
    """
    for job_id, job in load(file_name)["jobs"].items():
        for download in steps_using(job, "actions/download-artifact"):
            named = download["with"].get("name") or download["with"].get("pattern")
            if named is not None:
                assert named.startswith("digest-"), (job_id, named)


def run_pass_step(
    throwaway_repo: ThrowawayRepo, file_name: str, job_id: str, env: dict[str, str]
) -> tuple[ScriptRun, str]:
    """Run a build job's step that passes the upload's ID on: (its result, its outputs)."""
    job = load(file_name)["jobs"][job_id]
    (step,) = [step for step in steps_of(job) if step.get("id") == "artifact"]
    shell = load(file_name)["defaults"]["run"]["shell"].replace("{0}", "step.sh")
    throwaway_repo.write("step.sh", step["run"])
    throwaway_repo.write("run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True)
    outputs = throwaway_repo.write("outputs", "")
    result = throwaway_repo.run("run-step.sh", env={**env, "GITHUB_OUTPUT": str(outputs)})
    return result, outputs.read_text()


@pytest.mark.parametrize(("file_name", "job_id"), BUILD_CASES)
def test_the_output_names_the_artifact_and_holds_its_id(
    file_name: str, job_id: str, throwaway_repo: ThrowawayRepo
) -> None:
    result, outputs = run_pass_step(
        throwaway_repo,
        file_name,
        job_id,
        {"NAME": "client-cedar", "ARTIFACT_ID": "5123456789"},
    )

    assert result.returncode == 0, result.output
    assert outputs == "client-cedar=5123456789\n"


@pytest.mark.parametrize("artifact_id", ["", "abc", "12 34", "12\nserver=34"])
@pytest.mark.parametrize(("file_name", "job_id"), BUILD_CASES)
def test_fails_when_the_upload_returned_no_id(
    file_name: str, job_id: str, artifact_id: str, throwaway_repo: ThrowawayRepo
) -> None:
    result, outputs = run_pass_step(
        throwaway_repo,
        file_name,
        job_id,
        {"NAME": "server", "ARTIFACT_ID": artifact_id},
    )

    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert outputs == ""


RELEASE_RETENTION = "${{ github.event_name == 'release' && 14 || 3 }}"


def test_a_release_keeps_its_artifacts_two_weeks_and_a_dry_run_three_days() -> None:
    """Re-running failed jobs needs the uploaded archives, packages and digests.

    A re-run of every job builds the images again, and a published version takes no other image.
    """
    uploads = [
        (job_id, step["with"])
        for job_id, job in load("on_release.yml")["jobs"].items()
        for step in steps_using(job, "actions/upload-artifact")
    ]

    assert {job_id for job_id, _ in uploads} == {
        "build-images",
        "build-packages",
        "publish-images",
    }
    for job_id, upload in uploads:
        assert upload["retention-days"] == RELEASE_RETENTION, job_id
