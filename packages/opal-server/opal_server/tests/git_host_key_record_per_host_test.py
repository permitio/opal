"""The git command line records SSH host keys per host and port, not per clone.

A source whose credentials change (a rotated token or key) gets a new
clone: the host it fetches from keeps the key recorded for it, so the
new clone's first op checks that key instead of trusting the host on
first use again.
"""

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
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


def test_one_record_per_host_and_port_whatever_the_case(tmp_path):
    clones = tmp_path / "git_sources"
    record = host_key_record(clones, "GitHub.com", 22)

    assert record == host_key_record(clones, "github.com", 22)
    assert record != host_key_record(clones, "github.com", 2222)
    assert record != host_key_record(clones, "gitlab.com", 22)
    assert record.parent == clones and record.name.startswith(".host-")
    assert record.name.endswith(".known_hosts")


@pytest.mark.parametrize(
    "url, host_port",
    [
        ("ssh://git@GitHub.com/org/r.git", ("GitHub.com", 22)),
        ("ssh://git@github.com:2222/org/r.git", ("github.com", 2222)),
        ("git@github.com:org/r.git", ("github.com", 22)),
        ("git@[2001:db8::1]:org/r.git", ("2001:db8::1", 22)),
        ("https://github.com/org/r.git", None),
    ],
)
def test_the_host_and_port_of_an_ssh_url(url, host_port):
    assert ssh_host_port(url) == host_port


@pytest.mark.fetch_backend("cli")
@pytest.mark.asyncio
async def test_a_new_clone_of_a_source_on_a_known_host_checks_its_recorded_key(
    sshd, make_origin, tmp_path, monkeypatch
):
    """The source's credentials change, so it is cloned again: that clone's
    first op checks the key recorded for the host (here another key, as if the
    host's key had changed since), and is refused."""
    failures = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda m, tags=None: (
            failures.append(tags) if m == "opal_server.scopes.git_op_failures" else None
        ),
    )
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = sshd.url(origin.path)
    before = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=SSHAuthData(username="deploy-1", private_key=sshd.client_key),
    )
    after = before.model_copy(
        update={"auth": SSHAuthData(username="deploy-2", private_key=sshd.client_key)}
    )
    base = tmp_path / "base"
    assert GitPolicyFetcher.source_id(before) != GitPolicyFetcher.source_id(after)
    await GitPolicyFetcher(
        base, "s", before, callbacks=_Recorder()
    ).fetch_and_notify_on_changes(force_fetch=True)
    assert failures == []
    record = host_key_record(GitPolicyFetcher.base_dir(base), *ssh_host_port(url))
    assert sshd.public_key("host_key") in record.read_text()
    record.write_text(f"[127.0.0.1]:{sshd.port} {sshd.public_key('other_host_key')}\n")

    fetcher = GitPolicyFetcher(base, "s", after, callbacks=_Recorder())
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert failures == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []
