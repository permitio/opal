"""Tests of .github/scripts/image_gate.py: which findings block an image and how waivers apply.

Its exit codes and failure paths are tested too, and its output stays inside a stop-commands block.

Each test runs the script in a throwaway copy of the repository where
docker, curl, trivy.sh and fetch-tool.sh are fakes: ``docker image save``
writes an archive that names the image, ``docker run`` answers as Grype with
the report the test wrote for that image, git ls-remote answers with the commit
of cedar-agent's tag, curl writes a Cargo.lock for the cedar-agent binary of the
Cedar image, and trivy.sh writes the findings the test wrote for the image or
for that lock. No test uses the network or Docker.
"""

import datetime as dt
import importlib.util
import json
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

if TYPE_CHECKING:
    from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/image_gate.py"
SPEC = importlib.util.spec_from_file_location(
    "image_gate", Path(__file__).resolve().parents[1] / "image_gate.py"
)
assert SPEC is not None
assert SPEC.loader is not None
image_gate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = image_gate
SPEC.loader.exec_module(image_gate)

TODAY = cast("dt.date", image_gate.local_today())
SERVER = "permitio/opal-server:test"
CLIENT = "permitio/opal-client:test"
CEDAR = "permitio/opal-client-cedar:test"
CEDAR_ARM = "permitio/opal-client-cedar:test-arm64"
# The cedar-agent release of the Cedar image, which the gate reads to fetch its Cargo.lock.
CEDAR_SOURCE = "docker/cedar-agent/source.toml"
CEDAR_COMMIT = "0123456789abcdef0123456789abcdef01234567"
CEDAR_LOCK_URL = f"https://raw.githubusercontent.com/permitio/cedar-agent/{CEDAR_COMMIT}/Cargo.lock"
# How trivy.sh's fake and the reports name the findings of that lock.
CEDAR_LOCK = "cedar-agent-lock"
# The Grype pin, as a path from the repository root, where the script reads it.
GRYPE_PIN = image_gate.GRYPE_DOCKERFILE.relative_to(image_gate.ROOT).as_posix()

FAKE_DOCKER = r"""set -euo pipefail
printf '%s\n' "$*" >>"$FAKE_LOG/docker"
name() { tr '/:@' '___' <<<"$1"; }
case $1 in
image)
  out=$4
  image=$5
  if [[ " ${FAKE_DOCKER_MISSING:-} " == *" $image "* ]]; then
    echo "Error response from daemon: reference does not exist" >&2
    exit 1
  fi
  printf '%s\n' "$image" >"$out"
  ;;
run)
  printf '%s %s\n' "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" >>"$FAKE_LOG/grype-env"
  archive=''
  for arg in "$@"; do
    [[ $arg != *:/scan/image.tar:ro ]] || archive=${arg%:/scan/image.tar:ro}
  done
  image=$(cat -- "$archive")
  if [[ -n ${FAKE_GRYPE_FAILS:-} ]]; then
    echo "failed to load vulnerability db" >&2
    exit 1
  fi
  report=$FAKE_REPORTS/grype-$(name "$image").json
  if [[ -f $report ]]; then
    cat -- "$report"
  else
    echo '{"matches": [], "distro": {"name": "wolfi", "version": "20230201"}}'
  fi
  ;;
*) exit 99 ;;
esac
"""

FAKE_TRIVY = r"""set -euo pipefail
name() { tr '/:@' '___' <<<"$1"; }
printf '%s %s %s\n' "$*" "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" >>"$FAKE_LOG/trivy"
if [[ $2 == cargo-lock:* ]]; then
  image=cedar-agent-lock
  cp -- "${2#cargo-lock:}" "$FAKE_LOG/scanned.lock"
  if [[ -n ${FAKE_TRIVY_LOCK_FAILS:-} ]]; then
    echo "trivy: Trivy listed 0 packages for $2, which has 1 [[package]] tables"
    echo "trivy: DID NOT RUN"
    exit 2
  fi
else
  image=$(cat -- "${2#archive:}")
fi
echo "::error::trivy.sh output that must not be a workflow command"
[[ -z ${FAKE_TRIVY_FAILS:-} ]] || { echo "trivy: DID NOT RUN"; exit 2; }
findings=$FAKE_REPORTS/trivy-$(name "$image").jsonl
if [[ -f $findings ]]; then cp -- "$findings" "$3"; else : >"$3"; fi
echo "trivy: PASS"
"""

FAKE_CURL = r"""set -euo pipefail
printf '%s %s %s\n' "$*" "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" >>"$FAKE_LOG/curl"
if [[ -n ${FAKE_CURL_FAILS:-} ]]; then
  echo "curl: (22) The requested URL returned error: 404" >&2
  exit 22
fi
out=''
while [[ $# -gt 0 ]]; do
  [[ $1 != --output ]] || out=$2
  shift
done
printf '[[package]]\nname = "hashbrown"\nversion = "0.15.0"\n' >"$out"
"""

# git ls-remote of cedar-agent: the tag's line names FAKE_TAG_COMMIT (by default the source's
# commit; none when empty), and the peeled line of an annotated tag FAKE_PEELED_COMMIT when set.
FAKE_GIT = r"""set -euo pipefail
printf '%s %s %s\n' "$*" "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" >>"$FAKE_LOG/git"
if [[ -n ${FAKE_GIT_FAILS:-} ]]; then
  echo "fatal: unable to access 'https://github.com/permitio/cedar-agent/'" >&2
  exit 128
fi
tag_ref=${*: -2:1}
commit=${FAKE_TAG_COMMIT-0123456789abcdef0123456789abcdef01234567}
[[ -z $commit ]] || printf '%s\t%s\n' "$commit" "$tag_ref"
[[ -z ${FAKE_PEELED_COMMIT:-} ]] || printf '%s\t%s^{}\n' "$FAKE_PEELED_COMMIT" "$tag_ref"
"""

CEDAR_SOURCE_TOML = f"""\
# The cedar-agent release of the test.
tag = "9.9.9"
commit = "{CEDAR_COMMIT}"
"""

FAKE_FETCH_TOOL = r"""set -euo pipefail
printf '%s\n' "$1" >>"$FAKE_LOG/fetch-tool"
[[ -z ${FAKE_FETCH_FAILS:-} ]] || { echo "fetch-tool: download failed"; exit 2; }
echo "$PWD/bin/$1"
"""


def trivy(
    vuln_id: str,
    severity: str = "high",
    fix: str = "2.0",
    package: str = "pkg",
    version: str = "1.0",
    **extra: object,
) -> dict[str, object]:
    """A finding line as trivy.sh writes it."""
    entry = {
        "id": vuln_id,
        "package": package,
        "version": version,
        "fix": fix,
        "severity": severity,
        "aliases": [],
    }
    entry.update(extra)
    return entry


def grype(
    vuln_id: str,
    severity: str = "High",
    fix: tuple[str, ...] = ("2.0",),
    package: str = "pkg",
    version: str = "1.0",
    *,
    related: tuple[str, ...] = (),
) -> dict[str, object]:
    """A match as Grype's JSON report lists it."""
    return {
        "vulnerability": {
            "id": vuln_id,
            "severity": severity,
            "fix": {"versions": list(fix), "state": "fixed" if fix else "not-fixed"},
        },
        "relatedVulnerabilities": [{"id": alias} for alias in related],
        "artifact": {"name": package, "version": version, "type": "python"},
    }


def waiver(
    vuln_id: str = "CVE-2026-1",
    package: str = "pkg",
    expires: dt.date | None = None,
    **extra: object,
) -> str:
    """One [[waiver]] table."""
    expires = expires or TODAY + dt.timedelta(days=30)
    lines = [
        "[[waiver]]",
        f'id = "{vuln_id}"',
        f'package = "{package}"',
        f"expires = {expires.isoformat()}",
        'reason = "accepted for the test"',
    ]
    for key, value in extra.items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


class Gate:
    """A throwaway repository with image_gate.py and fakes of what it runs."""

    def __init__(self, repo: ThrowawayRepo, tmp_path: Path) -> None:
        self.repo = repo
        self.log = tmp_path / "log"
        self.reports = tmp_path / "reports"
        self.log.mkdir()
        self.reports.mkdir()
        repo.copy(SCRIPT)
        repo.write(
            ".github/scripts/trivy.sh", "#!/usr/bin/env bash\n" + FAKE_TRIVY, executable=True
        )
        repo.write(
            ".github/scripts/fetch-tool.sh",
            "#!/usr/bin/env bash\n" + FAKE_FETCH_TOOL,
            executable=True,
        )
        repo.stub("docker", FAKE_DOCKER)
        repo.stub("curl", FAKE_CURL)
        repo.stub("git", FAKE_GIT)
        repo.copy(GRYPE_PIN)
        repo.write(CEDAR_SOURCE, CEDAR_SOURCE_TOML)
        self.waivers("")

    @staticmethod
    def _name(image: str) -> str:
        return re.sub(r"[/:@]", "_", image)

    def trivy(self, image: str, *findings: dict[str, Any]) -> None:
        path = self.reports / f"trivy-{self._name(image)}.jsonl"
        path.write_text("".join(json.dumps(finding) + "\n" for finding in findings))

    def grype(self, image: str, *matches: dict[str, Any], raw: str | None = None) -> None:
        path = self.reports / f"grype-{self._name(image)}.json"
        report = {"matches": list(matches), "distro": {"name": "wolfi"}}
        path.write_text(raw if raw is not None else json.dumps(report))

    def waivers(self, text: str) -> None:
        self.repo.write(".github/image-waivers.toml", text)

    def run(self, *args: str, **env: str) -> ScriptRun:
        return self.repo.run(
            SCRIPT,
            *args,
            env={"FAKE_LOG": str(self.log), "FAKE_REPORTS": str(self.reports), **env},
        )

    def logged(self, name: str) -> list[str]:
        path = self.log / name
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def gate(throwaway_repo: ThrowawayRepo, tmp_path: Path) -> Gate:
    return Gate(throwaway_repo, tmp_path)


def commands(stdout: str) -> list[str]:
    """The lines after the stop-commands block: the verdict."""
    lines = stdout.splitlines()
    token_match = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[0])
    assert token_match is not None
    token = token_match.group(1)
    return lines[lines.index(f"::{token}::") + 1 :]


def test_passes_an_image_without_findings(gate: Gate) -> None:
    result = gate.run(SERVER, CLIENT)

    assert result.returncode == 0, result.output
    assert commands(result.stdout) == ["image-gate: PASS"]
    docker = gate.logged("docker")
    assert [line.split()[:2] for line in docker] == [
        ["image", "save"],
        ["run", "--rm"],
        ["image", "save"],
        ["run", "--rm"],
    ]
    grype_image = image_gate.grype_image(image_gate.GRYPE_DOCKERFILE)
    assert f" {grype_image} docker-archive:/scan/image.tar --by-cve " in (docker[1] + " ")
    assert f" --user {os.getuid()}:{os.getgid()} " in docker[1]
    assert len(gate.logged("trivy")) == 2
    assert all(line.startswith("report archive:") for line in gate.logged("trivy"))
    assert gate.logged("fetch-tool") == ["trivy"]
    assert gate.logged("curl") == [], "only the Cedar image has cedar-agent's crates"


def test_deletes_each_archive_after_its_scans(gate: Gate) -> None:
    result = gate.run(SERVER, CLIENT, RUNNER_TEMP=str(gate.repo.tmp))

    assert result.returncode == 0, result.output
    (work,) = gate.repo.tmp.glob("image-gate.*")
    assert list(work.glob("*.tar")) == []
    assert len(list(work.glob("trivy-*.jsonl"))) == 2


def test_a_fixable_high_finding_of_trivy_blocks(gate: Gate) -> None:
    gate.trivy(SERVER, trivy("CVE-2026-1", "high", "2.0"))

    result = gate.run(SERVER, CLIENT)

    assert result.returncode == 1, result.output
    assert "image-gate:   blocks: CVE-2026-1 high pkg 1.0, fixed in 2.0 (Trivy)" in (result.stdout)
    verdict = commands(result.stdout)
    assert verdict[0].startswith(f"::error title=Image gate::{SERVER}: 1 fixable HIGH")
    assert verdict[-1] == "image-gate: FAIL"
    assert not any(CLIENT in line for line in verdict)


def test_a_fixable_critical_finding_only_grype_reports_blocks(gate: Gate) -> None:
    gate.grype(CLIENT, grype("CVE-2026-2", "Critical", ("3.14.11",), "python", "3.14.10"))

    result = gate.run(SERVER, CLIENT)

    assert result.returncode == 1, result.output
    assert "blocks: CVE-2026-2 critical python 3.14.10, fixed in 3.14.11 (Grype)" in result.stdout


@pytest.mark.parametrize(
    "finding",
    [
        pytest.param(trivy("CVE-2026-3", "high", ""), id="high without a fix"),
        pytest.param(trivy("CVE-2026-3", "medium", "2.0"), id="medium with a fix"),
        pytest.param(trivy("CVE-2026-3", "", "2.0"), id="unknown severity"),
    ],
)
def test_a_finding_that_is_not_fixable_and_severe_passes(
    gate: Gate, finding: dict[str, object]
) -> None:
    gate.trivy(SERVER, finding)
    gate.grype(SERVER, grype("CVE-2026-4", "High", ()))

    result = gate.run(SERVER)

    assert result.returncode == 0, result.output
    assert "findings by scanner: Trivy 1, Grype 1; 0 block, 0 waived" in result.stdout


def test_a_finding_both_scanners_report_is_one_line(gate: Gate) -> None:
    gate.trivy(SERVER, trivy("CVE-2026-5"))
    gate.grype(SERVER, grype("CVE-2026-5"))

    result = gate.run(SERVER)

    assert result.returncode == 1
    assert result.stdout.count("blocks: CVE-2026-5") == 1
    assert "fixed in 2.0 (Trivy, Grype)" in result.stdout


@pytest.mark.parametrize(
    ("waived", "finding"),
    [
        pytest.param(waiver("CVE-2026-6"), trivy("CVE-2026-6"), id="by id"),
        pytest.param(
            waiver("GHSA-aaaa-bbbb-cccc"),
            trivy("CVE-2026-6", aliases=["GHSA-aaaa-bbbb-cccc"]),
            id="by an alias",
        ),
        pytest.param(
            waiver("CVE-2026-6", package="Some_Package"),
            trivy("CVE-2026-6", package="some.package"),
            id="package name spelled differently",
        ),
        pytest.param(
            waiver("CVE-2026-6", version="1.0", images=["permitio/opal-server"]),
            trivy("CVE-2026-6"),
            id="with the version and the image",
        ),
    ],
)
def test_a_waiver_in_force_waives_the_finding(
    gate: Gate, waived: str, finding: dict[str, object]
) -> None:
    gate.waivers(waived)
    gate.trivy(SERVER, finding)

    result = gate.run(SERVER)

    assert result.returncode == 0, result.output
    expires = (TODAY + dt.timedelta(days=30)).isoformat()
    assert f"waived until {expires}: CVE-2026-6" in result.stdout
    assert "covers no finding" not in result.stdout


def test_a_waiver_that_expires_today_still_applies(gate: Gate) -> None:
    gate.waivers(waiver(expires=TODAY))
    gate.trivy(SERVER, trivy("CVE-2026-1"))

    assert gate.run(SERVER).returncode == 0


@pytest.mark.parametrize(
    "waived",
    [
        pytest.param(waiver(version="0.9"), id="another version"),
        pytest.param(waiver(images=["permitio/opal-client"]), id="another image"),
        pytest.param(waiver(package="other"), id="another package"),
        pytest.param(waiver("CVE-2026-99"), id="another id"),
    ],
)
def test_a_waiver_for_something_else_does_not_waive(gate: Gate, waived: str) -> None:
    gate.waivers(waived)
    gate.trivy(SERVER, trivy("CVE-2026-1"))

    result = gate.run(SERVER)

    assert result.returncode == 1
    assert "covers no finding" in result.stdout


def test_an_expired_waiver_no_longer_applies(gate: Gate) -> None:
    yesterday = TODAY - dt.timedelta(days=1)
    gate.waivers(waiver(expires=yesterday))
    gate.trivy(SERVER, trivy("CVE-2026-1"))

    result = gate.run(SERVER)

    assert result.returncode == 1
    assert "blocks: CVE-2026-1" in result.stdout
    assert f"the waiver of CVE-2026-1 in pkg expired on {yesterday}" in result.stdout


INVALID_WAIVER_FILES = [
    pytest.param(
        waiver(expires=TODAY + dt.timedelta(days=181)),
        "more than 180 days ahead",
        id="an expiry too far ahead",
    ),
    pytest.param(
        waiver().replace('reason = "accepted for the test"\n', ""),
        "missing keys ['reason']",
        id="no reason",
    ),
    pytest.param(waiver(owner="me"), "unknown keys ['owner']", id="an unknown key"),
    pytest.param(
        waiver().replace(f"expires = {(TODAY + dt.timedelta(days=30))}", 'expires = "soon"'),
        "expires must be a date",
        id="an expiry that is not a date",
    ),
    pytest.param(waiver(images=[]), "images must be a list", id="no images"),
    pytest.param("[[waiver]\n", "cannot be read", id="not TOML"),
    pytest.param("[other]\nkey = 1\n", "keys other than [[waiver]]", id="another table"),
]


@pytest.mark.parametrize(("text", "message"), INVALID_WAIVER_FILES)
def test_a_waiver_file_that_is_not_valid_stops_the_gate(
    gate: Gate, text: str, message: str
) -> None:
    gate.waivers(text)

    result = gate.run(SERVER)

    assert result.returncode == 2
    assert message in result.stdout
    assert commands(result.stdout)[0].startswith("::error title=Image gate::the gate did not run")
    assert gate.logged("docker") == []


def test_a_missing_waiver_file_stops_the_gate(gate: Gate, tmp_path: Path) -> None:
    result = gate.run("--waivers", str(tmp_path / "missing.toml"), SERVER)

    assert result.returncode == 2
    assert "cannot be read" in result.stdout


def test_lists_the_waivers_soonest_expiry_first_and_scans_nothing(gate: Gate) -> None:
    """The weekly security digest reads the waivers as the gate does."""
    expired = TODAY - dt.timedelta(days=3)
    sooner = TODAY + dt.timedelta(days=10)
    later = TODAY + dt.timedelta(days=90)
    gate.waivers(
        waiver("CVE-2026-1", expires=later)
        + waiver(
            "CVE-2026-2",
            package="lib",
            expires=expired,
            version="1.0",
            images=["permitio/opal-server"],
        )
        + waiver("CVE-2026-3", expires=sooner)
    )

    result = gate.run("--list-waivers")

    assert result.returncode == 0, result.output
    listed = [json.loads(line) for line in result.stdout.splitlines()]
    reason = "accepted for the test"
    assert listed == [
        {
            "id": "CVE-2026-2",
            "package": "lib",
            "version": "1.0",
            "images": ["permitio/opal-server"],
            "expires": expired.isoformat(),
            "reason": reason,
        },
        {
            "id": "CVE-2026-3",
            "package": "pkg",
            "version": None,
            "images": None,
            "expires": sooner.isoformat(),
            "reason": reason,
        },
        {
            "id": "CVE-2026-1",
            "package": "pkg",
            "version": None,
            "images": None,
            "expires": later.isoformat(),
            "reason": reason,
        },
    ]
    assert gate.logged("docker") == []
    assert gate.logged("fetch-tool") == []


def test_lists_nothing_for_a_file_without_waivers(gate: Gate) -> None:
    result = gate.run("--list-waivers")

    assert result.returncode == 0, result.output
    assert result.stdout == ""


def test_lists_the_waivers_of_the_file_named(gate: Gate, tmp_path: Path) -> None:
    other = tmp_path / "other.toml"
    other.write_text(waiver("CVE-2026-9"))

    result = gate.run("--waivers", str(other), "--list-waivers")

    assert result.returncode == 0, result.output
    assert [json.loads(line)["id"] for line in result.stdout.splitlines()] == ["CVE-2026-9"]


@pytest.mark.parametrize(("text", "message"), INVALID_WAIVER_FILES)
def test_does_not_list_a_waiver_file_the_gate_refuses(gate: Gate, text: str, message: str) -> None:
    gate.waivers(text)

    result = gate.run("--list-waivers")

    assert result.returncode == 2
    assert result.stdout == ""
    assert message in result.stderr


def test_does_not_list_a_missing_waiver_file(gate: Gate, tmp_path: Path) -> None:
    result = gate.run("--list-waivers", "--waivers", str(tmp_path / "missing.toml"))

    assert result.returncode == 2
    assert result.stdout == ""
    assert "cannot be read" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["--list-waivers", SERVER], id="an image after it"),
        pytest.param([SERVER, "--list-waivers"], id="an image before it"),
        pytest.param(["--list-waivers", "--summary", "x.md"], id="with --summary"),
    ],
)
def test_listing_the_waivers_takes_no_image(gate: Gate, args: list[str]) -> None:
    result = gate.run(*args)

    assert result.returncode == 2
    assert result.stdout == ""
    assert "unrecognized arguments" in result.stderr
    assert gate.logged("docker") == []
    assert gate.logged("fetch-tool") == []


def test_an_image_that_cannot_be_saved_did_not_run_and_the_others_still_scan(gate: Gate) -> None:
    gate.trivy(CLIENT, trivy("CVE-2026-1"))

    result = gate.run(SERVER, CLIENT, FAKE_DOCKER_MISSING=SERVER)

    assert result.returncode == 2
    verdict = commands(result.stdout)
    assert verdict[0].startswith(f"::error title=Image gate::{SERVER}: the gate did not run")
    assert "docker could not save" in verdict[0]
    assert verdict[1].startswith(f"::error title=Image gate::{CLIENT}: 1 fixable")
    assert verdict[-1] == "image-gate: DID NOT RUN"


@pytest.mark.parametrize(
    ("env", "message"),
    [
        pytest.param({"FAKE_TRIVY_FAILS": "1"}, "trivy.sh exited 2", id="trivy.sh fails"),
        pytest.param({"FAKE_GRYPE_FAILS": "1"}, "Grype exited 1", id="Grype fails"),
    ],
)
def test_a_scanner_that_fails_did_not_run(gate: Gate, env: dict[str, str], message: str) -> None:
    result = gate.run(SERVER, **env)

    assert result.returncode == 2
    assert message in commands(result.stdout)[0]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("not json", id="not JSON"),
        pytest.param('{"matches": {}}', id="matches not a list"),
        pytest.param('{"matches": [{"vulnerability": {}}]}', id="a match without fields"),
        pytest.param("{}", id="no matches"),
    ],
)
def test_grype_output_that_is_not_a_report_did_not_run(gate: Gate, raw: str) -> None:
    gate.grype(SERVER, raw=raw)

    result = gate.run(SERVER)

    assert result.returncode == 2
    assert "Grype's output is not a JSON report" in result.stdout


def test_trivy_findings_that_are_not_findings_did_not_run(gate: Gate) -> None:
    (gate.reports / "trivy-permitio_opal-server_test.jsonl").write_text('{"id": 1}\n')

    result = gate.run(SERVER)

    assert result.returncode == 2
    assert "trivy.sh wrote a line that is not a finding" in result.stdout


def test_trivy_that_cannot_be_installed_stops_the_gate(gate: Gate) -> None:
    result = gate.run(SERVER, FAKE_FETCH_FAILS="1")

    assert result.returncode == 2
    assert "installing Trivy with fetch-tool.sh failed" in result.stdout
    assert gate.logged("docker") == []


def test_wrong_arguments(gate: Gate) -> None:
    result = gate.run()

    assert result.returncode == 2
    assert commands(result.stdout) == [
        "::error title=Image gate::wrong arguments; the gate did not run"
    ]


def test_refuses_report_only_as_an_unknown_option(gate: Gate) -> None:
    """The gate has no option that scans an image without gating it."""
    result = gate.run("--report-only", CLIENT, SERVER)

    assert result.returncode == 2
    assert "unrecognized arguments: --report-only" in result.stderr
    assert commands(result.stdout) == [
        "::error title=Image gate::wrong arguments; the gate did not run"
    ]
    assert gate.logged("docker") == []


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="a passing gate"),
        pytest.param({"FAKE_TRIVY_FAILS": "1"}, id="a gate that did not run"),
    ],
)
def test_prints_scanner_output_with_workflow_commands_stopped(
    gate: Gate, env: dict[str, str]
) -> None:
    result = gate.run(SERVER, **env)

    lines = result.stdout.splitlines()
    token_match = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[0])
    assert token_match is not None
    token = token_match.group(1)
    resume = lines.index(f"::{token}::")
    assert any("trivy.sh output that must not" in line for line in lines[1:resume])
    assert result.stdout.count(token) == 2


def test_the_scanners_run_without_the_github_tokens(gate: Gate) -> None:
    result = gate.run(SERVER, GH_TOKEN="gh-token", GITHUB_TOKEN="github-token")

    assert result.returncode == 0, result.output
    logged = gate.logged("trivy") + gate.logged("grype-env")
    assert len(logged) == 2
    assert all("gh-token" not in line and "github-token" not in line for line in logged)


def test_appends_the_report_to_the_summary(gate: Gate, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    summary.write_text("earlier\n")
    gate.waivers(waiver("CVE-2026-7"))
    gate.trivy(SERVER, trivy("CVE-2026-1", package="a|b"), trivy("CVE-2026-7"))

    result = gate.run("--summary", str(summary), SERVER)

    assert result.returncode == 1
    text = summary.read_text()
    assert text.startswith("earlier\n## Image gate (Trivy and Grype)")
    assert f"### `{SERVER}`: **1 findings block it**" in text
    assert "| blocks | CVE-2026-1 | high | a\\|b | 1.0 | 2.0 | Trivy |" in text
    assert "| waived until " in text


@pytest.mark.parametrize(
    ("image", "repository"),
    [
        ("permitio/opal-server:test", "permitio/opal-server"),
        ("permitio/opal-server", "permitio/opal-server"),
        ("registry.example:5000/opal/server:1.0", "registry.example:5000/opal/server"),
        ("permitio/opal-server@sha256:" + "0" * 64, "permitio/opal-server"),
        ("permitio/opal-server:1.0@sha256:" + "0" * 64, "permitio/opal-server"),
        ("docker.io/permitio/opal-server:test", "permitio/opal-server"),
        ("index.docker.io/permitio/opal-server", "permitio/opal-server"),
        ("ghcr.io/permitio/opal-server:test", "ghcr.io/permitio/opal-server"),
    ],
)
def test_the_repository_of_an_image(image: str | None, repository: str) -> None:
    assert image_gate.repository_of(image) == repository


def test_the_waiver_file_of_the_repository_is_valid() -> None:
    waivers = image_gate.load_waivers(image_gate.WAIVERS, TODAY)

    assert all(waiver.reason.strip() for waiver in waivers)
    lines = image_gate.WAIVERS.read_text().splitlines()
    assert [line for line in lines if len(line) > 100] == []


def test_the_grype_pin_is_a_digest_pinned_release_dependabot_updates() -> None:
    """The Grype pin lives outside .github/, where Dependabot updates only Actions.

    One docker entry of Dependabot reads its directory.
    """
    dockerfile = image_gate.GRYPE_DOCKERFILE.read_text()
    dependabot = (image_gate.ROOT / ".github" / "dependabot.yml").read_text()
    updates = yaml.safe_load(dependabot)["updates"]

    assert GRYPE_PIN == "docker/grype/Dockerfile"
    assert re.search(
        r"^FROM anchore/grype:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$", dockerfile, re.MULTILINE
    )
    assert [
        update["package-ecosystem"]
        for update in updates
        if update.get("directory") == "/docker/grype"
    ] == ["docker"]


@pytest.mark.parametrize(
    "dockerfile",
    [
        pytest.param("FROM anchore/grype:v0.121.1\n", id="a tag without a digest"),
        pytest.param("# no FROM line\n", id="no FROM line"),
    ],
)
def test_a_grype_pin_without_a_digest_stops_the_gate(gate: Gate, dockerfile: str) -> None:
    gate.repo.write(GRYPE_PIN, dockerfile)

    result = gate.run(SERVER)

    assert result.returncode == 2
    assert "pins no anchore/grype image by digest" in result.stdout
    assert gate.logged("docker") == []


@pytest.mark.parametrize(
    "distro",
    [
        pytest.param({"name": "", "version": ""}, id="an empty distro"),
        pytest.param(None, id="no distro"),
    ],
)
def test_a_grype_scan_that_found_no_os_did_not_run(gate: Gate, distro: str | None) -> None:
    report = {"matches": []}
    if distro is not None:
        report["distro"] = distro
    gate.grype(SERVER, raw=json.dumps(report))

    result = gate.run(SERVER)

    assert result.returncode == 2
    assert "Grype found no OS in the image" in result.stdout


def test_an_image_named_twice_stops_the_gate(gate: Gate) -> None:
    gate.trivy(SERVER, trivy("CVE-2026-1"))

    result = gate.run(SERVER, CLIENT, SERVER)

    assert result.returncode == 2
    assert f"{SERVER} is named more than once" in result.stdout
    assert gate.logged("docker") == []


# The Cedar image's cedar-agent binary has no crate list inside it, so neither scanner sees its
# Rust crates; the gate scans the Cargo.lock it was built from.

HASHBROWN = trivy("CVE-2026-8", "high", "0.15.1", package="hashbrown", version="0.15.0")


def test_scans_cedar_agents_crates_once_for_the_cedar_images(gate: Gate) -> None:
    result = gate.run(CEDAR, CEDAR_ARM, SERVER, GH_TOKEN="gh-token", GITHUB_TOKEN="gh")

    assert result.returncode == 0, result.output
    assert commands(result.stdout) == ["image-gate: PASS"]
    (fetched,) = gate.logged("curl")
    assert fetched.endswith(f" {CEDAR_LOCK_URL} unset unset"), "fetched without a token"
    assert fetched.startswith("--disable "), "no curlrc changes the fetch"
    assert " --fail " in f" {fetched} "
    assert " --proto =https " in fetched
    (listed,) = gate.logged("git")
    assert listed == (
        "ls-remote -- https://github.com/permitio/cedar-agent refs/tags/9.9.9 "
        "refs/tags/9.9.9^{} unset unset"
    ), "the tag's commit, read without a token"
    scans = [line.split()[1] for line in gate.logged("trivy")]
    assert [target.split(":")[0] for target in scans] == [
        "cargo-lock",
        "archive",
        "archive",
        "archive",
    ]
    assert (gate.log / "scanned.lock").read_text().startswith("[[package]]\n")
    assert "image-gate: cedar-agent 9.9.9" in result.stdout


def test_a_fixable_high_finding_in_a_cedar_agent_crate_blocks_the_cedar_images(gate: Gate) -> None:
    gate.trivy(CEDAR_LOCK, HASHBROWN)

    result = gate.run(CEDAR, SERVER, CEDAR_ARM)

    assert result.returncode == 1, result.output
    blocks = (
        "image-gate:   blocks: CVE-2026-8 high hashbrown 0.15.0, fixed in 0.15.1 "
        "(Trivy on cedar-agent's Cargo.lock)"
    )
    assert result.stdout.count(blocks) == 2
    verdict = commands(result.stdout)
    assert verdict[0].startswith(f"::error title=Image gate::{CEDAR}: 1 fixable HIGH")
    assert verdict[1].startswith(f"::error title=Image gate::{CEDAR_ARM}: 1 fixable")
    assert verdict[2:] == ["image-gate: FAIL"]


@pytest.mark.parametrize(
    "image",
    [
        "docker.io/permitio/opal-client-cedar:test",
        "index.docker.io/permitio/opal-client-cedar:test",
        "ghcr.io/permitio/opal-client-cedar:test",
        "opal-client-cedar:dev",
    ],
)
def test_a_cedar_image_on_any_registry_is_gated_with_cedar_agents_crates(
    gate: Gate, image: str
) -> None:
    gate.trivy(CEDAR_LOCK, HASHBROWN)

    result = gate.run(image)

    assert result.returncode == 1, result.output
    assert len(gate.logged("curl")) == 1
    assert "(Trivy on cedar-agent's Cargo.lock)" in result.stdout


def test_a_waiver_for_the_cedar_image_covers_it_named_with_docker_hub(gate: Gate) -> None:
    gate.waivers(waiver("CVE-2026-8", package="hashbrown", images=["permitio/opal-client-cedar"]))
    gate.trivy(CEDAR_LOCK, HASHBROWN)

    result = gate.run("docker.io/permitio/opal-client-cedar:test")

    assert result.returncode == 0, result.output
    assert "waived until" in result.stdout


def test_a_waiver_for_the_cedar_image_waives_a_cedar_agent_crate(gate: Gate) -> None:
    gate.waivers(
        waiver(
            "CVE-2026-8",
            package="hashbrown",
            version="0.15.0",
            images=["permitio/opal-client-cedar"],
        )
    )
    gate.trivy(CEDAR_LOCK, HASHBROWN)

    result = gate.run(CEDAR, CEDAR_ARM)

    assert result.returncode == 0, result.output
    expires = (TODAY + dt.timedelta(days=30)).isoformat()
    waived = f"image-gate:   waived until {expires}: CVE-2026-8 high hashbrown"
    assert result.stdout.count(waived) == 2
    assert "covers no finding" not in result.stdout


def test_a_crate_waiver_says_its_image_was_not_scanned_when_no_cedar_image_is(gate: Gate) -> None:
    """tests.yml gates the client and the server only.

    A waiver of the Cedar image is not out of date there.
    """
    gate.waivers(
        waiver(
            "CVE-2026-8",
            package="hashbrown",
            images=["permitio/opal-client-cedar"],
        )
    )
    gate.trivy(CEDAR_LOCK, HASHBROWN)

    result = gate.run(SERVER, CLIENT)

    assert result.returncode == 0, result.output
    assert (
        "image-gate: the waiver of CVE-2026-8 in hashbrown covers no finding: none of "
        "its images was scanned"
    ) in result.stdout
    assert gate.logged("curl") == []


def test_a_cedar_agent_lock_that_cannot_be_fetched_did_not_run(gate: Gate) -> None:
    gate.trivy(SERVER, trivy("CVE-2026-1"))

    result = gate.run(CEDAR, CEDAR_ARM, SERVER, FAKE_CURL_FAILS="1")

    assert result.returncode == 2, result.output
    verdict = commands(result.stdout)
    for line, image in zip(verdict, (CEDAR, CEDAR_ARM), strict=False):
        assert line.startswith(f"::error title=Image gate::{image}: the gate did not run: ")
        assert "cedar-agent's crates were not scanned" in line
        assert CEDAR_LOCK_URL in line
        assert "returned error: 404" in line
    assert verdict[2].startswith(f"::error title=Image gate::{SERVER}: 1 fixable")
    assert verdict[-1] == "image-gate: DID NOT RUN"
    assert len(gate.logged("curl")) == 1


def test_a_cedar_agent_lock_that_trivy_cannot_scan_did_not_run(gate: Gate) -> None:
    result = gate.run(CEDAR, FAKE_TRIVY_LOCK_FAILS="1")

    assert result.returncode == 2, result.output
    (line, last) = commands(result.stdout)
    assert line.startswith(f"::error title=Image gate::{CEDAR}: the gate did not run: ")
    assert "cedar-agent's crates were not scanned: trivy.sh exited 2" in line
    assert last == "image-gate: DID NOT RUN"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(None, "cannot be read", id="missing"),
        pytest.param('tag = "9.9.9"\n', "missing keys ['commit']", id="no commit"),
        pytest.param(
            f'tag = "9.9.9"\ncommit = "{CEDAR_COMMIT[:12]}"\n',
            "commit must be the tag's full commit",
            id="a short commit",
        ),
        pytest.param(f'tag = ""\ncommit = "{CEDAR_COMMIT}"\n', "tag must be text", id="empty tag"),
        pytest.param(
            f'tag = "9.9.9"\ncommit = "{CEDAR_COMMIT}"\nurl = "x"\n',
            "unknown keys ['url']",
            id="an unknown key",
        ),
    ],
)
def test_a_cedar_agent_source_that_is_not_valid_did_not_run(
    gate: Gate, text: str, message: str
) -> None:
    source = gate.repo.root / CEDAR_SOURCE
    if text is None:
        source.unlink()
    else:
        source.write_text(text)

    result = gate.run(SERVER, CEDAR)

    assert result.returncode == 2, result.output
    verdict = commands(result.stdout)
    assert verdict[0].startswith(f"::error title=Image gate::{CEDAR}: the gate did not run: ")
    assert CEDAR_SOURCE in verdict[0]
    assert message in verdict[0]
    assert gate.logged("curl") == []
    assert verdict[1:] == ["image-gate: DID NOT RUN"]


RELEASE_COMMIT = "fedcba9876543210fedcba9876543210fedcba98"


def test_scans_the_cargo_lock_of_the_cedar_agent_source_named(gate: Gate, tmp_path: Path) -> None:
    """The weekly rebuild gates a release's images from the default branch's checkout.

    The lock must be the one of the release's cedar-agent.
    """
    release = tmp_path / "release" / CEDAR_SOURCE
    release.parent.mkdir(parents=True)
    release.write_text(f'tag = "8.8.8"\ncommit = "{RELEASE_COMMIT}"\n')

    result = gate.run("--cedar-source", str(release), CEDAR, SERVER, FAKE_TAG_COMMIT=RELEASE_COMMIT)

    assert result.returncode == 0, result.output
    (fetched,) = gate.logged("curl")
    assert f"/permitio/cedar-agent/{RELEASE_COMMIT}/Cargo.lock " in fetched
    assert "image-gate: cedar-agent 8.8.8's crates" in result.stdout


def test_a_cedar_agent_source_named_that_is_missing_did_not_run(gate: Gate, tmp_path: Path) -> None:
    missing = tmp_path / "release" / CEDAR_SOURCE

    result = gate.run("--cedar-source", str(missing), SERVER, CEDAR)

    assert result.returncode == 2, result.output
    verdict = commands(result.stdout)
    assert verdict[0].startswith(f"::error title=Image gate::{CEDAR}: the gate did not run: ")
    assert f"{missing} cannot be read" in verdict[0]
    assert gate.logged("curl") == []


TAG_OBJECT = "abcdef0123456789abcdef0123456789abcdef01"


def test_takes_the_commit_an_annotated_cedar_agent_tag_points_to(gate: Gate) -> None:
    result = gate.run(CEDAR, FAKE_TAG_COMMIT=TAG_OBJECT, FAKE_PEELED_COMMIT=CEDAR_COMMIT)

    assert result.returncode == 0, result.output
    (fetched,) = gate.logged("curl")
    assert CEDAR_LOCK_URL in fetched


@pytest.mark.parametrize(
    ("env", "message"),
    [
        pytest.param(
            {"FAKE_TAG_COMMIT": RELEASE_COMMIT},
            f"commit {CEDAR_COMMIT} is not the commit of cedar-agent's tag 9.9.9, {RELEASE_COMMIT}",
            id="another commit",
        ),
        pytest.param(
            {"FAKE_TAG_COMMIT": CEDAR_COMMIT, "FAKE_PEELED_COMMIT": RELEASE_COMMIT},
            f"commit {CEDAR_COMMIT} is not the commit of cedar-agent's tag 9.9.9, {RELEASE_COMMIT}",
            id="the object of an annotated tag",
        ),
        pytest.param({"FAKE_TAG_COMMIT": ""}, "cedar-agent has no tag 9.9.9", id="no such tag"),
        pytest.param(
            {"FAKE_GIT_FAILS": "1"},
            "git ls-remote https://github.com/permitio/cedar-agent failed: fatal: unable to access",
            id="git fails",
        ),
    ],
)
def test_a_cedar_agent_commit_that_is_not_its_tags_did_not_run(
    gate: Gate, env: dict[str, str], message: str
) -> None:
    gate.trivy(SERVER, trivy("CVE-2026-1"))

    result = gate.run(CEDAR, SERVER, **env)

    assert result.returncode == 2, result.output
    verdict = commands(result.stdout)
    assert verdict[0].startswith(
        f"::error title=Image gate::{CEDAR}: the gate did not run: "
        "cedar-agent's crates were not scanned: "
    )
    assert message in verdict[0]
    assert verdict[1].startswith(f"::error title=Image gate::{SERVER}: 1 fixable")
    assert gate.logged("curl") == []


def test_the_cedar_agent_source_names_the_tag_the_dockerfile_pins() -> None:
    """A move of the Dockerfile to another cedar-agent release changes what the gate scans.

    The gate must scan that release's Cargo.lock.
    """
    dockerfile = (image_gate.ROOT / "docker" / "Dockerfile").read_text()
    source_path = image_gate.ROOT / CEDAR_SOURCE
    assert source_path.is_file(), f"{CEDAR_SOURCE} is missing"
    source = tomllib.loads(source_path.read_text())
    (pinned,) = re.findall(
        r"^FROM permitio/cedar-agent:(\S+)@sha256:[0-9a-f]{64} ", dockerfile, re.MULTILINE
    )

    assert source["tag"] == pinned, (
        f"set tag and commit in {CEDAR_SOURCE} to {pinned}, the release docker/Dockerfile "
        "pins, and its commit, as the comment in that file says"
    )
    assert re.fullmatch(r"[0-9a-f]{40}", source["commit"])
