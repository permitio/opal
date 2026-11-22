"""Libgit2 and the server user's ~/.ssh/known_hosts
(git_cli.trusted_known_hosts).

A host that file names must have a key it lists now, with libgit2 as with the
git command line: libgit2's known_hosts is made again before each op from the
host keys recorded on first use (libgit2_host_key_record) and the file as it
is then. Its keys are never copied into the record, so a change to the file
(a host key rotated, or one taken out) applies at the next op. The file is
read as ssh reads it: hashed names, patterns and negations, and @revoked keys;
@cert-authority lines are not used.
"""

import base64
import hashlib
import hmac
import os
from pathlib import Path

import pytest
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    PolicyFetcherCallbacks,
    libgit2_host_key_record,
    libgit2_known_hosts,
    prepare_libgit2_ssh,
)

_A_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)
_B_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGVxhSjzkcPkkFEYV8nnuDSa1Ymd0NKcHyrAqbkCkPq8"
)


class _Recorder(PolicyFetcherCallbacks):
    def __init__(self) -> None:
        self.updates = []

    async def on_update(self, old_head, head):
        self.updates.append((old_head, head))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    import pygit2

    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    home = pygit2.settings.homedir
    yield
    pygit2.settings.homedir = home


@pytest.fixture
def trusted(tmp_path, monkeypatch):
    """The server user's known_hosts, which the test writes."""
    path = tmp_path / "home" / ".ssh" / "known_hosts"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(git_cli, "_user_known_hosts_path", lambda: str(path))
    return path


@pytest.fixture
def keyscan(tmp_path, monkeypatch):
    """An ssh-keyscan first on PATH that prints ``<host> _B_KEY`` for the host
    it is asked for and notes each run."""
    calls = tmp_path / "keyscan.calls"
    shims = tmp_path / "keyscan-bin"
    shims.mkdir()
    (shims / "ssh-keyscan").write_text(
        f'#!/bin/sh\necho "$@" >> "{calls}"\n'
        "eval host=\\${$#}\n"
        'if [ "$4" = 22 ]; then name="$host"; else name="[$host]:$4"; fi\n'
        f'echo "$name {_B_KEY}"\n'
    )
    (shims / "ssh-keyscan").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")

    def _runs():
        return calls.read_text().splitlines() if calls.exists() else []

    return _runs


@pytest.fixture
def emitted(monkeypatch):
    calls = []
    monkeypatch.setattr(
        metrics, "increment", lambda m, tags=None: calls.append((m, tags))
    )
    return calls


@pytest.fixture
def errors():
    lines = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="ERROR")
    yield lines
    logger.remove(sink)


def _failures(emitted):
    return [t for m, t in emitted if m == "opal_server.scopes.git_op_failures"]


def _hashed(name: str) -> str:
    salt = os.urandom(20)
    digest = hmac.new(salt, name.encode(), hashlib.sha1).digest()
    return f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"


def _hashed_with(name: str, junk: str, where: str) -> str:
    """A hashed host field for ``name`` with ``junk`` put inside its salt or its
    hash: base64 a strict reader refuses, which one that skips what is not
    base64 would read as the right salt and hash."""
    salt = os.urandom(20)
    digest = hmac.new(salt, name.encode(), hashlib.sha1).digest()
    parts = [base64.b64encode(salt).decode(), base64.b64encode(digest).decode()]
    at = 0 if where == "salt" else 1
    parts[at] = parts[at][:4] + junk + parts[at][4:]
    return f"|1|{parts[0]}|{parts[1]}"


def _text(path) -> str:
    return path.read_text() if path.exists() else ""


# --- what libgit2 reads, made before each op -------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        f"github.example {_A_KEY}",
        f"other.example,GitHub.Example {_A_KEY}",
        f"*.example,!gitlab.example {_A_KEY}",
        f"github.exampl? {_A_KEY}",
        f"{_hashed('github.example')} {_A_KEY}",
    ],
    ids=["name", "list", "pattern", "question-mark", "hashed"],
)
def test_a_host_the_file_names_is_given_its_keys_and_not_recorded(
    line, trusted, keyscan, tmp_path
):
    trusted.write_text(f"# comment\n{line}\n")
    clones = tmp_path / "git_sources"

    assert prepare_libgit2_ssh(clones, "git@github.example:org/r.git") is None

    assert keyscan() == []
    assert _text(libgit2_known_hosts(clones)) == f"github.example {_A_KEY}\n"
    assert _text(libgit2_host_key_record(clones)) == ""


@pytest.mark.parametrize(
    "line",
    [
        f"gitlab.example {_A_KEY}",
        f"*.example,!github.example {_A_KEY}",
        f"{_hashed('gitlab.example')} {_A_KEY}",
        f"[github.example]:2222 {_A_KEY}",
        f"@cert-authority github.example {_A_KEY}",
        f"{_hashed_with('github.example', '!', 'salt')} {_A_KEY}",
        f"{_hashed_with('github.example', '!', 'hash')} {_A_KEY}",
        f"{_hashed_with('github.example', '\u00e9', 'salt')} {_A_KEY}",
    ],
    ids=[
        "other-host",
        "negated",
        "hashed-other",
        "other-port",
        "cert-authority",
        "hashed-salt-not-base64",
        "hashed-hash-not-base64",
        "hashed-salt-not-ascii",
    ],
)
def test_a_host_the_file_does_not_name_is_trusted_on_first_use(
    line, trusted, keyscan, tmp_path
):
    trusted.write_text(f"{line}\n")
    clones = tmp_path / "git_sources"

    assert prepare_libgit2_ssh(clones, "git@github.example:org/r.git") == (
        "github.example"
    )

    assert len(keyscan()) == 1
    assert _text(libgit2_host_key_record(clones)) == f"github.example {_B_KEY}\n"
    assert _text(libgit2_known_hosts(clones)) == f"github.example {_B_KEY}\n"


def test_a_change_to_the_file_applies_at_the_next_op(trusted, keyscan, tmp_path):
    """A rotated key replaces the old one, with nothing to reset by hand; a
    host the file stops naming falls back to what was recorded for it, which is
    nothing here, so it is scanned."""
    clones = tmp_path / "git_sources"
    url = "git@github.example:org/r.git"
    trusted.write_text(f"github.example {_A_KEY}\n")
    prepare_libgit2_ssh(clones, url)

    trusted.write_text(f"github.example {_B_KEY}\n")
    prepare_libgit2_ssh(clones, url)
    assert _text(libgit2_known_hosts(clones)) == f"github.example {_B_KEY}\n"

    trusted.write_text("")
    prepare_libgit2_ssh(clones, url)
    assert len(keyscan()) == 1
    assert _text(libgit2_known_hosts(clones)) == f"github.example {_B_KEY}\n"


def test_the_file_wins_over_a_key_recorded_before_it_named_the_host(
    trusted, keyscan, tmp_path
):
    clones = tmp_path / "git_sources"
    url = "git@github.example:org/r.git"
    prepare_libgit2_ssh(clones, url)
    trusted.write_text(f"github.example {_A_KEY}\n")

    prepare_libgit2_ssh(clones, url)

    assert _text(libgit2_known_hosts(clones)) == f"github.example {_A_KEY}\n"
    assert _text(libgit2_host_key_record(clones)) == f"github.example {_B_KEY}\n"


@pytest.mark.parametrize("named_too", [True, False])
def test_a_key_the_file_revokes_is_never_given(named_too, trusted, keyscan, tmp_path):
    """Whether the file lists the host's key besides, or the host is trusted on
    first use and the revoked key is the one recorded."""
    clones = tmp_path / "git_sources"
    url = "git@github.example:org/r.git"
    listed = f"github.example {_A_KEY}\n" if named_too else ""
    trusted.write_text(f"@revoked * {_B_KEY}\n{listed}")

    prepare_libgit2_ssh(clones, url)

    known = _text(libgit2_known_hosts(clones))
    assert _B_KEY not in known
    assert known == (f"github.example {_A_KEY}\n" if named_too else "")


@pytest.mark.parametrize(
    "field, given",
    [
        (_hashed("github.example"), _B_KEY),
        (_hashed_with("github.example", "!", "salt"), _A_KEY),
        (_hashed_with("github.example", "!", "hash"), _A_KEY),
    ],
    ids=["hashed", "salt-not-base64", "hash-not-base64"],
)
def test_a_revoked_line_whose_hashed_name_cannot_be_read_revokes_nothing(
    field, given, trusted, keyscan, tmp_path
):
    """A @revoked line names the hosts its field names, a hashed one as ssh
    reads it: with the field right the listed key is revoked, so the host is
    scanned and given the key recorded; with its salt or hash no base64, it
    names no host and the listed key is given.

    Mutation: reading such a field as naming the host revokes the key, and
    fails here.
    """
    clones = tmp_path / "git_sources"
    trusted.write_text(f"@revoked {field} {_A_KEY}\ngithub.example {_A_KEY}\n")

    prepare_libgit2_ssh(clones, "git@github.example:org/r.git")

    assert _text(libgit2_known_hosts(clones)) == f"github.example {given}\n"
    assert len(keyscan()) == (1 if given == _B_KEY else 0)


def test_every_host_prepared_keeps_its_keys(trusted, keyscan, tmp_path):
    """One file for every op: an op on one host keeps the lines another op,
    of this process or another, needs."""
    clones = tmp_path / "git_sources"
    trusted.write_text(f"github.example {_A_KEY}\n")
    prepare_libgit2_ssh(clones, "git@github.example:org/r.git")
    prepare_libgit2_ssh(clones, "ssh://git@gitlab.example:2222/org/r.git")

    assert _text(libgit2_known_hosts(clones)) == (
        f"github.example {_A_KEY}\n[gitlab.example]:2222 {_B_KEY}\n"
    )


def test_a_record_line_naming_more_than_one_host_is_not_given(
    trusted, keyscan, tmp_path
):
    """Only lines naming one host are recorded; one an earlier build wrote for
    a list of hosts is left out of what libgit2 reads."""
    clones = tmp_path / "git_sources"
    record = libgit2_host_key_record(clones)
    record.parent.mkdir(parents=True)
    record.write_text(f"a.example,github.example {_A_KEY}\n")

    prepare_libgit2_ssh(clones, "git@github.example:org/r.git")

    assert _text(libgit2_known_hosts(clones)) == f"github.example {_B_KEY}\n"


# --- with a real sshd --------------------------------------------------------------


def _source(sshd, origin) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=sshd.url(origin.path),
        branch="master",
        auth=SSHAuthData(username="git", private_key=sshd.client_key),
    )


def _base() -> Path:
    return Path(opal_server_config.BASE_DIR)


async def _sync(source):
    fetcher = GitPolicyFetcher(_base(), "scope-1", source, callbacks=_Recorder())
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    return fetcher


@pytest.mark.fetch_backend("both")
@pytest.mark.asyncio
async def test_a_rotated_host_key_is_followed_by_both_backends(
    fetch_backend, sshd, make_origin, tmp_path, trusted, emitted, errors
):
    """The file lists the host's key: synced.

    It then lists another key only (the host's key was taken out):
    refused, naming the file. It then lists the host's key again:
    synced, with nothing reset by hand.
    """
    name = f"[127.0.0.1]:{sshd.port}"
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    trusted.write_text(f"{name} {sshd.public_key('host_key')}\n")
    await _sync(source)
    assert _failures(emitted) == []

    trusted.write_text(f"{name} {sshd.public_key('other_host_key')}\n")
    origin.commit("master")
    refused = await _sync(source)
    assert _failures(emitted) == [{"op": "fetch", "reason": "host_key"}]
    assert refused.callbacks.updates == []
    refusals = [e for e in errors if "SSH key was refused" in e]
    assert len(refusals) == 1 and str(trusted) in refusals[0], refusals

    trusted.write_text(f"{name} {sshd.public_key('host_key')}\n")
    GitPolicyFetcher.source_backoff.clear()
    head = origin.commit("master")
    synced = await _sync(source)
    assert _failures(emitted) == [{"op": "fetch", "reason": "host_key"}]
    assert synced.callbacks.updates[-1][1] == head
    if fetch_backend == "libgit2":
        assert name not in _text(
            libgit2_host_key_record(GitPolicyFetcher.base_dir(_base()))
        )


@pytest.mark.fetch_backend("libgit2")
@pytest.mark.asyncio
async def test_libgit2_refuses_a_recorded_key_the_file_revokes(
    sshd, make_origin, tmp_path, trusted, emitted, errors
):
    name = f"[127.0.0.1]:{sshd.port}"
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    await _sync(source)
    record = libgit2_host_key_record(GitPolicyFetcher.base_dir(_base()))
    assert sshd.public_key("host_key") in record.read_text()

    trusted.write_text(f"@revoked {name} {sshd.public_key('host_key')}\n")
    origin.commit("master")
    await _sync(source)

    assert _failures(emitted) == [{"op": "fetch", "reason": "host_key"}]
    refusals = [e for e in errors if "SSH key was refused" in e]
    assert len(refusals) == 1, refusals
    assert str(record) in refusals[0] and str(trusted) in refusals[0], refusals
