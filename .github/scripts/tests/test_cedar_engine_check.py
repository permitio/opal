"""Checks the Cedar client's engine check in the release and in the weekly rebuild.

The release (on_release.yml) and the weekly rebuild (rebuild_images.yml) both run it.

The example stack runs the OPA client only, so each workflow starts the Cedar
client's image on its own and waits for its engine's health check before any
image is published. The rebuild upgrades every Wolfi package under the
cedar-agent binary, so it runs the check as the release does.

When the engine never answers, the step prints the container's logs and state
before its error line: the container is started without --rm, which would
remove it, and with it both, as soon as it exits.

Each test runs the step's script with the workflow's shell, as the runner does,
with fakes of docker and scripts/wait-for.sh.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from conftest import ScriptRun, ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
STEP = "Check that the Cedar client starts its engine"

# The job that tests the images, per workflow.
TEST_JOBS = {"on_release.yml": "test-images", "rebuild_images.yml": "test"}

# The fake docker records each call. A container run with --rm is gone once it exits, as with
# real docker: logs and inspect then fail. FAKE_ENGINE_UP=1 keeps the container running.
FAKE_DOCKER = r"""set -euo pipefail
printf '%s\n' "$*" >>"$FAKE_DIR/docker.log"
case $1 in
  run)
    if [[ " $* " == *" --rm "* && -z ${FAKE_ENGINE_UP:-} ]]; then
      touch "$FAKE_DIR/removed"
    fi
    echo 0123456789ab
    ;;
  logs | inspect)
    if [[ -f $FAKE_DIR/removed ]]; then
      echo "Error response from daemon: No such container: client-cedar" >&2
      exit 1
    fi
    if [[ $1 == logs ]]; then
      echo "cedar-agent: error: the configuration has no addr"
    else
      echo "exited exit 1"
    fi
    ;;
  stop | rm) ;;
  *) exit 99 ;;
esac
"""


def load(file_name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / file_name).read_text())


def steps_of(file_name: str) -> list[dict[str, Any]]:
    return load(file_name)["jobs"][TEST_JOBS[file_name]]["steps"]


def cedar_step(file_name: str) -> dict[str, Any]:
    (step,) = [step for step in steps_of(file_name) if step.get("name") == STEP]
    return step


@pytest.fixture(params=sorted(TEST_JOBS))
def file_name(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def run_check(
    throwaway_repo: ThrowawayRepo, file_name: str, *, engine_up: bool
) -> tuple[ScriptRun, list[str]]:
    """Runs the step with the workflow's shell and returns its result and docker's calls."""
    fake = throwaway_repo.root / "fake"
    fake.mkdir()
    throwaway_repo.stub("docker", FAKE_DOCKER)
    wait_for_exit = 0 if engine_up else 1
    throwaway_repo.write(
        "scripts/wait-for.sh",
        f"#!/usr/bin/env bash\nexit {wait_for_exit}\n",
        executable=True,
    )
    shell = load(file_name)["defaults"]["run"]["shell"].replace("{0}", "step.sh")
    throwaway_repo.write("step.sh", cedar_step(file_name)["run"])
    throwaway_repo.write("run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True)
    env = {"FAKE_DIR": str(fake)}
    if engine_up:
        env["FAKE_ENGINE_UP"] = "1"
    result = throwaway_repo.run("run-step.sh", env=env)
    return result, (fake / "docker.log").read_text().splitlines()


def test_runs_after_the_images_load_and_before_the_example_stack(file_name: str) -> None:
    names = [step.get("name", "") for step in steps_of(file_name)]
    runs = [step.get("run", "") for step in steps_of(file_name)]
    check = names.index(STEP)
    (load_images,) = [i for i, run in enumerate(runs) if "docker-daemon:" in run]
    (stack_up,) = [i for i, run in enumerate(runs) if "docker compose" in run and "up -d" in run]

    assert load_images < check < stack_up
    assert "permitio/opal-client-cedar:test" in runs[check]


def test_passes_and_removes_the_container_when_the_engine_answers(
    file_name: str, throwaway_repo: ThrowawayRepo
) -> None:
    result, calls = run_check(throwaway_repo, file_name, engine_up=True)

    assert result.returncode == 0, result.output
    assert "::error::" not in result.stdout
    assert calls[-1] == "rm -f client-cedar"


def test_prints_the_logs_state_and_error_when_the_engine_never_answers(
    file_name: str, throwaway_repo: ThrowawayRepo
) -> None:
    result, calls = run_check(throwaway_repo, file_name, engine_up=False)

    assert result.returncode != 0
    assert "--rm" not in calls[0].split()
    assert "cedar-agent: error: the configuration has no addr" in result.stdout
    assert "exited exit 1" in result.stdout
    assert "::error::permitio/opal-client-cedar:test did not start its engine" in result.stdout
