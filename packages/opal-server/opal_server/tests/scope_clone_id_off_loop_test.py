"""The slow part of a clone id, a userpass password's PBKDF2 or an SSH key's
parse, is computed on threads, not on the event loop.

Every reader of the stored scopes (the sync pass, the policy route, a
purge, the gunicorn master's preload) computes their clone ids right
after reading them. The scope store computes, on threads, those this
process has not yet, as it returns the scopes;
GitPolicyFetcher.source_id then finds them cached. Run on the loop, 40
new userpass scopes held it for about 280 ms.
"""

import threading
from typing import Any, TYPE_CHECKING

import pytest
from opal_common.schemas.policy_source import (
    GitPolicyScopeSource,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.scope_repository import ScopeRepository

if TYPE_CHECKING:
    from pathlib import Path


class _Redis:
    """The two reads ScopeRepository makes of a RedisDB."""

    def __init__(self, scopes) -> None:
        self.values = {f"permit.io/Scope:{s.scope_id}": s.model_dump_json() for s in scopes}

    async def scan(self, pattern):
        for key, value in list(self.values.items()):
            yield key, value

    async def get(self, key):
        return self.values.get(key)


def _scope(i: int, auth) -> Scope:
    return Scope(
        scope_id=f"s{i}",
        policy=GitPolicyScopeSource(
            source_type="git",
            url=f"https://git.example.test/org/r{i}.git",
            branch="main",
            auth=auth,
        ),
    )


@pytest.fixture
def pbkdf2_threads(monkeypatch: pytest.MonkeyPatch):
    """The thread each PBKDF2 of a clone id runs on."""
    threads = []
    real = git_fetcher_module.hashlib.pbkdf2_hmac

    def _noting(*args: Any, **kwargs: Any):
        threads.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(git_fetcher_module.hashlib, "pbkdf2_hmac", _noting)
    git_fetcher_module._stretched_passwords.clear()
    yield threads
    git_fetcher_module._stretched_passwords.clear()


@pytest.mark.asyncio
async def test_a_pass_over_new_userpass_scopes_runs_no_pbkdf2_on_the_loop(
    pbkdf2_threads,
) -> None:
    scopes = [_scope(i, UserPassAuthData(username="u", password=f"p-{i}")) for i in range(40)]
    store = ScopeRepository(_Redis(scopes))
    loop_thread = threading.get_ident()

    listed = await store.all()
    ids = [GitPolicyFetcher.source_id(scope.policy) for scope in listed]

    assert len(set(ids)) == 40
    assert len(pbkdf2_threads) == 40
    assert loop_thread not in pbkdf2_threads


@pytest.mark.asyncio
async def test_a_scope_read_alone_is_computed_off_the_loop_and_once(pbkdf2_threads) -> None:
    scope = _scope(1, UserPassAuthData(username="u", password="p"))
    store = ScopeRepository(_Redis([scope]))
    loop_thread = threading.get_ident()

    first = await store.get("s1")
    GitPolicyFetcher.source_id(first.policy)
    await store.all()
    await store.get("s1")
    GitPolicyFetcher.source_id(first.policy)

    assert len(pbkdf2_threads) == 1
    assert loop_thread not in pbkdf2_threads


@pytest.mark.asyncio
async def test_an_ssh_key_is_parsed_off_the_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "k")],
        check=True,
    )
    key = (tmp_path / "k").read_text()
    threads = []
    real = git_fetcher_module._private_numbers

    def _noting(text):
        threads.append(threading.get_ident())
        return real(text)

    monkeypatch.setattr(git_fetcher_module, "_private_numbers", _noting)
    git_fetcher_module._ssh_key_fingerprints.clear()
    scope = _scope(1, SSHAuthData(username="git", private_key=key))
    scope.policy.url = "git@git.example.test:org/r1.git"
    store = ScopeRepository(_Redis([scope]))

    listed = await store.all()
    GitPolicyFetcher.source_id(listed[0].policy)

    assert len(threads) == 1
    assert threading.get_ident() not in threads
    git_fetcher_module._ssh_key_fingerprints.clear()


@pytest.mark.asyncio
async def test_with_the_setting_off_nothing_is_computed(
    pbkdf2_threads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", False)
    store = ScopeRepository(_Redis([_scope(1, UserPassAuthData(username="u", password="p"))]))

    await store.all()

    assert pbkdf2_threads == []
