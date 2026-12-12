"""SSH host keys an earlier release's libgit2 fetch recorded carry over.

Release 0.10.0-rc.7 fetched some scope sources with libgit2 (POLICY_REPO_URL's,
those on an address or on a host SCOPES_GIT_ALLOWED_HOSTS lists, and every
source with SCOPES_GIT_ALLOW_LOCAL_ADDRESSES on), and recorded the SSH host
keys it trusted on first use in one file of the clones' directory:
``.libgit2-home/.ssh/recorded_known_hosts``. The git command line keeps a
record per host and port (host_key_record). Before the first op on a host
that has no record of its own, that host's lines of the libgit2 record are
copied into it: the key trusted then is still the only one taken, and a
host that offers another is refused rather than trusted on first use again.
"""

from pathlib import Path

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_common.tests.log_capture import capture_records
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

    def line(self, key_name: str, name: str = "") -> str:
        return f"{name or self.name} {self.sshd.public_key(key_name)}\n"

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
async def test_a_host_that_offers_another_key_than_libgit2_recorded_is_refused(
    bed, failures
):
    bed.recorded_by_libgit2(bed.line("other_host_key"))
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []
    assert bed.record.read_text() == bed.line("other_host_key")


@pytest.mark.asyncio
async def test_the_key_libgit2_recorded_lets_the_host_in(bed, failures):
    bed.recorded_by_libgit2(bed.line("host_key"))
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert fetcher.callbacks.updates
    assert bed.record.read_text() == bed.line("host_key")


@pytest.mark.asyncio
async def test_only_the_host_s_own_lines_are_carried_over(bed, failures):
    """Another port of the same address, and another host, keep to the
    libgit2 record."""
    bed.recorded_by_libgit2(
        bed.line("other_host_key", name="[127.0.0.1]:1"),
        bed.line("other_host_key", name="git.example.test"),
        bed.line("host_key"),
    )
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert bed.record.read_text() == bed.line("host_key")


@pytest.mark.asyncio
async def test_a_host_with_a_record_of_its_own_keeps_it(bed, failures):
    """The git command line's record of the host is the one checked: the
    libgit2 record adds nothing to it."""
    bed.record.parent.mkdir(parents=True, exist_ok=True)
    bed.record.write_text(bed.line("host_key"))
    bed.recorded_by_libgit2(bed.line("other_host_key"))
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert bed.record.read_text() == bed.line("host_key")


@pytest.mark.asyncio
async def test_with_no_libgit2_record_the_host_is_trusted_on_first_use(bed, failures):
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert bed.sshd.public_key("host_key") in bed.record.read_text()


@pytest.mark.asyncio
async def test_a_libgit2_record_that_cannot_be_read_is_logged(bed, failures):
    """The op goes on, its host trusted on first use as with no such record,
    and a WARNING names the file."""
    bed.libgit2_record.mkdir(parents=True)
    fetcher = bed.fetcher()

    with capture_records() as logs:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert bed.sshd.public_key("host_key") in bed.record.read_text()
    assert [
        r["message"]
        for r in logs.deployed
        if r["level"].name == "WARNING" and str(bed.libgit2_record) in r["message"]
    ]


@pytest.mark.asyncio
async def test_a_set_known_hosts_file_is_the_only_one_read(
    bed, failures, monkeypatch, tmp_path
):
    """With SCOPES_GIT_SSH_KNOWN_HOSTS set, neither record is read or
    written."""
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(bed.line("host_key"))
    monkeypatch.setattr(
        opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(known_hosts)
    )
    bed.recorded_by_libgit2(bed.line("other_host_key"))
    fetcher = bed.fetcher()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == []
    assert not bed.record.exists()
