"""Build provenance attestations for the published images.

Each image that the release (on_release.yml) or the weekly rebuild (rebuild_images.yml) publishes
gets a build provenance attestation, signed by that workflow and stored with GitHub's attestations
API, where `gh attestation verify` reads it.

BuildKit's provenance and SBOM travel inside the image index unsigned: whoever can push to the
registry can write a matching one. The attestation is signed with the run's GitHub ID token, so it
names the workflow and the ref that ran it.

The attest-images job runs after the publish and its verify, and nothing but the failure notice
waits for it: a failure in it leaves the published release whole and the run red, and it can be
run again alone. It runs in no environment, so its ID token gets no push from Docker Hub and no
upload to PyPI, which grant those only to the docker-hub and pypi environments, and it writes
nothing to the registry.
"""

import re
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
SECURITY_PAGE = ROOT / "documentation" / "docs" / "overview" / "security.mdx"

JOB = "attest-images"


class Publisher(NamedTuple):
    """A workflow that publishes the images.

    Attributes:
        publish: The job that pushes them.
        condition: The if: of the attestation job; None when it runs whenever its needs succeeded.
        ref: The ref of a run that publishes, such as a release's tag.
        documented_ref: How the security page writes that ref.
    """

    publish: str
    condition: str | None
    ref: str
    documented_ref: str


PUBLISHERS = {
    "on_release.yml": Publisher(
        "publish-images",
        "github.event_name == 'release'",
        "refs/tags/0.10.0",
        "refs/tags/<tag>",
    ),
    "rebuild_images.yml": Publisher("publish", None, "refs/heads/master", "refs/heads/master"),
}

IMAGES = {
    "permitio/opal-client",
    "permitio/opal-client-standalone",
    "permitio/opal-client-cedar",
    "permitio/opal-server",
}

ATTEST_LINE = re.compile(r"\s+uses: actions/attest@[0-9a-f]{40}  # v\d+\.\d+\.\d+")
DIGEST = "sha256:" + "0123456789abcdef" * 4


# No artifact-metadata: actions/attest writes a storage record only for an attestation it pushes to
# the registry, and neither job pushes one.
EXPECTED_PERMISSIONS = {"contents": "read", "id-token": "write", "attestations": "write"}


def load(file_name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / file_name).read_text())


def steps_of(job: dict[str, Any]) -> list[dict[str, Any]]:
    return job.get("steps") or []


def needs_of(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def steps_using(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [step for step in steps_of(job) if step.get("uses", "").startswith(f"{action}@")]


def step_using(job: dict[str, Any], action: str) -> dict[str, Any]:
    (step,) = steps_using(job, action)
    return step


def step_with_id(job: dict[str, Any], step_id: str) -> dict[str, Any]:
    (step,) = [step for step in steps_of(job) if step.get("id") == step_id]
    return step


def check_step(job: dict[str, Any]) -> dict[str, Any]:
    """The step that reads the attestation back through GitHub's API."""
    (step,) = [step for step in steps_of(job) if "gh attestation verify" in step.get("run", "")]
    return step


def run_step(
    throwaway_repo: ThrowawayRepo, file_name: str, step: dict[str, Any], env: dict[str, str]
) -> ScriptRun:
    """Run a step's script with the workflow's shell, as the runner does."""
    shell = load(file_name)["defaults"]["run"]["shell"].replace("{0}", "step.sh")
    throwaway_repo.write("step.sh", step["run"])
    throwaway_repo.write("run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True)
    return throwaway_repo.run("run-step.sh", env=env)


@pytest.fixture(params=sorted(PUBLISHERS))
def file_name(request: pytest.FixtureRequest) -> str:
    return cast(str, request.param)


def test_attests_once_the_published_images_are_verified(file_name: str) -> None:
    jobs = load(file_name)["jobs"]
    publisher = PUBLISHERS[file_name]
    job = jobs[JOB]

    assert needs_of(job) == {"verify"}
    assert publisher.publish in needs_of(jobs["verify"])
    assert job.get("if") == publisher.condition


def test_attests_every_image_its_publish_pushes(file_name: str) -> None:
    jobs = load(file_name)["jobs"]
    publish = PUBLISHERS[file_name].publish

    def legs(job_id: str) -> set[tuple[str, str]]:
        include = jobs[job_id]["strategy"]["matrix"]["include"]
        return {(leg["name"], leg["repository"]) for leg in include}

    assert legs(JOB) == legs(publish)
    assert {repository for _, repository in legs(JOB)} == IMAGES
    assert jobs[JOB]["strategy"]["fail-fast"] is False


def test_holds_only_what_signing_needs(file_name: str) -> None:
    """Neither the download, the signing nor gh's check reads the repository's contents.

    The ID token signs and the attestations scope stores. The token is of no environment: Docker Hub
    grants push, and PyPI trusted publishing, only to docker-hub and pypi.
    """
    job = load(file_name)["jobs"][JOB]
    text = yaml.safe_dump(job)

    assert job["permissions"] == EXPECTED_PERMISSIONS
    assert "environment" not in job
    assert "secrets." not in text
    assert "vars." not in text
    assert not any(
        step.get("uses", "").startswith("docker/login-action@") for step in steps_of(job)
    )


def test_signs_the_digest_its_publish_pushed_and_writes_nothing_to_the_registry(
    file_name: str,
) -> None:
    jobs = load(file_name)["jobs"]
    upload = step_using(jobs[PUBLISHERS[file_name].publish], "actions/upload-artifact")
    download = step_using(jobs[JOB], "actions/download-artifact")
    read = step_with_id(jobs[JOB], "digest")
    attest, sbom_attest = steps_using(jobs[JOB], "actions/attest")

    assert download["with"]["name"] == upload["with"]["name"] == "digest-${{ matrix.name }}"
    assert read["env"]["FILE"] == f"{download['with']['path']}/digest"
    assert attest["with"] == {
        "subject-name": "index.docker.io/${{ matrix.repository }}",
        "subject-digest": "${{ steps.digest.outputs.digest }}",
        "push-to-registry": False,
    }
    assert sbom_attest["with"] == {
        "subject-name": "index.docker.io/${{ matrix.repository }}",
        "subject-digest": "${{ steps.digest.outputs.digest }}",
        "sbom-path": "${{ runner.temp }}/sbom-${{ matrix.name }}.spdx.json",
        "push-to-registry": False,
    }


def test_pins_the_signing_action_to_a_commit_with_its_version(file_name: str) -> None:
    lines = [
        line
        for line in (WORKFLOWS / file_name).read_text().splitlines()
        if "actions/attest@" in line
    ]
    signing_steps = [
        step
        for job in load(file_name)["jobs"].values()
        for step in steps_using(job, "actions/attest")
    ]

    assert len(steps_using(load(file_name)["jobs"][JOB], "actions/attest")) == 2
    assert len(lines) == len(signing_steps)
    for line in lines:
        assert ATTEST_LINE.fullmatch(line), line


def test_nothing_but_the_failure_notice_waits_for_it(file_name: str) -> None:
    """A failed attestation leaves a complete release and a red run.

    The publish jobs and verify run before it and never depend on it.
    """
    jobs = load(file_name)["jobs"]

    assert {job_id for job_id, job in jobs.items() if JOB in needs_of(job)} == {"notify"}


def test_reads_the_attestation_back_after_signing(file_name: str) -> None:
    job = load(file_name)["jobs"][JOB]
    steps = steps_of(job)
    check = check_step(job)

    assert steps.index(check) > steps.index(steps_using(job, "actions/attest")[-1])
    assert check["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "IMAGE": "index.docker.io/${{ matrix.repository }}@${{ steps.digest.outputs.digest }}",
        "SBOM": "${{ runner.temp }}/sbom-${{ matrix.name }}.spdx.json",
    }


def sbom_env(throwaway_repo: ThrowawayRepo) -> dict[str, str]:
    """The SBOM the check reads its predicate type from: an SPDX 2.3 document."""
    throwaway_repo.copy(".github/scripts/sbom_predicate.py")
    sbom = throwaway_repo.root / "sbom.spdx.json"
    sbom.write_text('{"spdxVersion": "SPDX-2.3"}')
    return {"SBOM": str(sbom)}


def test_the_check_verifies_the_signer_workflow_and_its_ref(
    file_name: str, throwaway_repo: ThrowawayRepo
) -> None:
    """The same check the security page gives, with the pushed digest for the tag."""
    ref = PUBLISHERS[file_name].ref
    calls = throwaway_repo.root / "gh-calls"
    throwaway_repo.stub("gh", f'printf "%s\\n" "$@" >>"{calls}"\n')
    step = check_step(load(file_name)["jobs"][JOB])

    result = run_step(
        throwaway_repo,
        file_name,
        step,
        {
            "IMAGE": f"index.docker.io/permitio/opal-client@{DIGEST}",
            "GITHUB_REPOSITORY": "permitio/opal",
            "GITHUB_REF": ref,
            **sbom_env(throwaway_repo),
        },
    )

    assert result.returncode == 0, result.output
    verify = [
        "attestation",
        "verify",
        f"oci://index.docker.io/permitio/opal-client@{DIGEST}",
        "--repo",
        "permitio/opal",
        "--signer-workflow",
        f"permitio/opal/.github/workflows/{file_name}",
        "--source-ref",
        ref,
    ]
    assert calls.read_text().splitlines() == [
        *verify,
        *verify,
        "--predicate-type",
        "https://spdx.dev/Document/v2.3",
    ]


def test_the_job_fails_when_the_attestation_does_not_verify(
    file_name: str, throwaway_repo: ThrowawayRepo
) -> None:
    throwaway_repo.stub("gh", "echo 'no attestations found' >&2\nexit 1\n")
    step = check_step(load(file_name)["jobs"][JOB])

    result = run_step(
        throwaway_repo,
        file_name,
        step,
        {
            "IMAGE": f"index.docker.io/permitio/opal-client@{DIGEST}",
            "GITHUB_REPOSITORY": "permitio/opal",
            "GITHUB_REF": PUBLISHERS[file_name].ref,
            **sbom_env(throwaway_repo),
        },
    )

    assert result.returncode != 0
    assert "no attestations found" in result.stderr


def read_digest(
    throwaway_repo: ThrowawayRepo, file_name: str, content: str | None
) -> tuple[ScriptRun, str]:
    """Run the step that reads the pushed digest: (its result, its outputs)."""
    step = step_with_id(load(file_name)["jobs"][JOB], "digest")
    digest_file = throwaway_repo.root / "digest"
    if content is not None:
        digest_file.write_text(content)
    outputs = throwaway_repo.write("outputs", "")

    result = run_step(
        throwaway_repo,
        file_name,
        step,
        {"FILE": str(digest_file), "GITHUB_OUTPUT": str(outputs)},
    )
    return result, outputs.read_text()


def test_passes_on_the_digest_publish_wrote(file_name: str, throwaway_repo: ThrowawayRepo) -> None:
    result, outputs = read_digest(throwaway_repo, file_name, f"{DIGEST}\n")

    assert result.returncode == 0, result.output
    assert outputs == f"digest={DIGEST}\n"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "sha256:0123",
        DIGEST.upper(),
        DIGEST.removeprefix("sha256:"),
        "sha512:" + "0" * 128,
        f"{DIGEST}\ndigest=sha256:{'f' * 64}",
        f"{DIGEST} ",
    ],
    ids=[
        "empty",
        "short",
        "upper-case",
        "no-algorithm",
        "sha512",
        "two-lines",
        "trailing",
    ],
)
def test_attests_nothing_when_the_digest_is_not_one_sha256(
    file_name: str, throwaway_repo: ThrowawayRepo, content: str | None
) -> None:
    result, outputs = read_digest(throwaway_repo, file_name, content)

    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert "nothing was attested" in result.stdout
    assert outputs == ""


def test_attests_nothing_without_the_digest_file(
    file_name: str, throwaway_repo: ThrowawayRepo
) -> None:
    result, outputs = read_digest(throwaway_repo, file_name, None)

    assert result.returncode != 0
    assert outputs == ""


def test_the_security_page_shows_how_to_verify_what_the_workflow_signs(file_name: str) -> None:
    ref = PUBLISHERS[file_name].documented_ref
    page = " ".join(SECURITY_PAGE.read_text().replace("\\\n", " ").split())

    assert (
        "--repo permitio/opal --signer-workflow "
        f"permitio/opal/.github/workflows/{file_name} --source-ref {ref}"
    ) in page
