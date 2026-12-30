"""Why a scope repository cannot be fetched, and whether a later try may work."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from opal_common.tests.log_capture import capture_records, starting_with
from opal_server import source_trouble
from opal_server.git_cli import (
    CloneTooLargeError,
    GitCliError,
    GitCliHostKeyError,
    GitCliLocalError,
    GitCliRefusedSourceError,
    GitCliTimeoutError,
)
from opal_server.git_fetcher import GitPolicyFetcher, trouble_kind
from opal_server.source_trouble import TroubleKind
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import git_scope
from opal_server.tests.scope_leader import GitHost


@pytest.fixture(autouse=True)
def _clean_fetcher_state() -> Iterator[None]:
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (GitCliTimeoutError("git fetch exceeded 60s"), TroubleKind.UNREACHABLE),
        (GitCliError(128, "fatal: the remote end hung up unexpectedly"), TroubleKind.UNREACHABLE),
        (GitCliError(128, "The requested URL returned error: 503"), TroubleKind.UNREACHABLE),
        (GitCliError(128, "Permission denied (publickey)"), TroubleKind.NO_ACCESS),
        (GitCliError(128, "ERROR: Repository not found."), TroubleKind.NO_ACCESS),
        (GitCliError(128, "The requested URL returned error: 403"), TroubleKind.NO_ACCESS),
        (GitCliHostKeyError(128, "Host key verification failed."), TroubleKind.NO_ACCESS),
        (GitCliRefusedSourceError(128, "refused"), TroubleKind.NO_ACCESS),
        (CloneTooLargeError("the clone is past its limit"), TroubleKind.NO_ACCESS),
    ],
    ids=str,
)
def test_what_a_failed_fetch_says_of_the_next_one(error: Exception, kind: TroubleKind) -> None:
    assert trouble_kind(error) is kind


def test_a_trouble_lasts_from_its_first_failure_to_the_next_success() -> None:
    source_trouble.note_failure("a", TroubleKind.UNREACHABLE)
    since = source_trouble.troubles["a"].since
    source_trouble.note_failure("a", TroubleKind.NO_ACCESS)

    trouble = source_trouble.troubles["a"]
    assert (trouble.since, trouble.failures) == (since, 2)
    assert source_trouble.kind_of("a") is TroubleKind.NO_ACCESS

    source_trouble.clear("a")
    source_trouble.clear("a")
    assert source_trouble.kind_of("a") is None


def test_a_required_repository_fails_from_its_second_failed_fetch_in_a_row() -> None:
    """One failure may be a hiccup, and nobody waits for a repository that is not required."""
    for source_id, required in (("a", True), ("b", False)):
        source_trouble.note_failure(source_id, TroubleKind.UNREACHABLE, required=required)
    assert source_trouble.required_failing() == {}
    for source_id, required in (("a", True), ("b", False)):
        source_trouble.note_failure(source_id, TroubleKind.NO_ACCESS, required=required)
    assert source_trouble.required_failing() == {"a": source_trouble.troubles["a"].since}

    source_trouble.clear("a")
    assert source_trouble.required_failing() == {}


@pytest.mark.asyncio
async def test_a_name_that_could_not_be_looked_up_is_trouble_without_a_backoff(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tried again by nobody's request, it is logged at ERROR once and not at every try."""
    host = GitHost(monkeypatch)
    source = git_scope("s", git_origin.url, "master").policy

    async def sync(*, counts_in_backoff: bool) -> GitPolicyFetcher:
        fetcher = GitPolicyFetcher(tmp_path, "s", source, counts_in_backoff=counts_in_backoff)
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
        return fetcher

    assert (await sync(counts_in_backoff=True)).trouble is None
    source_id = GitPolicyFetcher.source_id(source)
    host.fails = GitCliLocalError(128, "fatal: no address for git.example.com")
    with capture_records() as logs:
        for asked_for in (True, False, False, True):
            fetcher = await sync(counts_in_backoff=asked_for)
            assert fetcher.trouble is TroubleKind.UNREACHABLE

    assert source_trouble.troubles[source_id].failures == 4
    assert source_id not in GitPolicyFetcher.source_backoff
    lines = starting_with(logs.emitted, "Could not fetch ")
    assert [line["level"].name for line in lines] == ["ERROR", "DEBUG", "DEBUG", "ERROR"]

    host.fails = None
    assert (await sync(counts_in_backoff=False)).trouble is None
    assert source_trouble.troubles == {}
