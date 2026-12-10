"""Scope sources are fetched with git only: OPAL_SCOPES_GIT_FETCH_WITH_CLI
and OPAL_SCOPES_REPO_CLONES_SHARDS are no longer read.

A scopes server whose environment still sets the first to a false value, or
the second above 1, says so in one WARNING at start, once per process, and
fetches with git, one clone per repository, all the same.
"""

import os
from pathlib import Path
from typing import Callable, List

import pytest
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import validate_git_cli_settings
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

_FETCH_WITH_CLI = "OPAL_SCOPES_GIT_FETCH_WITH_CLI"
_SHARDS = "OPAL_SCOPES_REPO_CLONES_SHARDS"


@pytest.fixture(autouse=True)
def _scopes_server(monkeypatch):
    """Scopes on, fresh fetcher state, neither variable set, and no process
    that has given the WARNING yet."""
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.delenv(_FETCH_WITH_CLI, raising=False)
    monkeypatch.delenv(_SHARDS, raising=False)
    monkeypatch.setattr(git_cli, "_removed_settings_warned_pids", set())
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


@pytest.fixture
def warnings() -> Callable[[], List[str]]:
    records: List[str] = []
    sink = logger.add(
        lambda m: records.append(m.record["message"]),
        level="WARNING",
        filter=lambda r: r["level"].name == "WARNING",
    )
    yield lambda: list(records)
    logger.remove(sink)


def _start_with_the_environment(monkeypatch) -> None:
    """What a server started now reads: every setting the environment sets,
    read as a fresh config reads it, then the start-up check of the scope git
    settings, run twice (the pre-fork preload and the worker of one
    process)."""
    fresh = OpalServerConfig(prefix="OPAL_")
    for name, entry in fresh.entries.items():
        if f"OPAL_{entry.key}" in os.environ:
            monkeypatch.setattr(opal_server_config, name, getattr(fresh, name))
    validate_git_cli_settings()
    validate_git_cli_settings()


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData(auth_type="none")
    )


def _named(lines: List[str], variable: str) -> List[str]:
    return [line for line in lines if variable in line]


@pytest.mark.parametrize("value", ["false", "0", "No", " off "])
@pytest.mark.asyncio
async def test_a_false_fetch_with_cli_is_named_once_and_a_sync_runs_git(
    value, monkeypatch, warnings, git_origin, tmp_path
):
    monkeypatch.setenv(_FETCH_WITH_CLI, value)

    _start_with_the_environment(monkeypatch)
    source = _source(git_origin.url)
    fetcher = GitPolicyFetcher(
        tmp_path, "scope-1", source, callbacks=PolicyFetcherCallbacks()
    )
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    clone = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    # git clones with no checkout; a libgit2 clone checks the branch out.
    assert sorted(os.listdir(clone)) == [".git"]
    assert fetcher.has_branch_ref()
    [line] = _named(warnings(), _FETCH_WITH_CLI)
    assert "no longer read" in line
    assert "fetched with git" in line
    assert _SHARDS not in line


@pytest.mark.parametrize("shards", ["2", "3", " 16 "])
def test_shards_above_1_are_named_in_the_same_one_warning(
    shards, monkeypatch, warnings
):
    monkeypatch.setenv(_FETCH_WITH_CLI, "false")
    monkeypatch.setenv(_SHARDS, shards)

    _start_with_the_environment(monkeypatch)

    [line] = [w for w in warnings() if "no longer read" in w]
    assert _FETCH_WITH_CLI in line
    assert f"{_SHARDS}={shards.strip()}" in line
    assert "one clone per repository" in line


def test_shards_above_1_alone_are_named(monkeypatch, warnings):
    monkeypatch.setenv(_SHARDS, "3")

    _start_with_the_environment(monkeypatch)

    [line] = [w for w in warnings() if "no longer read" in w]
    assert f"{_SHARDS}=3" in line
    assert _FETCH_WITH_CLI not in line


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {_FETCH_WITH_CLI: "true"},
        {_FETCH_WITH_CLI: "maybe"},
        {_SHARDS: "1"},
        {_SHARDS: "0"},
        {_SHARDS: "three"},
        {_FETCH_WITH_CLI: "true", _SHARDS: "1"},
    ],
    ids=[
        "unset",
        "true",
        "not-a-boolean",
        "1-shard",
        "0-shards",
        "not-a-number",
        "both-noops",
    ],
)
def test_what_changes_nothing_is_not_warned_about(environment, monkeypatch, warnings):
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)

    _start_with_the_environment(monkeypatch)

    assert not _named(warnings(), _FETCH_WITH_CLI)
    assert not _named(warnings(), _SHARDS)


def test_a_server_without_scopes_says_nothing(monkeypatch, warnings):
    monkeypatch.setenv(_FETCH_WITH_CLI, "false")
    monkeypatch.setenv(_SHARDS, "3")
    monkeypatch.setattr(opal_server_config, "SCOPES", False)

    _start_with_the_environment(monkeypatch)

    assert not [w for w in warnings() if "no longer read" in w]


def test_the_settings_are_gone_from_the_config():
    config = OpalServerConfig(prefix="OPAL_UNSET_FOR_DEFAULTS_")

    assert "SCOPES_GIT_FETCH_WITH_CLI" not in config.entries
    assert "SCOPES_REPO_CLONES_SHARDS" not in config.entries


def test_every_branch_of_a_url_maps_to_its_one_clone():
    ids = {
        GitPolicyFetcher.source_id(
            GitPolicyScopeSource(
                source_type="git",
                url="https://h.example/r.git",
                branch=f"b{i}",
                auth=NoAuthData(auth_type="none"),
            )
        )
        for i in range(64)
    }

    assert len(ids) == 1
    assert Path(ids.pop()).name.endswith("-0")
    assert GitPolicyFetcher.repo_source_ids("https://h.example/r.git") == [
        f"{GitPolicyFetcher.repo_hash('https://h.example/r.git')}-0"
    ]
