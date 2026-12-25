"""Build provenance attestations for the published package files.

Each sdist and wheel the release (on_release.yml) uploads to PyPI gets a build provenance
attestation, signed by the release workflow and stored with GitHub's attestations API, where
`gh attestation verify` reads it for a file.

The attest-packages job runs after verify, which found on PyPI exactly the files build-packages
made, byte for byte, and it signs those files from the same artifact. Nothing but the failure
notice waits for it: a failure in it leaves the published release whole and the run red, and it
can be run again alone. It runs in no environment, so its ID token gets no upload from PyPI, which
grants that only to the pypi environment.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "on_release.yml"
SECURITY_PAGE = ROOT / "documentation" / "docs" / "overview" / "security.mdx"

JOB = "attest-packages"
REF = "refs/tags/0.10.1"
PACKAGES_ID = "${{ needs.build-packages.outputs.packages }}"
FILES = (
    "opal-common/dist/opal_common-0.10.1-py3-none-any.whl",
    "opal-common/dist/opal_common-0.10.1.tar.gz",
    "opal-server/dist/opal_server-0.10.1-py3-none-any.whl",
)


def jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def needs_of(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def steps_using(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [step for step in job["steps"] if step.get("uses", "").startswith(f"{action}@")]


def check_step() -> dict[str, Any]:
    """The step that reads the attestations back through GitHub's API."""
    (step,) = [
        step for step in jobs()[JOB]["steps"] if "gh attestation verify" in step.get("run", "")
    ]
    return step


def run_check(throwaway_repo: ThrowawayRepo, packages: Path, gh: str) -> ScriptRun:
    """Run the check step with the workflow's shell and a fake gh, as the runner does."""
    shell = yaml.safe_load(WORKFLOW.read_text())["defaults"]["run"]["shell"]
    throwaway_repo.stub("gh", gh)
    throwaway_repo.write("step.sh", check_step()["run"])
    throwaway_repo.write(
        "run-step.sh",
        f"#!/usr/bin/env bash\nexec {shell.replace('{0}', 'step.sh')}\n",
        executable=True,
    )
    return throwaway_repo.run(
        "run-step.sh",
        env={"PACKAGES": str(packages), "GITHUB_REPOSITORY": "permitio/opal", "GITHUB_REF": REF},
    )


def built(tmp_path: Path, *files: str) -> Path:
    """The packages artifact as the job downloads it: each project's files under its dist/."""
    packages = tmp_path / "packages"
    packages.mkdir()
    for relative in files:
        path = packages / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative)
    return packages


def test_attests_on_a_release_once_verify_compared_pypi_with_the_build() -> None:
    all_jobs = jobs()
    job = all_jobs[JOB]

    assert job["if"] == "github.event_name == 'release'"
    assert needs_of(job) == {"build-packages", "verify"}
    assert {"build-packages", "publish-packages"} <= needs_of(all_jobs["verify"])


def test_holds_only_what_signing_needs() -> None:
    """The ID token signs and the attestations scope stores; nothing reads the checkout.

    The token is of no environment: PyPI trusted publishing takes only one of pypi.
    """
    job = jobs()[JOB]
    text = yaml.safe_dump(job)

    assert job["permissions"] == {"id-token": "write", "attestations": "write"}
    assert "environment" not in job
    assert "secrets." not in text
    assert "vars." not in text
    assert steps_using(job, "actions/checkout") == []


def test_signs_every_file_of_the_artifact_verify_compared() -> None:
    all_jobs = jobs()
    (download,) = steps_using(all_jobs[JOB], "actions/download-artifact")
    (verified,) = [
        step
        for step in steps_using(all_jobs["verify"], "actions/download-artifact")
        if "artifact-ids" in step["with"]
    ]
    (attest,) = steps_using(all_jobs[JOB], "actions/attest")

    assert download["with"]["artifact-ids"] == verified["with"]["artifact-ids"] == PACKAGES_ID
    assert attest["with"] == {"subject-path": f"{download['with']['path']}/opal-*/dist/*"}
    assert check_step()["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PACKAGES": download["with"]["path"],
    }


def test_nothing_but_the_failure_notice_waits_for_it() -> None:
    assert {job_id for job_id, job in jobs().items() if JOB in needs_of(job)} == {"notify"}


def test_reads_the_attestations_back_after_signing() -> None:
    steps = jobs()[JOB]["steps"]

    assert steps.index(check_step()) > steps.index(steps_using(jobs()[JOB], "actions/attest")[-1])


def test_the_check_verifies_each_file_with_the_signer_workflow_and_its_ref(
    throwaway_repo: ThrowawayRepo, tmp_path: Path
) -> None:
    packages = built(tmp_path, *FILES)
    calls = tmp_path / "gh-calls"

    result = run_check(throwaway_repo, packages, f'printf "%s\\n" "$*" >>"{calls}"\n')

    assert result.returncode == 0, result.output
    assert sorted(calls.read_text().splitlines()) == sorted(
        f"attestation verify {packages / relative} --repo permitio/opal --signer-workflow "
        f"permitio/opal/.github/workflows/on_release.yml --source-ref {REF}"
        for relative in FILES
    )


def test_a_file_that_does_not_verify_fails_the_job_after_every_file_is_checked(
    throwaway_repo: ThrowawayRepo, tmp_path: Path
) -> None:
    packages = built(tmp_path, *FILES)
    calls = tmp_path / "gh-calls"
    gh = (
        f'printf "%s\\n" "$3" >>"{calls}"\n'
        'if [[ $3 == *.tar.gz ]]; then echo "no attestations found" >&2; exit 1; fi\n'
    )

    result = run_check(throwaway_repo, packages, gh)

    assert result.returncode != 0
    assert "no attestations found" in result.stderr
    assert len(calls.read_text().splitlines()) == len(FILES)


def test_the_check_fails_without_a_package_file(
    throwaway_repo: ThrowawayRepo, tmp_path: Path
) -> None:
    packages = built(tmp_path)
    calls = tmp_path / "gh-calls"

    result = run_check(throwaway_repo, packages, f'echo called >>"{calls}"\n')

    assert result.returncode != 0
    assert "::error::no package file" in result.stdout
    assert not calls.exists()


def test_the_security_page_shows_how_to_verify_a_package_file() -> None:
    page = " ".join(SECURITY_PAGE.read_text().replace("\\\n", " ").split())

    assert (
        "gh attestation verify dist/opal_server-<version>-py3-none-any.whl --repo permitio/opal "
        "--signer-workflow permitio/opal/.github/workflows/on_release.yml "
        "--source-ref refs/tags/<tag>"
    ) in page


@pytest.mark.parametrize(
    "line",
    [
        "identity=https://github.com/permitio/opal/.github/workflows/on_release.yml@refs/tags/<tag>",
        "--certificate-oidc-issuer https://token.actions.githubusercontent.com",
        "pypi-attestations verify pypi --repository https://github.com/permitio/opal <file URL>",
    ],
)
def test_the_security_page_names_the_release_workflow_for_the_other_tools(line: str) -> None:
    assert line in SECURITY_PAGE.read_text()
