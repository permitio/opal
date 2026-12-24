"""Tests of .github/scripts/digest-facts.sh: the files it writes and its failure paths.

Each test runs the script in a throwaway copy of the repository with a
.github/binaries.lock and a .github/image-waivers.toml of its own, and the
real image_gate.py, which reads the waivers. A fake gh answers each API path
with JSON the test writes, and a fake curl answers the GitHub API paths the
test wrote a reply for and fails for anything else, so no test uses the
network.
"""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/digest-facts.sh"
IMAGE_GATE = ".github/scripts/image_gate.py"
REPO = "example/opal"
NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
GH_TOKEN = "gh-token-for-tests"
RUNS = f"repos/{REPO}/actions/workflows/security.yml/runs?branch=master&event={{}}&per_page=30"
CODEOWNERS_ERRORS = f"repos/{REPO}/codeowners/errors"
LOCK = """\
# The release binaries, as .github/binaries.lock lists them.

[alpha]
version = 1.2.3
url = https://github.com/example-org/alpha/releases/download/v{version}/alpha.tar.gz
archive = tar.gz
"""

# The fake gh logs the tokens it was given and its arguments, then prints the reply the test wrote
# for the API path. It fails like gh on an HTTP error when the test refused the path, and like gh
# on a 404 when the test wrote no reply.
FAKE_GH = r"""set -euo pipefail
printf '%s\t%s\t%s\n' "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" "$*" >>"$FAKE_GH_LOG"
if [[ ${1:-} != api ]]; then
  echo "fake gh: only gh api is faked" >&2
  exit 1
fi
shift
if [[ ${1:-} == --paginate ]]; then
  shift
fi
reply=$FAKE_GH_DIR/$(printf '%s' "$1" | tr -c 'A-Za-z0-9' '_')
if [[ -f $reply.refused ]]; then
  echo '{"message": "refused by the test"}'
  cat -- "$reply.refused" >&2
  exit 1
fi
if [[ ! -f $reply ]]; then
  echo "gh: Not Found (HTTP 404): $1" >&2
  exit 1
fi
cat -- "$reply"
"""

# The fake curl logs the tokens it was given and its arguments. It prints the reply the test
# wrote for a GitHub API URL, its last argument, fails like curl --fail on a 404 for one without
# a reply, and fails for any other URL.
FAKE_CURL = r"""printf '%s\t%s\t%s\n' "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" "$*" \
  >>"$FAKE_CURL_LOG"
url=${*: -1}
if [[ $url == https://api.github.com/* ]]; then
  path=${url#https://api.github.com/}
  reply=$FAKE_GH_DIR/curl-$(printf '%s' "$path" | tr -c 'A-Za-z0-9' '_')
  if [[ -f $reply ]]; then
    cat -- "$reply"
    exit 0
  fi
  echo "curl: (22) The requested URL returned error: 404" >&2
  exit 22
fi
echo "fake curl: the tests use no network" >&2
exit 7
"""
REFUSED = (
    "gh: Although you appear to have the correct authorization credentials, the `example-org` "
    "organization has an IP allow list enabled, and your IP address is not permitted to access "
    "this resource. (HTTP 403)"
)


def iso(days_ago: float) -> str:
    """The time some days before NOW, as GitHub's API writes times."""
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pull(
    number: int, days_ago: float, login: str = "dependabot[bot]", title: str = ""
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title or f"Bump package {number}",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "created_at": iso(days_ago),
        "user": {"login": login},
    }


def run_of(run_id: int, event: str, days_ago: float) -> dict[str, Any]:
    return {"id": run_id, "event": event, "created_at": iso(days_ago)}


def job(
    run_id: int, name: str = "security-scan", conclusion: str | None = "success"
) -> dict[str, Any]:
    return {
        "name": name,
        "conclusion": conclusion,
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{run_id}0",
        "completed_at": iso(1) if conclusion is not None else None,
    }


def release(
    tag: str, days_ago: float, *, draft: bool = False, prerelease: bool = False
) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": iso(days_ago),
    }


def waiver(
    vuln_id: str, days: float, package: str = "pkg", reason: str = "accepted for the test"
) -> str:
    """One [[waiver]] table of .github/image-waivers.toml, expiring some days after NOW."""
    expires = (NOW + timedelta(days=days)).date().isoformat()
    return (
        f"[[waiver]]\nid = {json.dumps(vuln_id)}\npackage = {json.dumps(package)}\n"
        f"expires = {expires}\nreason = {json.dumps(reason)}\n"
    )


def codeowners_error(
    line: int, kind: str, source: str, suggestion: str | None = None
) -> dict[str, Any]:
    """One error of the list GitHub returns for the code owners file."""
    return {
        "line": line,
        "column": 1,
        "kind": kind,
        "source": source,
        "suggestion": suggestion,
        "message": f"{kind} on line {line}:\n\n  {source}\n  ^",
        "path": ".github/CODEOWNERS",
    }


class Digest:
    """A throwaway repository with digest-facts.sh and fake gh and curl.

    It starts with replies in which nothing needs attention: a Dependabot pull request 3 days old,
    a security scan that succeeded a day ago, alpha at its newest release, an image waiver that
    expires in 90 days, and a code owners file without errors.
    """

    def __init__(self, repo: ThrowawayRepo, tmp_path: Path) -> None:
        self.repo = repo
        self.gh_dir = tmp_path / "gh"
        self.gh_dir.mkdir()
        self.gh_log = tmp_path / "gh.log"
        self.curl_log = tmp_path / "curl.log"
        self.out = tmp_path / "digest"
        repo.copy(SCRIPT, IMAGE_GATE)
        repo.write(".github/binaries.lock", LOCK)
        self.waivers(waiver("CVE-2026-1", 90))
        repo.stub("gh", FAKE_GH)
        repo.stub("curl", FAKE_CURL)
        self.pulls([pull(7, 3), pull(9, 30, login="someone")])
        self.runs("schedule", [run_of(101, "schedule", 1)])
        self.runs("workflow_dispatch", [])
        self.jobs(101, [job(101, name="digest", conclusion="skipped"), job(101)])
        self.releases("example-org/alpha", [release("v1.2.3", 40), release("v1.2.2", 80)])
        self.code_owners([])

    def reply(self, path: str, body: object) -> None:
        """Set the fake gh's reply for an API path: JSON, or text as it is."""
        text = body if isinstance(body, str) else json.dumps(body)
        (self.gh_dir / re.sub(r"[^A-Za-z0-9]", "_", path)).write_text(text)

    def no_reply(self, path: str) -> None:
        """Make the fake gh fail for an API path."""
        (self.gh_dir / re.sub(r"[^A-Za-z0-9]", "_", path)).unlink()

    def refuse(self, path: str, message: str) -> None:
        """Make the fake gh fail for an API path as gh fails on an HTTP error, with its message."""
        name = re.sub(r"[^A-Za-z0-9]", "_", path) + ".refused"
        (self.gh_dir / name).write_text(message + "\n")

    def public_releases(self, project: str, releases: object) -> None:
        """Set the fake curl's reply for a project's releases, read without a token."""
        path = f"repos/{project}/releases?per_page=30"
        text = releases if isinstance(releases, str) else json.dumps(releases)
        (self.gh_dir / ("curl-" + re.sub(r"[^A-Za-z0-9]", "_", path))).write_text(text)

    def waivers(self, text: str) -> None:
        self.repo.write(".github/image-waivers.toml", text)

    def pulls(self, *pages: list[dict[str, Any]]) -> None:
        self.reply(
            f"repos/{REPO}/pulls?state=open&per_page=100",
            "".join(json.dumps(page) for page in pages),
        )

    def runs(self, event: str, runs: list[dict[str, Any]]) -> None:
        self.reply(RUNS.format(event), {"total_count": len(runs), "workflow_runs": runs})

    def jobs(self, run_id: int, jobs: list[dict[str, Any]]) -> None:
        self.reply(f"repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100", {"jobs": jobs})

    def releases(self, project: str, releases: object) -> None:
        self.reply(f"repos/{project}/releases?per_page=30", releases)

    def code_owners(self, errors: list[dict[str, Any]]) -> None:
        """Set the errors GitHub finds in the code owners file of the default branch."""
        self.reply(CODEOWNERS_ERRORS, {"errors": errors})

    def run(self, *args: str, **changes: str | None) -> ScriptRun:
        """Run digest-facts.sh.

        Args:
            *args: Its arguments, instead of the output directory.
            **changes: Variables to set, or to leave out with None, besides GITHUB_REPOSITORY,
                DIGEST_NOW, GH_TOKEN and what the fakes read.

        Returns:
            The exit code and the output.
        """
        path = changes.pop("PATH", None)
        env: dict[str, str | None] = {
            "GITHUB_REPOSITORY": REPO,
            "DIGEST_NOW": str(int(NOW.timestamp())),
            "GH_TOKEN": GH_TOKEN,
            "FAKE_GH_DIR": str(self.gh_dir),
            "FAKE_GH_LOG": str(self.gh_log),
            "FAKE_CURL_LOG": str(self.curl_log),
        }
        env.update(changes)
        return self.repo.run(
            SCRIPT,
            *(args or (str(self.out),)),
            env={k: v for k, v in env.items() if v is not None},
            path=path,
        )

    @property
    def written(self) -> set[str]:
        """The files of the output directory, or none when the script did not make it."""
        return {path.name for path in self.out.iterdir()} if self.out.exists() else set()

    def rows(self, name: str) -> list[dict[str, Any]]:
        """What pulls.json or last-scan.json holds."""
        rows: list[dict[str, Any]] = json.loads((self.out / f"{name}.json").read_text())
        return rows

    def facts(self, name: str) -> dict[str, Any]:
        """What another file of the output directory holds."""
        facts: dict[str, Any] = json.loads((self.out / f"{name}.json").read_text())
        return facts

    @property
    def gh_calls(self) -> list[list[str]]:
        """Each gh run: its GH_TOKEN, GITHUB_TOKEN and arguments."""
        if not self.gh_log.exists():
            return []
        return [line.split("\t") for line in self.gh_log.read_text().splitlines()]

    @property
    def curl_calls(self) -> list[list[str]]:
        """Each curl run: its GH_TOKEN, GITHUB_TOKEN and arguments."""
        if not self.curl_log.exists():
            return []
        return [line.split("\t") for line in self.curl_log.read_text().splitlines()]


@pytest.fixture
def digest(throwaway_repo: ThrowawayRepo, tmp_path: Path) -> Digest:
    return Digest(throwaway_repo, tmp_path)


FILES = {"pulls.json", "last-scan.json", "binaries.json", "waivers.json", "owners.json"}


def test_writes_a_file_for_each_part_of_the_digest(digest: Digest) -> None:
    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.written == FILES
    assert digest.rows("pulls") == [
        {
            "number": 7,
            "title": "Bump package 7",
            "url": f"https://github.com/{REPO}/pull/7",
            "createdAt": iso(3),
        }
    ]
    assert digest.rows("last-scan") == [
        {
            "conclusion": "success",
            "status": "completed",
            "url": f"https://github.com/{REPO}/actions/runs/101/job/1010",
            "createdAt": iso(1),
        }
    ]
    assert digest.facts("binaries") == {
        "result": "passed",
        "adopt": 0,
        "by_hand": 0,
        "later": 0,
        "lines": ["alpha 1.2.3 is the newest release."],
    }
    assert digest.facts("waivers") == {
        "entries": [
            {
                "id": "CVE-2026-1",
                "package": "pkg",
                "version": None,
                "until": "2027-02-07",
                "reason": "accepted for the test",
            }
        ]
    }
    assert digest.facts("owners") == {"result": "passed", "errors": 0, "lines": []}


def test_the_token_reaches_only_gh(digest: Digest) -> None:
    result = digest.run(GITHUB_TOKEN="github-token-for-tests")

    assert result.returncode == 0, result.output
    assert digest.gh_calls
    for token, github_token, _ in digest.gh_calls:
        assert (token, github_token) == (GH_TOKEN, "unset")
    for secret in (GH_TOKEN, "github-token-for-tests"):
        assert secret not in result.output


def test_lists_the_dependabot_pull_requests_of_every_page(digest: Digest) -> None:
    digest.pulls([pull(7, 3), pull(5, 1, login="someone")], [pull(8, 20), pull(6, 3)])

    result = digest.run()

    assert result.returncode == 0, result.output
    assert [one["number"] for one in digest.rows("pulls")] == [7, 8, 6]
    assert any(call[2].startswith("api --paginate repos/") for call in digest.gh_calls)


def test_no_open_dependabot_pull_request(digest: Digest) -> None:
    digest.pulls([pull(9, 30, login="someone")])

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.rows("pulls") == []


def test_keeps_the_values_from_outside_as_they_are(digest: Digest) -> None:
    """The action escapes them, so the script must not."""
    digest.pulls([pull(7, 3, title="Bump <x> & <!channel>")])

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.rows("pulls")[0]["title"] == "Bump <x> & <!channel>"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_security_scan_that_did_not_succeed_keeps_how_it_ended(
    digest: Digest, conclusion: str
) -> None:
    digest.jobs(101, [job(101, conclusion=conclusion)])

    result = digest.run()

    assert result.returncode == 0, result.output
    (scan,) = digest.rows("last-scan")
    assert scan["conclusion"] == conclusion
    assert scan["url"] == f"https://github.com/{REPO}/actions/runs/101/job/1010"


def test_takes_the_newest_finished_security_scan_job_of_scheduled_and_manual_runs(
    digest: Digest,
) -> None:
    digest.runs("schedule", [run_of(10, "schedule", 1), run_of(8, "schedule", 4)])
    digest.runs(
        "workflow_dispatch",
        [run_of(12, "workflow_dispatch", 2), run_of(11, "workflow_dispatch", 3)],
    )
    digest.jobs(10, [job(10, name="digest"), job(10, conclusion="skipped")])
    digest.jobs(12, [job(12, conclusion=None)])
    digest.jobs(11, [job(11, name="other", conclusion="failure"), job(11)])
    digest.jobs(8, [job(8, conclusion="failure")])

    result = digest.run()

    assert result.returncode == 0, result.output
    (scan,) = digest.rows("last-scan")
    assert scan["conclusion"] == "success"
    assert scan["url"] == f"https://github.com/{REPO}/actions/runs/11/job/110"
    looked_up = [
        run_id.group(1)
        for call in digest.gh_calls
        if "/jobs?" in call[2] and (run_id := re.search(r"/runs/([0-9]+)/jobs", call[2]))
    ]
    assert looked_up == ["10", "12", "11"]


@pytest.mark.parametrize(
    "runs",
    [
        pytest.param([], id="no runs"),
        pytest.param([run_of(10, "schedule", 1)], id="no security-scan job that finished"),
    ],
)
def test_no_security_scan_job_is_an_empty_list(
    digest: Digest, runs: list[dict[str, object]]
) -> None:
    digest.runs("schedule", runs)
    digest.jobs(10, [job(10, name="digest"), job(10, conclusion="skipped")])

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.rows("last-scan") == []


@pytest.mark.parametrize(
    ("releases", "line", "adopt", "later"),
    [
        pytest.param(
            [release("v1.3.0", 10), release("v1.2.3", 40)],
            "alpha 1.2.3: 1.3.0, published 2026-10-30, can be adopted.",
            1,
            0,
            id="a newer release 10 days old",
        ),
        pytest.param(
            [release("v1.3.0", 7)],
            "alpha 1.2.3: 1.3.0, published 2026-11-02, can be adopted.",
            1,
            0,
            id="a newer release exactly 7 days old",
        ),
        pytest.param(
            [release("v1.3.0", 2)],
            "alpha 1.2.3: 1.3.0, published 2026-11-07, can be adopted from 2026-11-14.",
            0,
            1,
            id="a newer release 2 days old",
        ),
        pytest.param(
            [release("v1.4.0", 2), release("v1.3.0", 10)],
            (
                "alpha 1.2.3: 1.3.0, published 2026-10-30, can be adopted. "
                "1.4.0, published 2026-11-07, can be adopted from 2026-11-14."
            ),
            1,
            1,
            id="one to adopt and a newer one to wait for",
        ),
        pytest.param(
            [release("v1.3.0", 20), release("v1.3.1", 10)],
            "alpha 1.2.3: 1.3.1, published 2026-10-30, can be adopted.",
            1,
            0,
            id="the newest of two to adopt",
        ),
        pytest.param(
            [release("1.10.0", 10)],
            "alpha 1.2.3: 1.10.0, published 2026-10-30, can be adopted.",
            1,
            0,
            id="versions compare as numbers",
        ),
        pytest.param(
            [
                release("v1.4.0", 30, draft=True),
                release("v1.5.0-rc1", 30, prerelease=True),
                release("v1.2.2", 60),
            ],
            "alpha 1.2.3 is the newest release.",
            0,
            0,
            id="drafts, prereleases and older releases",
        ),
        pytest.param([], "alpha 1.2.3 is the newest release.", 0, 0, id="no releases"),
    ],
)
def test_release_binaries(
    digest: Digest, releases: object, line: str, adopt: int, later: int
) -> None:
    digest.releases("example-org/alpha", releases)

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.facts("binaries") == {
        "result": "found" if adopt else "passed",
        "adopt": adopt,
        "by_hand": 0,
        "later": later,
        "lines": [line],
    }


def test_checks_every_entry_of_the_lock(digest: Digest) -> None:
    digest.repo.write(
        ".github/binaries.lock",
        LOCK
        + "\n[beta]\nversion=0.9.0\n"
        + "url = https://github.com/example-org/beta/releases/download/{version}/b.tar.gz\n"
        + "\n[gamma]\nversion = 2.0\nurl = https://downloads.example.invalid/gamma.tar.gz\n",
    )
    digest.releases("example-org/beta", [release("0.10.0", 10)])

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.facts("binaries") == {
        "result": "found",
        "adopt": 1,
        "by_hand": 1,
        "later": 0,
        "lines": [
            "alpha 1.2.3 is the newest release.",
            "beta 0.9.0: 0.10.0, published 2026-10-30, can be adopted.",
            "gamma 2.0: its url is not a GitHub release, so check it by hand.",
        ],
    }


ALPHA_RELEASES = "repos/example-org/alpha/releases?per_page=30"
LOCK_WITH_BETA = (
    LOCK
    + "\n[beta]\nversion = 0.9.0\n"
    + "url = https://github.com/example-org/beta/releases/download/{version}/b.tar.gz\n"
)


def test_a_project_whose_organization_refuses_the_token_is_read_without_it(digest: Digest) -> None:
    """An organization with an IP allow list refuses the job's token with HTTP 403.

    Its releases are public, so they are read without the token.
    """
    digest.repo.write(".github/binaries.lock", LOCK_WITH_BETA)
    digest.refuse(ALPHA_RELEASES, REFUSED)
    digest.public_releases("example-org/alpha", [release("v1.3.0", 10), release("v1.2.3", 40)])
    digest.releases("example-org/beta", [release("0.10.0", 10)])

    result = digest.run()

    assert result.returncode == 0, result.output
    binaries = digest.facts("binaries")
    assert binaries["lines"] == [
        "alpha 1.2.3: 1.3.0, published 2026-10-30, can be adopted.",
        "beta 0.9.0: 0.10.0, published 2026-10-30, can be adopted.",
    ]
    assert binaries["adopt"] == 2
    assert (
        "digest: GitHub refused the token for the releases of example-org/alpha; "
        "reading them without it" in result.stdout
    )
    (call,) = digest.curl_calls
    assert call[:2] == ["unset", "unset"]
    assert call[2].endswith(f" https://api.github.com/{ALPHA_RELEASES}")
    assert GH_TOKEN not in digest.curl_log.read_text()


UNREADABLE_ALPHA = (
    "alpha 1.2.3: its releases could not be read, so check it by hand; the run's log says why."
)


@pytest.mark.parametrize(
    ("break_it", "read_without_the_token"),
    [
        pytest.param(lambda d: d.no_reply(ALPHA_RELEASES), False, id="gh fails"),
        pytest.param(
            lambda d: d.releases("example-org/alpha", {"message": "API rate limit exceeded"}),
            False,
            id="not a list",
        ),
        pytest.param(
            lambda d: d.refuse(ALPHA_RELEASES, REFUSED),
            True,
            id="refused, and the read without the token fails",
        ),
        pytest.param(
            lambda d: (
                d.refuse(ALPHA_RELEASES, REFUSED),
                d.public_releases("example-org/alpha", {"message": "Not Found"}),
            ),
            True,
            id="refused, and the read without the token is not a list",
        ),
    ],
)
def test_a_project_whose_releases_cannot_be_read_is_its_own_line(
    digest: Digest, break_it: Callable[[Digest], None], *, read_without_the_token: bool
) -> None:
    digest.repo.write(".github/binaries.lock", LOCK_WITH_BETA)
    digest.releases("example-org/beta", [release("0.9.0", 40)])
    break_it(digest)

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.facts("binaries") == {
        "result": "found",
        "adopt": 0,
        "by_hand": 1,
        "later": 0,
        "lines": [UNREADABLE_ALPHA, "beta 0.9.0 is the newest release."],
    }
    assert "digest: the releases of example-org/alpha could not be read:" in result.stdout
    assert len(digest.curl_calls) == (1 if read_without_the_token else 0)


def test_lists_every_image_waiver_with_its_last_day_and_reason(digest: Digest) -> None:
    """The message decides which waivers are due, so the file has all of them."""
    digest.waivers(
        waiver("CVE-2026-1", 90)
        + waiver("CVE-2026-2", -5, package="a<b>", reason="Accepted <!channel> &\nuntil then")
    )

    result = digest.run()

    assert result.returncode == 0, result.output
    entries = {entry["id"]: entry for entry in digest.facts("waivers")["entries"]}
    assert entries.keys() == {"CVE-2026-1", "CVE-2026-2"}
    assert entries["CVE-2026-1"]["until"] == "2027-02-07"
    assert entries["CVE-2026-2"] == {
        "id": "CVE-2026-2",
        "package": "a<b>",
        "version": None,
        "until": "2026-11-04",
        "reason": "Accepted <!channel> &\nuntil then",
    }


def test_no_image_waivers(digest: Digest) -> None:
    digest.waivers("")

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.facts("waivers") == {"entries": []}


@pytest.mark.parametrize(
    ("name", "title", "break_it"),
    [
        pytest.param(
            "pulls",
            "Dependabot pull requests",
            lambda d: d.no_reply(f"repos/{REPO}/pulls?state=open&per_page=100"),
            id="pull requests: gh fails",
        ),
        pytest.param(
            "pulls",
            "Dependabot pull requests",
            lambda d: d.reply(
                f"repos/{REPO}/pulls?state=open&per_page=100",
                {"message": "Bad credentials"},
            ),
            id="pull requests: not a list",
        ),
        pytest.param(
            "pulls",
            "Dependabot pull requests",
            lambda d: d.reply(f"repos/{REPO}/pulls?state=open&per_page=100", ""),
            id="pull requests: nothing",
        ),
        pytest.param(
            "last-scan",
            "Last security scan",
            lambda d: d.no_reply(RUNS.format("schedule")),
            id="runs: gh fails",
        ),
        pytest.param(
            "last-scan",
            "Last security scan",
            lambda d: d.reply(RUNS.format("workflow_dispatch"), {"message": "Not Found"}),
            id="runs: no list of runs",
        ),
        pytest.param(
            "last-scan",
            "Last security scan",
            lambda d: d.no_reply(f"repos/{REPO}/actions/runs/101/jobs?per_page=100"),
            id="jobs: gh fails",
        ),
        pytest.param(
            "binaries",
            "Release binaries",
            lambda d: d.repo.write(".github/binaries.lock", "# no entries\n"),
            id="a lock without entries",
        ),
        pytest.param(
            "waivers",
            "Image waivers",
            lambda d: d.waivers(waiver("CVE-2026-1", 10).replace("reason", "owner")),
            id="waivers: a file the gate refuses",
        ),
        pytest.param(
            "waivers",
            "Image waivers",
            lambda d: d.waivers("[[waiver]\n"),
            id="waivers: not TOML",
        ),
        pytest.param(
            "waivers",
            "Image waivers",
            lambda d: (d.repo.root / ".github/image-waivers.toml").unlink(),
            id="waivers: no file",
        ),
    ],
)
def test_a_source_that_cannot_be_read_leaves_no_file(
    digest: Digest, name: str, title: str, break_it: Callable[[Digest], None]
) -> None:
    """Its part of the message then has no result, and the job fails after the post."""
    break_it(digest)

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.written == FILES - {f"{name}.json"}
    assert f"digest: {title} could not be read:" in result.stdout
    assert result.stdout.splitlines()[-2] == (
        "digest: DID NOT COMPLETE: 1 sources could not be read"
    )


def test_lists_each_code_owners_error(digest: Digest) -> None:
    digest.code_owners(
        [
            codeowners_error(5, "Unknown owner", "*                 @example/readers"),
            codeowners_error(3, "Invalid pattern", "***/*.rb @a", "Did you mean `**/*.rb`?"),
            codeowners_error(7, "Invalid owner", "/docs/ <!channel> & x@"),
        ]
    )

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.facts("owners") == {
        "result": "found",
        "errors": 3,
        "lines": [
            ".github/CODEOWNERS line 5: Unknown owner in “* @example/readers”",
            (
                ".github/CODEOWNERS line 3: Invalid pattern in “***/*.rb @a”; "
                "Did you mean `**/*.rb`?"
            ),
            ".github/CODEOWNERS line 7: Invalid owner in “/docs/ <!channel> & x@”",
        ],
    }


UNREADABLE_CODE_OWNERS = (
    "The errors in the code owners file could not be read, so check it on GitHub by hand;"
    " the run's log says why."
)
NOT_CODE_OWNERS_ERRORS = "GitHub returned something other than the errors in the code owners file"


@pytest.mark.parametrize(
    ("break_it", "why"),
    [
        pytest.param(
            lambda d: d.no_reply(CODEOWNERS_ERRORS),
            f"gh: Not Found (HTTP 404): {CODEOWNERS_ERRORS}",
            id="gh fails",
        ),
        pytest.param(
            lambda d: d.reply(CODEOWNERS_ERRORS, {"message": "Bad credentials"}),
            NOT_CODE_OWNERS_ERRORS,
            id="no list of errors",
        ),
        pytest.param(
            lambda d: d.reply(CODEOWNERS_ERRORS, [{"errors": []}]),
            NOT_CODE_OWNERS_ERRORS,
            id="a list",
        ),
        pytest.param(
            lambda d: d.reply(CODEOWNERS_ERRORS, ""),
            NOT_CODE_OWNERS_ERRORS,
            id="nothing",
        ),
    ],
)
def test_code_owners_errors_that_cannot_be_read_count_as_one_error(
    digest: Digest, break_it: Callable[[Digest], None], why: str
) -> None:
    break_it(digest)

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.written == FILES
    assert digest.facts("owners") == {
        "result": "found",
        "errors": 1,
        "lines": [UNREADABLE_CODE_OWNERS],
    }
    log = result.stdout.split("digest: the errors in the code owners file could not be read:\n")
    assert len(log) == 2, result.stdout
    assert why in log[1]


def test_counts_each_source_that_cannot_be_read(digest: Digest) -> None:
    digest.no_reply(f"repos/{REPO}/pulls?state=open&per_page=100")
    digest.waivers("[[waiver]\n")

    result = digest.run()

    assert result.returncode == 0, result.output
    assert digest.written == FILES - {"pulls.json", "waivers.json"}
    assert "digest: DID NOT COMPLETE: 2 sources could not be read" in result.stdout


def test_a_temporary_directory_that_cannot_be_made(digest: Digest, tmp_path: Path) -> None:
    result = digest.run(RUNNER_TEMP=str(tmp_path / "missing"))

    assert result.returncode == 2
    assert "digest: creating a temporary directory failed" in result.stdout
    assert digest.gh_calls == []


def test_an_output_directory_that_exists_does_not_run(digest: Digest) -> None:
    """A file of an earlier run would otherwise read as this run's."""
    digest.out.mkdir()

    result = digest.run()

    assert result.returncode == 2
    assert f"digest: creating the output directory {digest.out} failed" in result.stdout
    assert digest.gh_calls == []


def test_a_relative_output_directory_is_one_of_the_working_directory(digest: Digest) -> None:
    result = digest.run("digest")

    assert result.returncode == 0, result.output
    assert {path.name for path in (digest.repo.root / "digest").iterdir()} == FILES


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"GITHUB_REPOSITORY": None}, id="no GITHUB_REPOSITORY"),
        pytest.param({"GITHUB_REPOSITORY": "opal"}, id="GITHUB_REPOSITORY without an owner"),
        pytest.param({"GITHUB_REPOSITORY": "example/opal/x"}, id="GITHUB_REPOSITORY of 3 parts"),
        pytest.param({"GITHUB_REPOSITORY": "exa mple/opal"}, id="GITHUB_REPOSITORY with a space"),
        pytest.param({"GITHUB_REPOSITORY": "example/op$al"}, id="GITHUB_REPOSITORY with a $"),
        pytest.param({"DIGEST_NOW": "yesterday"}, id="DIGEST_NOW is a word"),
        pytest.param({"DIGEST_NOW": "-1"}, id="DIGEST_NOW is negative"),
        pytest.param({"DIGEST_NOW": "1.5"}, id="DIGEST_NOW is a fraction"),
    ],
)
def test_wrong_settings_do_not_run(digest: Digest, changes: dict[str, str | None]) -> None:
    result = digest.run(**changes)

    assert result.returncode == 2
    assert result.stdout.splitlines()[-2] == "digest: DID NOT RUN"
    assert digest.gh_calls == []
    assert digest.written == set()


@pytest.mark.parametrize("args", [("",), ("one", "two")], ids=["an empty argument", "two"])
def test_wrong_arguments_do_not_run(digest: Digest, args: tuple[str, ...]) -> None:
    result = digest.run(*args)

    assert result.returncode == 2
    assert "digest: usage: digest-facts.sh <output dir>" in result.stdout
    assert digest.gh_calls == []


@pytest.mark.parametrize("missing", ["jq", "gh", "curl", "python3"])
def test_a_missing_tool_does_not_run(digest: Digest, missing: str) -> None:
    for stub in ("gh", "curl"):
        if stub == missing:
            (digest.repo.stubs / stub).unlink()
    tools = [tool for tool in ("bash", "od", "tr", "jq", "python3") if tool != missing]

    result = digest.run(PATH=digest.repo.path_with_only(*tools))

    assert result.returncode == 2
    assert f"digest: {missing} is not installed" in result.stdout
    assert digest.written == set()


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({}, id="a digest"),
        pytest.param({"DIGEST_NOW": "x"}, id="a digest that fails"),
    ],
)
def test_everything_is_printed_with_workflow_commands_stopped(
    digest: Digest, changes: dict[str, str | None]
) -> None:
    result = digest.run(**changes)

    lines = result.stdout.splitlines()
    start = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[0])
    assert start, f"the first line does not stop workflow commands: {lines[0]!r}"
    assert lines[-1] == f"::{start.group(1)}::"
    assert result.stdout.count(start.group(1)) == 2
