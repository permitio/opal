"""End-to-end tests for .github/scripts/security-scan.sh.

Each test runs the real scan script and scan-facts.sh in a throwaway git repository, and reads the
files and the outputs that the Slack messages of the job are made of. gitleaks and TruffleHog are
the real releases that .github/binaries.lock pins, fetched once per test session; a test can swap
TruffleHog for a fake one to reach a failure. The dependency scans are stubbed: vuln.sh prepares
two small trees, trivy.sh writes the findings the test gives it, and a fake uv resolves the PyPI
release and keeps the arguments it was given. A fake curl answers raw.githubusercontent.com, where
it keeps the URL and writes a Cargo.lock for cedar-agent, and Docker Hub's tag API, which has
every tag but those the test lists, or gives the status the test sets. A fake git answers git
ls-remote with the commit of cedar-agent's tag, and runs the real git for everything else.
"""

import json
import os
import re
import secrets
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCAN = ".github/scripts/security-scan.sh"
COPIED = (
    SCAN,
    ".github/scripts/scan-facts.sh",
    ".github/binaries.lock",
    ".gitleaks.toml",
)
REPO_ROOT = Path(__file__).resolve().parents[3]
CEDAR_SOURCE = "docker/cedar-agent/source.toml"
CEDAR_COMMIT = "0123456789abcdef0123456789abcdef01234567"
CEDAR_LOCK_URL = f"https://raw.githubusercontent.com/permitio/cedar-agent/{CEDAR_COMMIT}/Cargo.lock"

FETCH_TOOL = """\
set -euo pipefail
root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
mkdir -p "$root/bin"
if [[ $1 == trufflehog && -n ${FAKE_TRUFFLEHOG:-} ]]; then
  cp "$FAKE_TRUFFLEHOG" "$root/bin/$1"
else
  cp "$TOOL_CACHE/$1" "$root/bin/$1"
fi
chmod +x "$root/bin/$1"
echo "$root/bin/$1"
"""

VULN = """\
set -euo pipefail
[[ $1 == --prepare ]] || exit 2
mkdir -p "$2/floor" "$2/ceiling"
echo "anyio==4.4.0" >"$2/floor/requirements.txt"
echo "anyio==4.14.2" >"$2/ceiling/requirements.txt"
"""

# An image's key is its source's, with -prerelease for a tag other than latest and -arm64 for the
# arm64 platform, such as image-opal-server-prerelease-arm64.
TRIVY = """\
set -euo pipefail
printf '%s\\n' "$2" >>"$STUB_FINDINGS/trivy-targets"
case $2 in
image*:permitio/opal-*)
  ref=${2#*:}
  repository=${ref%%:*}
  key=image-${repository#permitio/}
  [[ ${ref##*:} == latest ]] || key+=-prerelease
  [[ $2 != image-arm64:* ]] || key+=-arm64
  ;;
*/floor/requirements.txt) key=floor ;;
*/ceiling/requirements.txt) key=ceiling ;;
cargo-lock:*)
  key=cedar-agent-crates
  cp -- "${2#cargo-lock:}" "$STUB_FINDINGS/scanned.lock"
  ;;
*) key=pypi-latest ;;
esac
if [[ -f $STUB_FINDINGS/$key.fail ]]; then
  echo "trivy: $(cat "$STUB_FINDINGS/$key.fail")"
  echo "trivy: DID NOT RUN"
  exit 2
fi
if [[ -f $STUB_FINDINGS/$key.jsonl ]]; then
  cp "$STUB_FINDINGS/$key.jsonl" "$3"
else
  : >"$3"
fi
echo "trivy: PASS"
"""

UV = """\
set -euo pipefail
printf '%s\\n' "$*" >>"$UV_ARGS"
while [[ $# -gt 0 ]]; do
  if [[ $1 == -o ]]; then
    printf 'opal-client==0.9.9\\nopal-server==0.9.9\\n' >"$2"
  fi
  shift
done
"""

CURL = """\
set -euo pipefail
if [[ " $* " == *" https://hub.docker.com/"* ]]; then
  url=${*: -1}
  printf '%s %s\\n' "$*" "${GH_TOKEN-unset}" >>"$STUB_FINDINGS/hub-calls"
  status=200
  if [[ -f $STUB_FINDINGS/hub-status ]]; then
    status=$(cat -- "$STUB_FINDINGS/hub-status")
  elif grep -sqxF -- "$url" "$STUB_FINDINGS/hub-missing"; then
    status=404
  fi
  printf '%s' "$status"
  exit 0
fi
if [[ " $* " == *" https://raw.githubusercontent.com/"* ]]; then
  printf '%s %s\\n' "$*" "${GH_TOKEN-unset}" >>"$STUB_FINDINGS/curl-fetches"
  if [[ -f $STUB_FINDINGS/cedar-agent-lock.fail ]]; then
    echo "curl: (22) The requested URL returned error: 404" >&2
    exit 22
  fi
  while [[ $# -gt 0 ]]; do
    [[ $1 != --output ]] || printf '[[package]]\\nname = "hashbrown"\\n' >"$2"
    shift
  done
  exit 0
fi
"""

# gh api: the releases come from releases.json through the --jq filter, as gh applies it, unless
# releases.fail exists; the latest release is the first that is neither a draft nor a pre-release,
# and without one GitHub answers 404. The Dependabot alerts are an empty list. Each call is kept
# with its token.
GH = """\
set -euo pipefail
printf '%s %s\\n' "$*" "${GH_TOKEN-unset}" >>"$STUB_FINDINGS/gh-calls"
filter=. previous='' releases=false latest=false
for argument in "$@"; do
  [[ $previous != --jq ]] || filter=$argument
  [[ $argument != repos/*/releases\\?* ]] || releases=true
  [[ $argument != repos/*/releases/latest ]] || latest=true
  previous=$argument
done
if [[ $releases == false && $latest == false ]]; then
  echo '[]'
elif [[ -f $STUB_FINDINGS/releases.fail ]]; then
  echo "gh: HTTP 502" >&2
  exit 1
elif [[ $latest == true ]]; then
  if ! jq -e '[.[] | select((.draft or .prerelease) | not)][0] // empty' \\
    "$STUB_FINDINGS/releases.json" >"$STUB_FINDINGS/latest.json"; then
    echo "gh: Not Found (HTTP 404)" >&2
    exit 1
  fi
  jq -r "$filter" "$STUB_FINDINGS/latest.json"
else
  jq -r "$filter" "$STUB_FINDINGS/releases.json"
fi
"""

# git ls-remote of cedar-agent: the tag's line names the commit in cedar-agent-tag (by default
# the test source's; none when empty), and the peeled line of an annotated tag the commit in
# cedar-agent-peeled, when that file exists. gitleaks runs git ls-remote too, on the mirror.
GIT = f"""\
set -euo pipefail
if [[ $1 != ls-remote || " $* " != *" https://github.com/permitio/cedar-agent "* ]]; then
  exec {shutil.which("git")} "$@"
fi
printf '%s %s\\n' "$*" "${{GH_TOKEN-unset}}" >>"$STUB_FINDINGS/git-ls-remote"
if [[ -f $STUB_FINDINGS/cedar-agent-tag.fail ]]; then
  echo "fatal: unable to access 'https://github.com/permitio/cedar-agent/'" >&2
  exit 128
fi
tag_ref=${{*: -2:1}}
commit={CEDAR_COMMIT}
[[ ! -f $STUB_FINDINGS/cedar-agent-tag ]] || commit=$(cat -- "$STUB_FINDINGS/cedar-agent-tag")
[[ -z $commit ]] || printf '%s\\t%s\\n' "$commit" "$tag_ref"
if [[ -f $STUB_FINDINGS/cedar-agent-peeled ]]; then
  printf '%s\\t%s^{{}}\\n' "$(cat -- "$STUB_FINDINGS/cedar-agent-peeled")" "$tag_ref"
fi
"""

CEDAR_SOURCE_TOML = f"""\
# The cedar-agent release of the test.
tag = "9.9.9"
commit = "{CEDAR_COMMIT}"
"""


def lock_version(name: str) -> str:
    """The version .github/binaries.lock pins for a tool."""
    text = (REPO_ROOT / ".github/binaries.lock").read_text()
    section = text.split(f"[{name}]", 1)[1]
    match = re.search(r"^version\s*=\s*(\S+)", section, re.MULTILINE)
    assert match is not None
    return str(match.group(1))


@pytest.fixture(scope="session")
def tool_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Gitleaks and TruffleHog as the real fetch-tool.sh installs them, once per session."""
    base = tmp_path_factory.mktemp("tools")
    (base / ".github/scripts").mkdir(parents=True)
    for relative in (".github/scripts/fetch-tool.sh", ".github/binaries.lock"):
        shutil.copy(REPO_ROOT / relative, base / relative)
    for tool in ("gitleaks", "trufflehog"):
        subprocess.run(  # fetch-tool.sh of this checkout, with a fixed argv
            [str(base / ".github/scripts/fetch-tool.sh"), tool],
            check=True,
            capture_output=True,
            timeout=300,
        )
    return base / "bin"


def git(root: Path, *args: str) -> str:
    """Run git in the throwaway repository without the user's or the system's configuration."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    completed = subprocess.run(  # git from PATH, with a fixed argv
        [  # noqa: S607  # git from PATH, with a fixed argv
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return completed.stdout.strip()


class Scan:
    """A throwaway repository set up to run the scan, and what the test gives its stubs."""

    def __init__(self, repo: ThrowawayRepo, tool_cache: Path) -> None:
        self.repo = repo
        self.tool_cache = tool_cache
        self.findings = repo.tmp / "stub-findings"
        self.findings.mkdir()
        self.results = repo.tmp / "results"
        self.github_output = repo.tmp / "github-output"
        self.uv_args = repo.tmp / "uv-args"
        repo.copy(*COPIED)
        repo.write(
            ".github/scripts/fetch-tool.sh", "#!/usr/bin/env bash\n" + FETCH_TOOL, executable=True
        )
        repo.write(".github/scripts/vuln.sh", "#!/usr/bin/env bash\n" + VULN, executable=True)
        repo.write(".github/scripts/trivy.sh", "#!/usr/bin/env bash\n" + TRIVY, executable=True)
        repo.write(CEDAR_SOURCE, CEDAR_SOURCE_TOML)
        repo.write(".gitignore", "/bin/\n")
        repo.write("README.md", "a throwaway repository\n")
        repo.stub("curl", CURL)
        repo.stub("gh", GH)
        repo.stub("git", GIT)
        git(repo.root, "init", "--quiet")
        git(repo.root, "add", "-A")
        git(repo.root, "commit", "--quiet", "-m", "initial")
        repo.write("bin/uv", "#!/usr/bin/env bash\n" + UV, executable=True)

    def give(self, source: str, findings: list[dict[str, Any]]) -> None:
        """Make trivy.sh report these findings for a source."""
        text = "".join(json.dumps(f) + "\n" for f in findings)
        (self.findings / f"{source}.jsonl").write_text(text)

    def fail(self, source: str, reason: str) -> None:
        """Make trivy.sh fail for a source with this reason."""
        (self.findings / f"{source}.fail").write_text(reason)

    def fake_trufflehog(self, body: str) -> Path:
        """A fake TruffleHog that reports the pinned version and then runs the body."""
        path = self.repo.tmp / "fake-trufflehog"
        version = lock_version("trufflehog")
        path.write_text(
            "#!/usr/bin/env bash\n"
            f'if [[ $1 == --version ]]; then echo "trufflehog {version}"; exit 0; fi\n' + body
        )
        path.chmod(0o755)
        return path

    def run(
        self,
        trufflehog: str = "run",
        fake_trufflehog: Path | None = None,
        **changes: str | None,
    ) -> ScriptRun:
        env: dict[str, str | None] = {
            "GITHUB_REPOSITORY": "permitio/opal",
            "GITHUB_OUTPUT": str(self.github_output),
            "RESULTS_DIR": str(self.results),
            "TOOL_CACHE": str(self.tool_cache),
            "STUB_FINDINGS": str(self.findings),
            "UV_ARGS": str(self.uv_args),
        }
        if fake_trufflehog is not None:
            env["FAKE_TRUFFLEHOG"] = str(fake_trufflehog)
        env.update(changes)
        return self.repo.run(
            SCAN,
            "--trufflehog",
            trufflehog,
            env={name: value for name, value in env.items() if value is not None},
        )

    def releases(self, *releases: tuple[str, bool]) -> None:
        """The repository's releases, newest first, as (tag, whether it is a pre-release).

        Each GA release's tag is made on HEAD, as a clone with the release tags has it.
        """
        listed = [{"tag_name": tag, "prerelease": pre, "draft": False} for tag, pre in releases]
        (self.findings / "releases.json").write_text(json.dumps(listed))
        for tag, pre in releases:
            if not pre:
                git(self.repo.root, "tag", tag)

    def scanned(self) -> list[str]:
        """The targets trivy.sh scanned, in order."""
        path = self.findings / "trivy-targets"
        return path.read_text().splitlines() if path.exists() else []

    def gh_calls(self) -> list[str]:
        """The command lines gh ran with, each followed by its token."""
        path = self.findings / "gh-calls"
        return path.read_text().splitlines() if path.exists() else []

    def fetched(self) -> list[str]:
        """The command lines curl fetched from raw.githubusercontent.com with."""
        path = self.findings / "curl-fetches"
        return path.read_text().splitlines() if path.exists() else []

    def listed(self) -> list[str]:
        """The command lines git ls-remote ran with."""
        path = self.findings / "git-ls-remote"
        return path.read_text().splitlines() if path.exists() else []

    def report(self, source: str) -> dict[str, Any]:
        """What the Slack message reads of a source that scans packages, or of the alerts."""
        report: dict[str, Any] = json.loads((self.results / f"{source}.json").read_text())
        return report

    def places(self, name: str) -> list[str]:
        """The lines of verified.txt or new.txt, which only a Slack message shows."""
        return (self.results / name).read_text().splitlines()

    @property
    def outputs(self) -> dict[str, str]:
        """The step's outputs."""
        lines = self.github_output.read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)


@pytest.fixture
def scan(throwaway_repo: ThrowawayRepo, tool_cache: Path) -> Scan:
    return Scan(throwaway_repo, tool_cache)


def pyjwt(severity: str = "critical") -> dict[str, object]:
    return {
        "id": "CVE-2026-1",
        "package": "pyjwt",
        "version": "2.13.0",
        "fix": "2.14.0",
        "severity": severity,
        "title": "PyJWT accepts a forged token",
        "score": 9.1,
        "aliases": [],
        "url": "https://avd.aquasec.com/nvd/cve-2026-1",
    }


IMAGES = [
    "image-opal-server",
    "image-opal-client",
    "image-opal-client-standalone",
    "image-opal-client-cedar",
]
PACKAGES = ["cedar-agent-crates", "pypi-latest", "floor", "ceiling"]


def test_a_full_scan_runs_trufflehog_on_the_bare_mirror(scan: Scan) -> None:
    scan.give("image-opal-server", [pyjwt()])
    scan.give("image-opal-client", [pyjwt()])
    result = scan.run()
    assert result.returncode == 0, result.output
    assert scan.outputs == {
        "alerts-skipped": "no Dependabot alerts token: DEPENDABOT_ALERTS_TOKEN is not set",
        "history-total": "0",
        "history-new": "0",
        "history-note": "GITLEAKS_HISTORY_ACCEPT_SHA256 is not set, so every finding is new.",
        "verified": "0",
        "code": "0",
    }
    assert scan.places("verified.txt") == []
    assert scan.places("new.txt") == []
    assert scan.report("image-opal-server") == {
        "scanned": "permitio/opal-server:latest for linux/amd64 and linux/arm64",
        "incomplete": [],
        "findings": [
            {
                "severity": "CRITICAL",
                "score": 9.1,
                "ids": ["CVE-2026-1"],
                "url": "https://avd.aquasec.com/nvd/cve-2026-1",
                "title": "PyJWT accepts a forged token",
                "package": "pyjwt",
                "installed": ["2.13.0"],
                "fix": "2.14.0",
                "where": [],
            }
        ],
    }
    for source in [*IMAGES, *PACKAGES]:
        assert scan.report(source)["incomplete"] == [], source
    for source in [*IMAGES[2:], *PACKAGES]:
        assert scan.report(source)["findings"] == [], source
    assert scan.report("floor")["scanned"] == "1 pinned packages"
    assert scan.report("pypi-latest")["scanned"] == "opal-client==0.9.9 opal-server==0.9.9"
    lines = result.stdout.splitlines()
    assert lines[-2] == (
        "security-scan: every source completed or was skipped, and no secret was verified"
    )


def test_without_trufflehog_the_outputs_say_that_it_did_not_run(scan: Scan) -> None:
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert scan.outputs["verified-skipped"] == "security-scan.sh ran with --trufflehog skip"
    assert "verified" not in scan.outputs
    assert scan.outputs["code"] == "0"


def test_a_local_run_keeps_its_results_and_outputs_in_the_work_directory(scan: Scan) -> None:
    result = scan.run(trufflehog="skip", RESULTS_DIR=None, GITHUB_OUTPUT=None)
    assert result.returncode == 0, result.output
    found = re.search(r"^security-scan: the results are in (.+)$", result.stdout, re.MULTILINE)
    assert found is not None, result.output
    results = Path(found.group(1))
    assert results.parent.parent == scan.repo.tmp
    assert (results / "floor.json").exists()
    assert "code=0" in (results / "outputs").read_text().splitlines()


def test_a_results_directory_that_exists_does_not_run(scan: Scan) -> None:
    """The results of an earlier run would otherwise read as this run's."""
    scan.results.mkdir()
    result = scan.run()
    assert result.returncode == 2
    assert f"creating the results directory {scan.results} failed" in result.stdout
    assert not scan.github_output.exists()


def test_facts_that_cannot_be_written_fail_the_step_without_an_output_code(scan: Scan) -> None:
    result = scan.run(trufflehog="skip", GITHUB_OUTPUT=str(scan.repo.tmp / "missing" / "output"))
    assert result.returncode == 2
    assert "security-scan: DID NOT RUN" in result.stdout


def test_pypi_resolves_the_releases_for_the_python_the_packages_require(
    scan: Scan,
) -> None:
    """As an application, uv resolves the packages' Python, skipping newer releases.

    On an older Python, uv passes over a release that requires a newer one, and resolves the
    release before it.
    """
    result = scan.run(trufflehog="skip")
    assert scan.uv_args.exists(), result.output
    (args,) = scan.uv_args.read_text().splitlines()
    assert " --python-version 3.14 " in f" {args} "


def test_a_source_that_did_not_complete_gives_the_code_2_and_its_reason(
    scan: Scan,
) -> None:
    """The script itself ends with 0, so the job posts the result before it fails."""
    scan.fail("image-opal-server", "Trivy listed no package in permitio/opal-server:latest")
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    assert scan.report("image-opal-server")["incomplete"] == [
        "Trivy listed no package in permitio/opal-server:latest"
    ]
    assert scan.report("image-opal-client")["incomplete"] == []
    assert "security-scan: DID NOT COMPLETE: image-opal-server" in result.stdout.splitlines()


def test_a_shallow_clone_makes_both_history_scans_incomplete(scan: Scan) -> None:
    head = git(scan.repo.root, "rev-parse", "HEAD")
    (scan.repo.root / ".git/shallow").write_text(head + "\n")
    result = scan.run()
    assert result.returncode == 0, result.output
    reason = "the repository is a shallow clone, which lacks part of the history"
    assert scan.outputs["history-why"].startswith(reason)
    assert scan.outputs["verified-why"].startswith(reason)
    assert "history-total" not in scan.outputs
    assert "verified" not in scan.outputs
    assert scan.outputs["code"] == "2"


def test_a_trufflehog_error_is_shown_without_what_could_be_a_secret(scan: Scan) -> None:
    # Made at run time, so this file holds no token that a secret scan would flag.
    token = "ghp_" + secrets.token_hex(18)
    fake = scan.fake_trufflehog(
        'error="failed to scan Git: stat ${2#file://}/.git: no such file or directory, '
        f'token {token} from https://user:hunter2@example.com/repo.git"\n'
        'printf \'{"level":"error","msg":"error running scan","error":"%s"}\\n\' "$error" >&2\n'
        "exit 1\n"
    )
    result = scan.run(fake_trufflehog=fake)
    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    expected = (
        "trufflehog exited 1: failed to scan Git: stat <work>/mirror.git/.git: no such file or "
        "directory, token <redacted> from <url>"
    )
    assert expected in result.stdout
    assert scan.outputs["verified-why"] == expected
    for text in (result.output, scan.github_output.read_text()):
        assert token not in text
        assert "hunter2" not in text


def test_a_verified_secret_gives_the_code_1_and_its_place_stays_out_of_the_log(
    scan: Scan,
) -> None:
    secret = {
        "Verified": True,
        "DetectorName": "AWS",
        "Redacted": "AKIAEXAMPLEREDACTED",
        "Raw": "the-raw-secret-value",
        "SourceMetadata": {
            "Data": {"Git": {"file": "creds.py", "line": 3, "commit": "abc123def4567890"}}
        },
    }
    finished = {
        "level": "info",
        "msg": "finished scanning",
        "chunks": 5,
        "verified_secrets": 1,
    }
    fake = scan.fake_trufflehog(f"echo '{json.dumps(secret)}'\necho '{json.dumps(finished)}' >&2\n")
    result = scan.run(fake_trufflehog=fake)
    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "1"
    assert scan.outputs["verified"] == "1"
    assert scan.places("verified.txt") == [
        "AWS (AKIAEXAMPLEREDACTED): creds.py:3, commit abc123def456"
    ]
    assert "security-scan: TruffleHog verified a secret" in result.stdout.splitlines()
    for text in (result.output, scan.github_output.read_text()):
        assert "creds.py" not in text
        assert "AKIAEXAMPLEREDACTED" not in text
        assert "the-raw-secret-value" not in text
    for path in scan.results.iterdir():
        assert "the-raw-secret-value" not in path.read_text(), path


def test_a_new_finding_of_the_history_is_counted_and_its_place_stays_out_of_the_log(
    scan: Scan,
) -> None:
    # Made at run time, so this file holds no token that a secret scan would flag.
    token = "ghp_" + secrets.token_hex(18)
    scan.repo.write("settings.py", f'TOKEN = "{token}"\n')
    git(scan.repo.root, "add", "settings.py")
    git(scan.repo.root, "commit", "--quiet", "-m", "add the settings")
    commit = git(scan.repo.root, "rev-parse", "HEAD")
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert scan.outputs["history-total"] == "1"
    assert scan.outputs["history-new"] == "1"
    assert scan.outputs["code"] == "0"
    (place,) = scan.places("new.txt")
    assert place.endswith(f": settings.py:1, commit {commit[:12]}")
    for text in (result.output, scan.github_output.read_text()):
        assert "settings.py" not in text
        assert token not in text


HASHBROWN = {
    "id": "CVE-2026-8",
    "package": "hashbrown",
    "version": "0.15.0",
    "fix": "0.15.1",
    "severity": "high",
    "title": "an advisory of a crate",
    "score": None,
    "aliases": [],
    "url": "https://avd.aquasec.com/nvd/cve-2026-8",
}


def test_scans_the_cargo_lock_of_the_cedar_agent_release_the_cedar_image_ships(
    scan: Scan,
) -> None:
    scan.give("cedar-agent-crates", [HASHBROWN])
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    (fetched,) = scan.fetched()
    assert fetched.endswith(f" {CEDAR_LOCK_URL} unset"), "fetched without a token"
    assert fetched.startswith("--disable "), "no curlrc changes the fetch"
    assert " --fail " in f" {fetched} "
    assert " --proto =https " in fetched
    assert scan.listed() == [
        (
            "ls-remote -- https://github.com/permitio/cedar-agent refs/tags/9.9.9 "
            "refs/tags/9.9.9^{} unset"
        )
    ], "the tag's commit, read without a token"
    assert (scan.findings / "scanned.lock").read_text().startswith("[[package]]\n")
    report = scan.report("cedar-agent-crates")
    assert report["scanned"] == "cedar-agent 9.9.9 crates"
    (finding,) = report["findings"]
    assert (finding["package"], finding["installed"]) == ("hashbrown", ["0.15.0"])
    assert (finding["severity"], finding["score"]) == ("HIGH", None)


def test_a_cedar_agent_lock_that_cannot_be_fetched_fails_the_scan(scan: Scan) -> None:
    scan.fail("cedar-agent-lock", "")
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    report = scan.report("cedar-agent-crates")
    assert report["scanned"] == "cedar-agent 9.9.9 crates"
    assert report["incomplete"] == [f"fetching {CEDAR_LOCK_URL} failed"]
    assert "returned error: 404" in result.stdout


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(None, "cannot be read", id="missing"),
        pytest.param('tag = "9.9.9"\n', "names no commit", id="no commit"),
        pytest.param(f'commit = "{CEDAR_COMMIT}"\n', "names no tag", id="no tag"),
        pytest.param(
            f'tag = "9.9.9"\ncommit = "{CEDAR_COMMIT[:12]}"\n',
            "names no commit",
            id="a short commit",
        ),
    ],
)
def test_a_cedar_agent_source_that_is_not_valid_fails_the_scan(
    scan: Scan, text: str | None, message: str
) -> None:
    if text is None:
        (scan.repo.root / CEDAR_SOURCE).unlink()
    else:
        scan.repo.write(CEDAR_SOURCE, text)
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    (reason,) = scan.report("cedar-agent-crates")["incomplete"]
    assert f"{CEDAR_SOURCE} {message}" in reason
    assert scan.fetched() == []


OTHER_COMMIT = "fedcba9876543210fedcba9876543210fedcba98"


def test_takes_the_commit_an_annotated_cedar_agent_tag_points_to(scan: Scan) -> None:
    (scan.findings / "cedar-agent-tag").write_text(OTHER_COMMIT)
    (scan.findings / "cedar-agent-peeled").write_text(CEDAR_COMMIT)
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    (fetched,) = scan.fetched()
    assert CEDAR_LOCK_URL in fetched


@pytest.mark.parametrize(
    ("files", "message"),
    [
        pytest.param(
            {"cedar-agent-tag": OTHER_COMMIT},
            f"names commit {CEDAR_COMMIT}, but cedar-agent's tag 9.9.9 is {OTHER_COMMIT}",
            id="another commit",
        ),
        pytest.param(
            {"cedar-agent-tag": CEDAR_COMMIT, "cedar-agent-peeled": OTHER_COMMIT},
            f"names commit {CEDAR_COMMIT}, but cedar-agent's tag 9.9.9 is {OTHER_COMMIT}",
            id="the object of an annotated tag",
        ),
        pytest.param({"cedar-agent-tag": ""}, "cedar-agent has no tag 9.9.9", id="no such tag"),
        pytest.param(
            {"cedar-agent-tag.fail": ""},
            "git ls-remote could not read cedar-agent's tag 9.9.9",
            id="git fails",
        ),
    ],
)
def test_a_cedar_agent_commit_that_is_not_its_tags_fails_the_scan(
    scan: Scan, files: dict[str, str], message: str
) -> None:
    for name, text in files.items():
        (scan.findings / name).write_text(text)
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    (reason,) = scan.report("cedar-agent-crates")["incomplete"]
    assert message in reason
    assert scan.fetched() == []


def test_reads_the_cedar_agent_source_of_the_repository(scan: Scan) -> None:
    """The scan reads the Cedar agent source of the repository, as image_gate.py does.

    The scan reads the file with awk; this checks that it reads the file in the repository.
    """
    scan.repo.copy(CEDAR_SOURCE)
    real = (REPO_ROOT / CEDAR_SOURCE).read_text()
    tag = re.search(r'^tag = "([^"]+)"$', real, re.MULTILINE)
    commit = re.search(r'^commit = "([0-9a-f]{40})"$', real, re.MULTILINE)
    assert tag is not None
    assert commit is not None
    (scan.findings / "cedar-agent-tag").write_text(commit.group(1))
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    (fetched,) = scan.fetched()
    assert f"/permitio/cedar-agent/{commit.group(1)}/Cargo.lock " in fetched
    report = scan.report("cedar-agent-crates")
    assert report["scanned"] == f"cedar-agent {tag.group(1)} crates"
    assert report["incomplete"] == []


def test_scans_the_cargo_lock_of_the_cedar_image_that_latest_names(scan: Scan) -> None:
    """The tag latest names the latest GA release's images: the lock is the one its source names.

    The checkout may already name a newer cedar-agent, which no GA image ships yet.
    """
    scan.repo.write(CEDAR_SOURCE, f'tag = "8.8.8"\ncommit = "{OTHER_COMMIT}"\n')
    git(scan.repo.root, "commit", "--quiet", "-am", "the release's cedar-agent")
    scan.releases(("0.10.1-rc.1", True), ("0.10.0", False))
    scan.repo.write(CEDAR_SOURCE, CEDAR_SOURCE_TOML)
    git(scan.repo.root, "commit", "--quiet", "-am", "a newer cedar-agent")
    (scan.findings / "cedar-agent-tag").write_text(OTHER_COMMIT)
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    report = scan.report("cedar-agent-crates")
    assert report["scanned"] == "cedar-agent 8.8.8 crates"
    assert report["incomplete"] == []
    assert scan.listed() == [
        (
            "ls-remote -- https://github.com/permitio/cedar-agent refs/tags/8.8.8 "
            "refs/tags/8.8.8^{} unset"
        )
    ]
    (fetched,) = scan.fetched()
    assert f"/permitio/cedar-agent/{OTHER_COMMIT}/Cargo.lock " in fetched
    latest = [call for call in scan.gh_calls() if "/releases/latest" in call]
    assert latest == ["api repos/permitio/opal/releases/latest --jq .tag_name a-token"]


UNREAD_LATEST = (
    "gh api could not read the latest release of permitio/opal, so the cedar-agent lock of its"
    " Cedar image is not known"
)


def no_tag_in_the_clone(scan: Scan) -> None:
    scan.releases(("0.10.0", False))
    git(scan.repo.root, "tag", "--delete", "0.10.0")


@pytest.mark.parametrize(
    ("arrange", "message"),
    [
        pytest.param(
            lambda scan: (scan.findings / "releases.fail").write_text(""),
            UNREAD_LATEST,
            id="the releases cannot be read",
        ),
        pytest.param(
            lambda scan: scan.releases(("0.10.1-rc.1", True)), UNREAD_LATEST, id="no GA release"
        ),
        pytest.param(
            no_tag_in_the_clone,
            "this clone has no docker/cedar-agent/source.toml at 0.10.0; fetch the release tags",
            id="the clone lacks the tag",
        ),
        pytest.param(
            lambda scan: scan.releases(("v0.10.0", False)),
            'the latest release\'s tag "v0.10.0" is not a release tag, so the cedar-agent lock of'
            " its Cedar image is not known",
            id="not a release tag",
        ),
    ],
)
def test_a_cedar_image_whose_lock_is_not_known_leaves_the_crates_incomplete(
    scan: Scan, arrange: Callable[[Scan], object], message: str
) -> None:
    """No other lock stands in for it: this checkout's may not be the one latest ships."""
    arrange(scan)
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    assert scan.report("cedar-agent-crates")["incomplete"] == [message]
    assert scan.listed() == []
    assert scan.fetched() == []


def test_everything_is_printed_with_workflow_commands_stopped(scan: Scan) -> None:
    scan.fail("floor", "::error::a workflow command of a scanner")
    result = scan.run(trufflehog="skip")

    lines = result.stdout.splitlines()
    start = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[0])
    assert start is not None, result.output
    assert lines[-1] == f"::{start.group(1)}::"
    assert result.stdout.count(start.group(1)) == 2


def test_a_platform_that_did_not_scan_keeps_the_findings_of_the_other(scan: Scan) -> None:
    """The image is incomplete, and the platform that scanned still reports what it found."""
    scan.give("image-opal-server", [pyjwt()])
    scan.fail("image-opal-server-arm64", "Trivy listed no package in permitio/opal-server:latest")
    result = scan.run(trufflehog="skip")

    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    report = scan.report("image-opal-server")
    assert [finding["ids"] for finding in report["findings"]] == [["CVE-2026-1"]]
    assert report["incomplete"] == ["Trivy listed no package in permitio/opal-server:latest"]


def image_targets(repository: str, tag: str) -> list[str]:
    return [f"image:{repository}:{tag}", f"image-arm64:{repository}:{tag}"]


def repository_of(source: str) -> str:
    return source.replace("image-", "permitio/", 1)


def hub_url(repository: str, tag: str) -> str:
    """Docker Hub's API for a tag of a repository, such as permitio/opal-server."""
    namespace, name = repository.split("/")
    return f"https://hub.docker.com/v2/namespaces/{namespace}/repositories/{name}/tags/{tag}"


def test_the_images_of_a_newer_pre_release_are_scanned_with_latest(scan: Scan) -> None:
    """Its images are what someone who tries the pre-release runs; latest does not name them."""
    scan.releases(("0.10.1-rc.1", True), ("0.10.0", False))
    scan.give("image-opal-server-prerelease-arm64", [pyjwt()])
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    report = scan.report("image-opal-server")
    assert report["scanned"] == (
        "permitio/opal-server:latest and permitio/opal-server:0.10.1-rc.1"
        " for linux/amd64 and linux/arm64"
    )
    assert [finding["ids"] for finding in report["findings"]] == [["CVE-2026-1"]]
    for source in IMAGES:
        repository = repository_of(source)
        assert scan.report(source)["incomplete"] == [], source
        for tag in ("latest", "0.10.1-rc.1"):
            for target in image_targets(repository, tag):
                assert target in scan.scanned(), target
    releases = [call for call in scan.gh_calls() if "/releases?" in call]
    assert len(releases) == 1
    assert releases[0].startswith("api repos/permitio/opal/releases?")
    assert releases[0].endswith(" a-token")
    hub_calls = (scan.findings / "hub-calls").read_text().splitlines()
    assert [call.split()[-2:] for call in hub_calls] == [
        [hub_url(repository_of(source), "0.10.1-rc.1"), "unset"] for source in IMAGES
    ], "each repository's tag, asked without a token"


def test_a_pre_release_without_images_yet_is_left_out_and_the_scan_completes(scan: Scan) -> None:
    """Its release run publishes the images only once it is approved and its tests pass.

    Until then Docker Hub has no such tag: the scan says so and scans latest, and does not try to
    pull an image that is not there. Docker Hub is asked per repository.
    """
    scan.releases(("0.10.1-rc.1", True), ("0.10.0", False))
    missing = IMAGES[1:]
    (scan.findings / "hub-missing").write_text(
        "".join(hub_url(repository_of(source), "0.10.1-rc.1") + "\n" for source in missing)
    )
    for source in missing:
        scan.fail(f"{source}-prerelease", "manifest unknown")
        scan.fail(f"{source}-prerelease-arm64", "manifest unknown")
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "0"
    assert scan.report("image-opal-server")["scanned"] == (
        "permitio/opal-server:latest and permitio/opal-server:0.10.1-rc.1"
        " for linux/amd64 and linux/arm64"
    )
    for source in missing:
        repository = repository_of(source)
        report = scan.report(source)
        assert report["incomplete"] == [], source
        assert report["scanned"] == (
            f"{repository}:latest for linux/amd64 and linux/arm64"
            " (the newest release, the pre-release 0.10.1-rc.1, has no image yet)"
        )
        for target in image_targets(repository, "0.10.1-rc.1"):
            assert target not in scan.scanned(), target
        assert f"Docker Hub has no {repository}:0.10.1-rc.1 yet" in result.stdout


def test_a_pre_release_docker_hub_does_not_answer_for_is_scanned_all_the_same(
    scan: Scan,
) -> None:
    """A pull that then fails leaves the source incomplete: the scan cannot tell it is not there."""
    scan.releases(("0.10.1-rc.1", True))
    (scan.findings / "hub-status").write_text("503")
    scan.fail("image-opal-server-prerelease", "manifest unknown")
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    assert scan.report("image-opal-server")["incomplete"] == ["manifest unknown"]
    for source in IMAGES:
        for target in image_targets(repository_of(source), "0.10.1-rc.1"):
            assert target in scan.scanned(), target
    assert (
        "Docker Hub did not say whether it has permitio/opal-server:0.10.1-rc.1, so it is scanned"
    ) in result.stdout


@pytest.mark.parametrize(
    "releases",
    [
        pytest.param([("0.10.0", False), ("0.10.0-rc.7", True)], id="the newest is GA"),
        pytest.param([], id="no release"),
    ],
)
def test_without_a_newer_pre_release_only_latest_is_scanned(
    scan: Scan, releases: list[tuple[str, bool]]
) -> None:
    scan.releases(*releases)
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    assert scan.report("image-opal-server")["scanned"] == (
        "permitio/opal-server:latest for linux/amd64 and linux/arm64"
    )
    assert [target for target in scan.scanned() if target.startswith("image")] == [
        target for source in IMAGES for target in image_targets(repository_of(source), "latest")
    ]
    assert not (scan.findings / "hub-calls").exists(), "Docker Hub is asked for a pre-release only"


def test_without_a_token_the_releases_are_not_read_and_only_latest_is_scanned(
    scan: Scan,
) -> None:
    scan.releases(("0.10.1-rc.1", True))
    result = scan.run(trufflehog="skip")

    assert result.returncode == 0, result.output
    assert scan.gh_calls() == []
    assert "the releases were not read" in result.stdout
    assert "the cedar-agent lock is the one this checkout's" in result.stdout
    for source in IMAGES:
        assert scan.report(source)["incomplete"] == [], source
        assert ":latest for" in scan.report(source)["scanned"], source


UNREAD_RELEASES = (
    "gh api could not read the releases of permitio/opal, so the images of a newer pre-release"
    " were not scanned"
)


def test_releases_that_cannot_be_read_leave_the_images_incomplete(scan: Scan) -> None:
    """The latest images are still scanned and report what they found; the source is incomplete."""
    (scan.findings / "releases.fail").write_text("")
    scan.give("image-opal-server", [pyjwt()])
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    report = scan.report("image-opal-server")
    assert [finding["ids"] for finding in report["findings"]] == [["CVE-2026-1"]]
    for source in IMAGES:
        assert scan.report(source)["incomplete"] == [UNREAD_RELEASES], source


@pytest.mark.parametrize("tag", ["v0.10.1-rc.1", "0.10.1 rc", "0.10.1/rc"])
def test_a_newest_tag_that_is_not_an_image_tag_is_not_scanned(scan: Scan, tag: str) -> None:
    scan.releases((tag, True))
    result = scan.run(trufflehog="skip", DEPENDABOT_ALERTS_TOKEN="a-token")

    assert result.returncode == 0, result.output
    assert scan.outputs["code"] == "2"
    assert not [target for target in scan.scanned() if target.endswith(f":{tag}")]
    assert scan.report("image-opal-server")["incomplete"] == [
        f'the newest release\'s tag "{tag}" is not an image tag, so its images were not scanned'
    ]
