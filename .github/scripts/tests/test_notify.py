"""Tests for .github/scripts/notify.sh, which posts a notice to the security Slack channel.

A fake curl first on PATH stands in for the webhook: it saves the JSON payload it was sent, its
arguments and the config it read, and answers with the HTTP status or curl exit code the test asks
for.
"""

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import ScriptRun, ThrowawayRepo

NOTIFY = ".github/scripts/notify.sh"
WEBHOOK = "https://hooks.example.invalid/services/T0/B0/x"
FAKE_CURL = """\
payload=$(cat)
printf '%s' "$payload" >"$CURL_PAYLOAD"
printf '%s\n' "$@" >"$CURL_ARGS"
previous=''
for arg in "$@"; do
  if [[ $previous == --config ]]; then
    cat -- "$arg" >"$CURL_CONFIG"
  fi
  previous=$arg
done
if [[ -n ${CURL_EXIT:-} ]]; then
  exit "$CURL_EXIT"
fi
printf '%s' "${CURL_STATUS:-200}"
"""


@pytest.fixture
def repo(throwaway_repo: ThrowawayRepo) -> ThrowawayRepo:
    """A throwaway copy with notify.sh and a fake curl."""
    throwaway_repo.copy(NOTIFY)
    throwaway_repo.stub("curl", FAKE_CURL)
    return throwaway_repo


def run(repo: ThrowawayRepo, *args: str, **env: str) -> ScriptRun:
    """Run notify.sh with the fake curl's payload file and the given variables."""
    variables = {
        "CURL_PAYLOAD": str(repo.tmp / "payload.json"),
        "CURL_ARGS": str(repo.tmp / "args.txt"),
        "CURL_CONFIG": str(repo.tmp / "config.txt"),
        "GITHUB_REPOSITORY": "permitio/opal",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_RUN_ID": "42",
    }
    variables.update(env)
    return repo.run(NOTIFY, *args, env=variables)


def posted_text(repo: ThrowawayRepo) -> str:
    """The text of the message the fake curl was sent."""
    return str(json.loads((repo.tmp / "payload.json").read_text())["text"])


def test_a_check_notice_has_the_repo_check_result_and_run_link(repo: ThrowawayRepo) -> None:
    body = repo.write("body.txt", "• first\n• second\n")
    result = run(repo, "digest", "PASS", str(body), SECURITY_SLACK_WEBHOOK_URL=WEBHOOK)
    assert result.returncode == 0, result.output
    assert posted_text(repo) == (
        "permitio/opal digest: PASS. <https://github.com/permitio/opal/actions/runs/42|Run>\n"
        "• first\n• second"
    )
    assert "notify: posted to the security channel (HTTP 200)" in result.stdout


def test_a_check_notice_escapes_its_result(repo: ThrowawayRepo) -> None:
    result = run(repo, "digest", "<!channel> & co", SECURITY_SLACK_WEBHOOK_URL=WEBHOOK)
    assert result.returncode == 0, result.output
    assert "digest: &lt;!channel&gt; &amp; co." in posted_text(repo)


def test_without_a_webhook_it_warns_and_passes(repo: ThrowawayRepo) -> None:
    summary = repo.tmp / "summary.md"
    result = run(repo, "scan", "PASS", GITHUB_STEP_SUMMARY=str(summary))
    assert result.returncode == 0, result.output
    assert "::warning title=Slack::SECURITY_SLACK_WEBHOOK_URL is not set" in result.stdout
    assert "SECURITY_SLACK_WEBHOOK_URL is not set" in summary.read_text()
    assert not (repo.tmp / "payload.json").exists()


def test_a_webhook_that_is_not_https_does_not_run(repo: ThrowawayRepo) -> None:
    result = run(repo, "scan", "PASS", SECURITY_SLACK_WEBHOOK_URL="http://hooks.example.invalid")
    assert result.returncode == 2
    assert "notify: DID NOT RUN: SECURITY_SLACK_WEBHOOK_URL is not an https URL" in result.stdout
    assert "hooks.example.invalid" not in result.output


def test_curl_reads_the_webhook_from_a_config_and_not_its_command_line(repo: ThrowawayRepo) -> None:
    result = run(repo, "scan", "PASS", SECURITY_SLACK_WEBHOOK_URL=WEBHOOK)
    assert result.returncode == 0, result.output
    arguments = (repo.tmp / "args.txt").read_text()
    assert arguments.splitlines()[0] == "--disable"
    assert WEBHOOK not in arguments
    assert (repo.tmp / "config.txt").read_text() == f'url = "{WEBHOOK}"\n'
    assert posted_text(repo).startswith("permitio/opal scan: PASS.")


@pytest.mark.parametrize(
    "webhook",
    [WEBHOOK + '"y', WEBHOOK + "\\y", WEBHOOK + "\ny"],
    ids=["double-quote", "backslash", "line-break"],
)
def test_a_webhook_that_would_change_curls_config_does_not_run(
    repo: ThrowawayRepo, webhook: str
) -> None:
    result = run(repo, "scan", "PASS", SECURITY_SLACK_WEBHOOK_URL=webhook)
    assert result.returncode == 2
    assert (
        "notify: DID NOT RUN: SECURITY_SLACK_WEBHOOK_URL holds a double quote, a backslash or"
        " a line break" in result.stdout
    )
    assert "hooks.example.invalid" not in result.output
    assert not (repo.tmp / "payload.json").exists()


@pytest.mark.parametrize(
    ("env", "detail"),
    [({"CURL_EXIT": "7"}, "curl exit 7"), ({"CURL_STATUS": "410"}, "HTTP 410")],
    ids=["unreachable", "gone"],
)
def test_a_notice_that_is_not_delivered_fails(
    repo: ThrowawayRepo, env: dict[str, str], detail: str
) -> None:
    result = run(repo, "scan", "PASS", SECURITY_SLACK_WEBHOOK_URL=WEBHOOK, **env)
    assert result.returncode == 1
    assert "notify: FAIL: posting to the security channel failed" in result.stdout
    assert detail in result.stdout
    assert WEBHOOK not in result.output


@pytest.mark.parametrize(
    "args",
    [[], ["only-check"], ["a", "b", "c", "d"]],
    ids=["none", "one", "four"],
)
def test_wrong_arguments_do_not_run(repo: ThrowawayRepo, args: list[str]) -> None:
    result = run(repo, *args, SECURITY_SLACK_WEBHOOK_URL=WEBHOOK)
    assert result.returncode == 2
    assert "notify: DID NOT RUN: usage: notify.sh" in result.stdout


def test_a_file_that_cannot_be_read_does_not_run(repo: ThrowawayRepo) -> None:
    missing = str(repo.tmp / "missing.txt")
    result = run(repo, "scan", "PASS", missing, SECURITY_SLACK_WEBHOOK_URL=WEBHOOK)
    assert result.returncode == 2
    assert "cannot be read" in result.stdout
