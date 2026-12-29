"""The git refs whose runs may publish OPAL's images.

A release publishes only from a tag that starts with a digit (on_release.yml's version job), and
the weekly rebuild only from master (rebuild_images.yml's resolve job). Both refuse any other ref
before anything is built. The docker-hub environment's deployment rule holds the same refs, so a
workflow file changed on another branch cannot publish either.

The steps run here as the runner runs them, with fake uv and gh commands.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"

# The fake uv prints the version semver2pypi.py would, and leaves a mark that it ran.
UV = 'touch "$RAN"\necho "${@: -1}"\n'
LATEST = "0.10.0"


def run_step(
    repo: ThrowawayRepo, file_name: str, job_id: str, step_name: str, env: dict[str, str]
) -> ScriptRun:
    """Run one run: step of a workflow with the workflow's shell and the given variables."""
    workflow: dict[str, Any] = yaml.safe_load((WORKFLOWS / file_name).read_text())
    (step,) = [step for step in workflow["jobs"][job_id]["steps"] if step["name"] == step_name]
    shell = workflow["defaults"]["run"]["shell"].replace("{0}", "step.sh")
    repo.write("step.sh", step["run"])
    repo.write("run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True)
    return repo.run("run-step.sh", env=env)


class TestReleaseTag:
    """on_release.yml: a release tag is the version, and starts with a digit."""

    @pytest.fixture
    def outputs(self, throwaway_repo: ThrowawayRepo) -> Path:
        throwaway_repo.stub("uv", UV)
        return throwaway_repo.write("outputs", "")

    def set_version(
        self, repo: ThrowawayRepo, outputs: Path, tag: str, *, prerelease: bool, event: str
    ) -> ScriptRun:
        return run_step(
            repo,
            "on_release.yml",
            "version",
            "Set the version",
            {
                "EVENT": event,
                "TAG": tag,
                "IS_PRERELEASE": str(prerelease).lower(),
                "RUN_NUMBER": "7",
                "GITHUB_OUTPUT": str(outputs),
                "RAN": str(repo.tmp / "uv-ran"),
            },
        )

    @pytest.mark.parametrize(
        ("tag", "prerelease"),
        [("0.10.1", False), ("0.10.1-rc.1", True), ("1.0.0", False)],
    )
    def test_a_tag_that_starts_with_a_digit_is_released(
        self, throwaway_repo: ThrowawayRepo, outputs: Path, tag: str, *, prerelease: bool
    ) -> None:
        result = self.set_version(
            throwaway_repo, outputs, tag, prerelease=prerelease, event="release"
        )

        assert result.returncode == 0, result.output
        assert f"tag={tag}\n" in outputs.read_text()
        assert f"pypi={tag}\n" in outputs.read_text()

    @pytest.mark.parametrize("tag", ["test-x", "v0.10.1", "release-0.10.1", ""])
    def test_any_other_tag_stops_the_release_before_anything_runs(
        self, throwaway_repo: ThrowawayRepo, outputs: Path, tag: str
    ) -> None:
        result = self.set_version(throwaway_repo, outputs, tag, prerelease=False, event="release")

        assert result.returncode != 0
        assert f"::error::the tag '{tag}' does not start with a digit" in result.stdout
        assert outputs.read_text() == ""
        assert not (throwaway_repo.tmp / "uv-ran").exists()

    def test_a_dry_run_builds_a_dev_version_whatever_the_tag(
        self, throwaway_repo: ThrowawayRepo, outputs: Path
    ) -> None:
        result = self.set_version(
            throwaway_repo, outputs, "test-x", prerelease=False, event="pull_request"
        )

        assert result.returncode == 0, result.output
        assert "tag=0.0.0-dev7\n" in outputs.read_text()

    def test_every_job_that_builds_or_publishes_needs_the_version_job(self) -> None:
        """A tag the version job refuses builds nothing and publishes nothing."""
        workflow: dict[str, Any] = yaml.safe_load((WORKFLOWS / "on_release.yml").read_text())
        jobs: dict[str, dict[str, Any]] = workflow["jobs"]

        def depends_on_version(job_id: str) -> bool:
            needs = jobs[job_id].get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            return "version" in needs or any(depends_on_version(need) for need in needs)

        independent = [job_id for job_id in jobs if not depends_on_version(job_id)]

        assert independent == ["version"]


class TestRebuildBranch:
    """rebuild_images.yml: only a run of master publishes; a dry run may run anywhere."""

    @pytest.fixture
    def outputs(self, throwaway_repo: ThrowawayRepo) -> Path:
        throwaway_repo.stub("gh", f"echo {LATEST}\n")
        return throwaway_repo.write("outputs", "")

    def choose(
        self, repo: ThrowawayRepo, outputs: Path, ref: str, *, dry_run: bool, tag: str = ""
    ) -> ScriptRun:
        return run_step(
            repo,
            "rebuild_images.yml",
            "resolve",
            "Choose the release",
            {
                "GH_TOKEN": "a-token",
                "INPUT_TAG": tag,
                "DRY_RUN": str(dry_run).lower(),
                "GITHUB_REF": ref,
                "GITHUB_REPOSITORY": "permitio/opal",
                "GITHUB_OUTPUT": str(outputs),
            },
        )

    def test_master_publishes_the_latest_release(
        self, throwaway_repo: ThrowawayRepo, outputs: Path
    ) -> None:
        result = self.choose(throwaway_repo, outputs, "refs/heads/master", dry_run=False)

        assert result.returncode == 0, result.output
        assert outputs.read_text().startswith(f"tag={LATEST}\n")

    @pytest.mark.parametrize("ref", ["refs/heads/a-branch", "refs/tags/0.10.0", ""])
    def test_another_ref_that_would_publish_stops_before_anything_is_built(
        self, throwaway_repo: ThrowawayRepo, outputs: Path, ref: str
    ) -> None:
        result = self.choose(throwaway_repo, outputs, ref, dry_run=False)

        assert result.returncode != 0
        assert "::error::only a run of master publishes" in result.stdout
        assert outputs.read_text() == ""

    def test_a_dry_run_of_another_branch_rebuilds(
        self, throwaway_repo: ThrowawayRepo, outputs: Path
    ) -> None:
        result = self.choose(throwaway_repo, outputs, "refs/heads/a-branch", dry_run=True)

        assert result.returncode == 0, result.output
        assert outputs.read_text().startswith(f"tag={LATEST}\n")

    @pytest.mark.parametrize("tag", ["v0.10.0", "0.10.0-rc.7", "test-x"])
    def test_only_a_ga_tag_that_starts_with_a_digit_is_rebuilt(
        self, throwaway_repo: ThrowawayRepo, outputs: Path, tag: str
    ) -> None:
        result = self.choose(throwaway_repo, outputs, "refs/heads/master", dry_run=True, tag=tag)

        assert result.returncode != 0
        assert f"::error::'{tag}' is not a GA release tag" in result.stdout
