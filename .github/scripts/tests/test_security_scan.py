"""End-to-end tests for .github/scripts/security-scan.sh.

Each test runs the real scan script, security-slack.ts and notify.sh in a throwaway git
repository. gitleaks and TruffleHog are the real releases that .github/binaries.lock pins, fetched
once per test session; a test can swap TruffleHog for a fake one to reach a failure. The
dependency scans are stubbed: vuln.sh prepares two small trees, trivy.sh writes the findings the
test gives it, and a fake uv resolves the PyPI release and keeps the arguments it was given. A
a fake node runs security-slack.ts with a preload that keeps the Slack message it was
sent instead of posting it, and a fake curl answers raw.githubusercontent.com, where it
keeps the URL and writes a Cargo.lock for cedar-agent. A
fake git answers git ls-remote with the commit of cedar-agent's tag, and runs the real git for
everything else.
"""

import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCAN = ".github/scripts/security-scan.sh"
COPIED = (
    SCAN,
    ".github/scripts/security-slack.ts",
    ".github/scripts/slack.ts",
    ".github/scripts/package.json",
    ".github/scripts/notify.sh",
    ".github/binaries.lock",
    ".gitleaks.toml",
)
REPO_ROOT = Path(__file__).resolve().parents[3]
WEBHOOK = "https://hooks.slack.com/services/T0/B0/x"


def real_node() -> str:
    """The node that runs security-slack.ts, found before the test changes PATH."""
    found = shutil.which("node")
    assert found is not None, "security-slack.ts needs node on PATH"
    return found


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

TRIVY = """\
set -euo pipefail
case $2 in
image-arm64:permitio/opal-server:latest) key=image-opal-server-arm64 ;;
image*:permitio/opal-server:latest) key=image-opal-server ;;
image*:permitio/opal-client:latest) key=image-opal-client ;;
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

# node runs the real node with a preload that replaces fetch: the Slack post is kept in
# POST_PAYLOAD, and nothing leaves the machine.
RECORD_POST = """\
import { writeFileSync } from "node:fs";
globalThis.fetch = async (url, init) => {
  writeFileSync(process.env.POST_PAYLOAD, init.body);
  return new Response("ok", { status: 200 });
};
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
        self.payload = repo.tmp / "payload.json"
        (self.findings / "record-post.mjs").write_text(RECORD_POST)
        self.summary = repo.tmp / "step-summary.md"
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
        node_script = (
            f"set -euo pipefail\nexec {real_node()} "
            '--import "$STUB_FINDINGS/record-post.mjs" "$@"\n'
        )
        repo.stub("node", node_script)
        repo.stub("gh", "exit 1\n")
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

    def run(self, trufflehog: str = "run", fake_trufflehog: Path | None = None) -> ScriptRun:
        env = {
            "GITHUB_REPOSITORY": "permitio/opal",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "42",
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "SECURITY_SLACK_WEBHOOK_URL": WEBHOOK,
            "TOOL_CACHE": str(self.tool_cache),
            "STUB_FINDINGS": str(self.findings),
            "POST_PAYLOAD": str(self.payload),
            "UV_ARGS": str(self.uv_args),
        }
        if fake_trufflehog is not None:
            env["FAKE_TRUFFLEHOG"] = str(fake_trufflehog)
        return self.repo.run(SCAN, "--trufflehog", trufflehog, env=env)

    def fetched(self) -> list[str]:
        """The command lines curl fetched from raw.githubusercontent.com with."""
        path = self.findings / "curl-fetches"
        return path.read_text().splitlines() if path.exists() else []

    def listed(self) -> list[str]:
        """The command lines git ls-remote ran with."""
        path = self.findings / "git-ls-remote"
        return path.read_text().splitlines() if path.exists() else []

    def posted(self) -> str:
        """The Slack message the recorder kept: its headline, then the text of its blocks."""
        message = json.loads(self.payload.read_text())
        headline = str(message["text"])
        block_texts: list[str] = [
            block["text"]["text"] for block in message["blocks"] if "text" in block
        ]
        return "\n".join([headline, *block_texts])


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


def row(summary: str, scanner: str, scope: str) -> str:
    """The job summary's table row of one source."""
    prefix = f"| {scanner} | {scope} | "
    return next(line for line in summary.splitlines() if line.startswith(prefix))


def test_a_full_scan_runs_trufflehog_on_the_bare_mirror(scan: Scan) -> None:
    scan.give("image-opal-server", [pyjwt()])
    scan.give("image-opal-client", [pyjwt()])
    result = scan.run()
    assert result.returncode == 0, result.output
    summary = scan.summary.read_text()
    assert row(summary, "TruffleHog", "git history, verified only").endswith("| none verified |")
    assert "0 findings, 0 accepted, 0 new" in row(summary, "gitleaks", "git history")
    assert row(summary, "Trivy", "opal-server:latest").endswith("| 1 critical |")
    assert row(summary, "Trivy", "oldest allowed versions").endswith(
        "| clean · 1 pinned packages |"
    )
    message = scan.posted()
    assert message.startswith(":rotating_light: permitio/opal: 1 high/critical vulnerability")
    assert "• *critical 9.1* — `pyjwt@2.13.0` — PyJWT accepts a forged token" in message
    assert "_(server image, client image)_" in message
    assert "(`opal-client==0.9.9 opal-server==0.9.9`): clean" in message
    assert "(`all ecosystems`): skipped: no Dependabot alerts token" in message
    assert message.endswith("<https://github.com/permitio/opal/actions/runs/42|Workflow run>")
    assert result.stdout.rstrip().endswith("security-scan: 1 high/critical vulnerability found")


def test_without_trufflehog_the_report_has_no_trufflehog_line(scan: Scan) -> None:
    result = scan.run(trufflehog="skip")
    assert result.returncode == 0, result.output
    assert "• *TruffleHog*" not in scan.posted()
    assert "| TruffleHog |" not in scan.summary.read_text()
    assert scan.posted().startswith(":white_check_mark:")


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


def test_a_source_that_did_not_complete_fails_the_scan_with_its_reason(
    scan: Scan,
) -> None:
    scan.fail("image-opal-server", "Trivy listed no package in permitio/opal-server:latest")
    result = scan.run(trufflehog="skip")
    assert result.returncode == 2, result.output
    summary = scan.summary.read_text()
    assert row(summary, "Trivy", "opal-server:latest").endswith(
        "| did not complete: Trivy listed no package in permitio/opal-server:latest |"
    )
    message = scan.posted()
    assert message.startswith(":warning: permitio/opal: security scan incomplete")
    assert ":warning: did not complete: Trivy listed no package" in message
    assert result.stdout.rstrip().endswith("security-scan: security scan incomplete")


def test_a_shallow_clone_makes_both_history_scans_incomplete(scan: Scan) -> None:
    head = git(scan.repo.root, "rev-parse", "HEAD")
    (scan.repo.root / ".git/shallow").write_text(head + "\n")
    result = scan.run()
    assert result.returncode == 2, result.output
    summary = scan.summary.read_text()
    reason = "did not complete: the repository is a shallow clone, which lacks part of the history"
    assert reason in row(summary, "gitleaks", "git history")
    assert reason in row(summary, "TruffleHog", "git history, verified only")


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
    assert result.returncode == 2, result.output
    expected = (
        "trufflehog exited 1: failed to scan Git: stat <work>/mirror.git/.git: no such file or "
        "directory, token <redacted> from <url>"
    )
    assert expected in result.stdout
    assert expected in scan.posted().replace("&lt;", "<").replace("&gt;", ">")
    for text in (result.output, scan.summary.read_text(), scan.posted()):
        assert token not in text
        assert "hunter2" not in text


def test_a_verified_secret_fails_the_scan_and_is_listed_in_slack_only(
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
    assert result.returncode == 1, result.output
    message = scan.posted()
    assert message.startswith(
        ":rotating_light: permitio/opal: TruffleHog verified 1 secret that works, revoke now"
    )
    assert "• *verified* — `creds.py:3` — AWS — commit `abc123def456`" in message
    assert "AKIAEXAMPLEREDACTED" in message
    for text in (result.output, scan.summary.read_text()):
        assert "creds.py" not in text
        assert "AKIAEXAMPLEREDACTED" not in text
    for text in (result.output, scan.summary.read_text(), message):
        assert "the-raw-secret-value" not in text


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
    summary = scan.summary.read_text()
    assert row(summary, "Trivy", "cedar-agent 9.9.9 crates").endswith("| 1 high |")
    message = scan.posted()
    assert "• *Trivy* (`cedar-agent 9.9.9 crates`): 1 high" in message
    assert "`hashbrown@0.15.0`" in message
    assert "_(cedar-agent)_" in message


def test_a_cedar_agent_lock_that_cannot_be_fetched_fails_the_scan(scan: Scan) -> None:
    scan.fail("cedar-agent-lock", "")
    result = scan.run(trufflehog="skip")
    assert result.returncode == 2, result.output
    summary = scan.summary.read_text()
    assert row(summary, "Trivy", "cedar-agent 9.9.9 crates").endswith(
        f"| did not complete: fetching {CEDAR_LOCK_URL} failed |"
    )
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
    assert result.returncode == 2, result.output
    assert f"{CEDAR_SOURCE} {message}" in row(
        scan.summary.read_text(), "Trivy", "cedar-agent crates"
    )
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
    assert result.returncode == 2, result.output
    assert message in row(scan.summary.read_text(), "Trivy", "cedar-agent 9.9.9 crates")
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
    assert row(scan.summary.read_text(), "Trivy", f"cedar-agent {tag.group(1)} crates")


# A node stand-in for security-slack.ts that writes the report files and then fails the way the
# real script does when Slack refuses the message.
REFUSING_NODE = """\
summary=''
headline=''
while [[ $# -gt 0 ]]; do
  case $1 in
    --summary-out) summary=$2 ;;
    --headline-out) headline=$2 ;;
  esac
  shift
done
echo '## Security scan' >"$summary"
echo 'no high/critical vulnerabilities found' >"$headline"
echo 'security-slack: Slack refused the message' >&2
exit 2
"""


def test_the_summary_is_printed_when_the_report_is_not_posted(scan: Scan) -> None:
    """A report that Slack refuses still prints its summary, and the run fails."""
    scan.repo.stub("node", REFUSING_NODE)
    result = scan.run(trufflehog="skip")

    assert result.returncode == 2, result.output
    assert "## Security scan" in result.stdout
    assert "## Security scan" in scan.summary.read_text()


def test_the_report_annotations_are_read_as_commands_after_the_resume_line(scan: Scan) -> None:
    """Workflow commands in the report's output run only after the scan's output resumes them.

    A command that the report prints while the scan's output is stopped is printed as text.
    """
    scan.repo.stub(
        "node",
        REFUSING_NODE.replace(
            "echo 'security-slack: Slack refused the message' >&2",
            "echo '::notice title=Security report::posted'",
        ),
    )
    result = scan.run(trufflehog="skip")

    token = re.search(r"^::stop-commands::(\w+)$", result.stdout, re.MULTILINE)
    assert token is not None, result.output
    resume_at = result.stdout.index(f"::{token.group(1)}::")
    assert result.stdout.index("::notice title=Security report::posted") > resume_at


def test_a_platform_that_did_not_scan_keeps_the_findings_of_the_other(scan: Scan) -> None:
    """The image is incomplete, and the platform that scanned still reports what it found."""
    scan.give("image-opal-server", [pyjwt()])
    scan.fail("image-opal-server-arm64", "Trivy listed no package in permitio/opal-server:latest")
    result = scan.run(trufflehog="skip")

    assert result.returncode == 2, result.output
    message = scan.posted()
    assert "CVE-2026-1" in message
    assert "did not complete: Trivy listed no package" in message
