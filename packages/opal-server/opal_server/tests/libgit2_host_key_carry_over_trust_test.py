"""The SSH host keys an earlier release's libgit2 fetch recorded carry over
only as that release took them, and only once they can be read.

0.10.0-rc.7 gave libgit2 the keys the server user's known_hosts lists for a
host when it lists any, and the keys it recorded for the host only otherwise.
A recorded key of a host that file now lists is not carried over: ssh would
take it beside the listed ones. A libgit2 record the server cannot read
fails the op as a problem of this server's, rather than letting the host be
trusted on first use, which would replace the key trusted then for good.
"""

import os
from pathlib import Path

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import host_key_record, ssh_host_port
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks


class _Recorder(PolicyFetcherCallbacks):
    def __init__(self) -> None:
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)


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


@pytest.fixture
def user_known_hosts(tmp_path, monkeypatch):
    """A home whose .ssh/known_hosts the test writes; git_cli reads it as the
    server user's (conftest turns that file off for every other test)."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        git_cli,
        "_user_known_hosts_path",
        lambda: os.path.expanduser("~/.ssh/known_hosts"),
    )
    return home / ".ssh" / "known_hosts"


class _Bed:
    """A source on the local sshd, and where its host's keys are recorded."""

    def __init__(self, sshd, make_origin, tmp_path: Path) -> None:
        origin = make_origin(tmp_path / "served" / "repo.git")
        self.sshd = sshd
        self.url = sshd.url(origin.path)
        self.base = tmp_path / "base"
        clones = GitPolicyFetcher.base_dir(self.base)
        self.libgit2_record = clones / ".libgit2-home" / ".ssh" / "recorded_known_hosts"
        self.record = host_key_record(clones, *ssh_host_port(self.url))
        self.name = f"[127.0.0.1]:{sshd.port}"

    def line(self, key_name: str) -> str:
        return f"{self.name} {self.sshd.public_key(key_name)}\n"

    def recorded_by_libgit2(self, *lines: str) -> None:
        self.libgit2_record.parent.mkdir(parents=True, exist_ok=True)
        self.libgit2_record.write_text("".join(lines))

    def fetcher(self) -> GitPolicyFetcher:
        source = GitPolicyScopeSource(
            source_type="git",
            url=self.url,
            branch="master",
            auth=SSHAuthData(username="deploy", private_key=self.sshd.client_key),
        )
        return GitPolicyFetcher(self.base, "s", source, callbacks=_Recorder())


@pytest.fixture
def bed(sshd, make_origin, tmp_path) -> _Bed:
    return _Bed(sshd, make_origin, tmp_path)


@pytest.mark.asyncio
async def test_a_host_the_user_s_known_hosts_lists_takes_no_libgit2_key(
    bed, failures, user_known_hosts
):
    """The host's key is the one libgit2 recorded, and not one the server
    user's known_hosts lists for it: refused, as without the libgit2 record."""
    user_known_hosts.write_text(bed.line("other_host_key"))
    bed.recorded_by_libgit2(bed.line("host_key"))
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []
    assert not bed.record.exists()


@pytest.mark.asyncio
async def test_a_libgit2_record_that_cannot_be_read_fails_the_op(bed, failures):
    """Not trusted on first use: that would record the key the host offers
    now, and the key libgit2 trusted would never be carried over again. The
    ERROR that reports the failure names the record it could not read."""
    bed.libgit2_record.mkdir(parents=True)
    fetcher = bed.fetcher()

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "local"}]
    assert fetcher.callbacks.updates == []
    assert not bed.record.exists()
    (error,) = [r["message"] for r in logs.deployed if r["level"].name == "ERROR"]
    assert f"cannot read {bed.libgit2_record}" in error
