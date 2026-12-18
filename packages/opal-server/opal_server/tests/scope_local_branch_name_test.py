"""Each scope keeps the head it was last given in a branch of its own in the
clone: refs/heads/scopes/<scope id>, or, for a scope id that cannot be in a
ref name, refs/heads/scopes-hex/<the id's hex>. The two forms never name the
same branch, so no scope reads another's last head (scope ``a~b`` and scope
``617e62``, the hex of ``a~b``, shared ``scopes/617e62``).
"""

from pathlib import Path

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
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
    monkeypatch.setattr(opal_server_config, "SCOPES_REPO_CLONES_SHARDS", 1)


def _fetcher(origin, scope_id: str, branch: str) -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=origin.url, branch=branch, auth=NoAuthData()
    )
    return GitPolicyFetcher(
        Path(opal_server_config.BASE_DIR), scope_id, source, callbacks=_Updates()
    )


@pytest.mark.parametrize(
    "scope_id, name",
    [
        ("acme", "scopes/acme"),
        ("a~b", "scopes-hex/617e62"),
        ("617e62", "scopes/617e62"),
        ("x..y", "scopes-hex/782e2e79"),
    ],
)
def test_a_scope_s_branch_name(scope_id, name, git_origin):
    assert _fetcher(git_origin, scope_id, "dev").local_branch_name == name


@pytest.mark.asyncio
async def test_a_scope_whose_id_is_another_s_hex_keeps_its_own_head(git_origin):
    plain = _fetcher(git_origin, "617e62", "feature/x")
    odd = _fetcher(git_origin, "a~b", "dev")
    base = str(git_origin.repo.references["refs/heads/feature/x"].target)
    dev = str(git_origin.repo.references["refs/heads/dev"].target)

    for _ in range(2):
        await plain.fetch_and_notify_on_changes(force_fetch=True)
        await odd.fetch_and_notify_on_changes(force_fetch=True)

    assert plain.callbacks.updates == [(None, base), (base, base)]
    assert odd.callbacks.updates == [(None, dev), (dev, dev)]
