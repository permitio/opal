"""SCOPES_GIT_MAX_CLONE_BYTES: a scope clone may not grow past it.

Off (0) by default. With it set, libgit2 stops a clone or fetch whose
download passes it; with either backend, a clone that is past it once a
clone or fetch ends (the git command line can be stopped only then) is
removed. Either way the op counts as failed with reason too_large, the
source is backed off, and an ERROR names the setting.
"""

import os
from pathlib import Path

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

pytestmark = pytest.mark.fetch_backend("both")


class _Updates(PolicyFetcherCallbacks):
    def __init__(self):
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60.0)


@pytest.fixture
def failures(monkeypatch):
    counted = []
    increment = metrics.increment

    def _increment(metric, tags=None):
        if metric == "opal_server.scopes.git_op_failures":
            counted.append(tags)
        return increment(metric, tags=tags)

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


def _fetcher(url: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData()
    )
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), "scope-1", source, callbacks=_Updates()
    )


def _errors(logs):
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


def test_the_limit_is_off_by_default():
    entry = opal_server_config.entries["SCOPES_GIT_MAX_CLONE_BYTES"]

    assert entry.default == 0


@pytest.mark.asyncio
async def test_a_clone_past_the_limit_is_not_kept(
    fetch_backend, git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    origin.commit("master", {"big.bin": os.urandom(4 * 1024 * 1024)})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 1024 * 1024)
    fetcher = _fetcher(git_http.url("repo.git"))

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "too_large"}]
    assert not fetcher._repo_path.exists()
    assert fetcher.callbacks.updates == []
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_fetch_past_the_limit_is_not_served(
    fetch_backend, git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 1024 * 1024)
    fetcher = _fetcher(git_http.url("repo.git"))
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    first = list(fetcher.callbacks.updates)
    assert failures == [] and first
    origin.commit("master", {"big.bin": os.urandom(4 * 1024 * 1024)})

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "fetch", "reason": "too_large"}]
    assert fetcher.callbacks.updates == first
    assert fetcher._backoff_entry() is not None
    assert any("OPAL_SCOPES_GIT_MAX_CLONE_BYTES" in e for e in _errors(logs))


@pytest.mark.asyncio
async def test_a_clone_within_the_limit_is_served(
    fetch_backend, git_http, make_origin, monkeypatch, failures
):
    origin = make_origin(git_http.root / "repo.git")
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_MAX_CLONE_BYTES", 64 * 1024 * 1024
    )
    fetcher = _fetcher(git_http.url("repo.git"))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    head = origin.commit("master")
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert fetcher.callbacks.updates[-1][1] == head
