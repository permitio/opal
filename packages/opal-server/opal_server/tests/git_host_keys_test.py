"""SSH host keys of scope sources: trusted on first use, or checked against a known_hosts file.

They are trusted on first use by default, or checked against
SCOPES_GIT_SSH_KNOWN_HOSTS when it is set.

The first SSH fetch or clone records the host's key, in one file per host and
port beside the clones; a later op refuses a different key, counted with
reason host_key, backed off and logged with the file to reset. Every test
that syncs runs against a local sshd, and skips without one.
"""

import asyncio
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, SSHAuthData
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    host_key_record,
    ssh_host_port,
    validate_git_cli_settings,
)
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.git_clone import RecordedUpdates as _Recorder
from opal_server.tests.git_clone import fresh_fetcher_state
from opal_server.tests.git_clone import git_op_failures as _failures

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from loguru import Message, Record
    from opal_server.tests.conftest import GitHttpServer, GitOrigin, Sshd

type _LogLines = Callable[[str], list[str]]

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fresh fetcher state, scopes on, and host keys trusted on first use."""
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)


@pytest.fixture
def log_lines() -> Iterator[_LogLines]:
    records: list[Record] = []

    def _sink(message: Message) -> None:
        records.append(message.record)

    sink = logger.add(_sink, level="DEBUG")

    def _lines(level: str) -> list[str]:
        return [r["message"] for r in records if r["level"].name == level]

    yield _lines
    logger.remove(sink)


def _source(sshd: Sshd, origin: GitOrigin) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git",
        url=sshd.url(origin.path),
        branch="master",
        auth=SSHAuthData(username="git", private_key=sshd.client_key),
    )


def _base() -> Path:
    return Path(opal_server_config.BASE_DIR)


def _record(source: GitPolicyScopeSource) -> Path:
    """Where the host keys ``source``'s ops check are recorded."""
    clone = GitPolicyFetcher.repo_clone_path(_base(), source)
    host_port = ssh_host_port(source.url)
    assert host_port is not None, source.url
    return host_key_record(clone.parent, *host_port)


def _name(sshd: Sshd) -> str:
    return f"[127.0.0.1]:{sshd.port}"


async def _sync(source: GitPolicyScopeSource, scope_id: str = "scope-1") -> GitPolicyFetcher:
    fetcher = GitPolicyFetcher(_base(), scope_id, source, callbacks=_Recorder())
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    return fetcher


def _key_of(record: Path, sshd: Sshd) -> set[str]:
    """The key types and keys ``record`` holds for the sshd."""
    found: set[str] = set()
    for line in record.read_text().splitlines():
        names, key_type, key = line.split()[:3]
        if _name(sshd) in names.split(","):
            found.add(f"{key_type} {key}")
    return found


@pytest.mark.asyncio
async def test_the_first_op_records_the_host_key_and_later_ones_pass(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    log_lines: _LogLines,
) -> None:
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)

    first = await _sync(source)
    head = origin.commit("master")
    second = await _sync(source)

    assert _failures(emitted) == []
    assert first.callbacks.updates
    assert second.callbacks.updates[-1][1] == head
    record = _record(source)
    assert sshd.public_key("host_key") in _key_of(record, sshd)
    recorded = [m for m in log_lines("INFO") if "Recorded the SSH host key" in m]
    assert recorded == [
        (
            f"Recorded the SSH host key of {_name(sshd)} for "
            f"{GitPolicyFetcher.source_id(source)} in {record}"
        )
    ]


@pytest.mark.parametrize("op", ["clone", "fetch"])
@pytest.mark.asyncio
async def test_a_changed_host_key_is_refused_and_backed_off(
    *,
    op: str,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    log_lines: _LogLines,
) -> None:
    """The record holds another key for the host: the host changed its key since it was recorded.

    The op is refused, with reason host_key, the source is backed off, and the ERROR names the file
    to reset.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    record = _record(source)
    if op == "fetch":
        await _sync(source)
        assert _failures(emitted) == []
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")
    origin.commit("master")

    fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": op, "reason": "host_key"}]
    assert GitPolicyFetcher.source_id(source) in GitPolicyFetcher.source_backoff
    assert fetcher.callbacks.updates == []
    assert record.read_text() == f"{_name(sshd)} {sshd.public_key('other_host_key')}\n"
    errors = [m for m in log_lines("ERROR") if "SSH key was refused" in m]
    assert len(errors) == 1, errors
    assert str(record) in errors[0], errors


@pytest.mark.asyncio
async def test_deleting_the_record_lets_the_next_op_record_the_host_key_again(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    record = _record(source)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")
    await _sync(source)
    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]

    record.unlink()
    GitPolicyFetcher.source_backoff.clear()
    fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates
    assert _key_of(record, sshd) == {sshd.public_key("host_key")}


@pytest.mark.asyncio
async def test_an_empty_record_is_no_record_and_the_first_op_fills_and_logs_it(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    log_lines: _LogLines,
) -> None:
    """An empty record holds no host key: the op that records one logs it.

    A record file with nothing in it is one whose write never happened.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    record = _record(source)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("")

    await _sync(source)

    assert _failures(emitted) == []
    assert _key_of(record, sshd) == {sshd.public_key("host_key")}
    recorded = [m for m in log_lines("INFO") if "Recorded the SSH host key" in m]
    assert recorded == [
        (
            f"Recorded the SSH host key of {_name(sshd)} for "
            f"{GitPolicyFetcher.source_id(source)} in {record}"
        )
    ]


@pytest.mark.asyncio
async def test_a_reclone_keeps_the_recorded_host_key(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """The record is beside the clone, not in it: cloning again does not reset the trust.

    That holds for any clone again: of an invalid clone, or a re-clone at start.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    await _sync(source)
    record = _record(source)
    kept = record.read_text()
    clone = GitPolicyFetcher.repo_clone_path(_base(), source)
    GitPolicyFetcher.forget_repo(str(clone))
    shutil.rmtree(clone)

    fetcher = await _sync(source)

    assert fetcher.callbacks.updates
    assert record.read_text() == kept
    record.write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")
    GitPolicyFetcher.forget_repo(str(clone))
    shutil.rmtree(clone)
    await _sync(source)
    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]


@pytest.mark.asyncio
async def test_with_the_git_command_line_the_clones_of_one_host_share_its_record(
    sshd: Sshd, make_origin: Callable[[Path], GitOrigin], tmp_path: Path, log_lines: _LogLines
) -> None:
    """One record per host and port.

    The second clone checks the key the first one recorded, and records nothing.
    """
    first = _source(sshd, make_origin(tmp_path / "served" / "one.git"))
    second = _source(sshd, make_origin(tmp_path / "served" / "two.git"))

    await _sync(first, "one")
    await _sync(second, "two")

    records = {_record(first), _record(second)}
    assert len(records) == 1
    [record] = records
    assert record.read_text().count("\n") == 1
    assert _key_of(record, sshd) == {sshd.public_key("host_key")}
    recorded = [m for m in log_lines("INFO") if "Recorded the SSH host key" in m]
    assert len(recorded) == 1, recorded


@pytest.mark.asyncio
async def test_a_new_clone_of_a_source_on_a_known_host_checks_its_recorded_key(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """A clone of a source on a host already recorded checks the host's recorded key.

    The source's credentials change, so it is cloned again: that clone's
    first op checks the key recorded for the host (here another key, as if the
    host's key had changed since), and is refused.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    before = _source(sshd, origin)
    after = before.model_copy(
        update={"auth": SSHAuthData(username="deploy", private_key=sshd.client_key)}
    )
    assert GitPolicyFetcher.source_id(before) != GitPolicyFetcher.source_id(after)
    await _sync(before)
    assert _failures(emitted) == []
    record = _record(before)
    assert sshd.public_key("host_key") in record.read_text()
    record.write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")

    fetcher = await _sync(after)

    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []


@pytest.mark.parametrize(
    ("listed", "accepted"),
    [
        ("this host, its key", True),
        ("another host only", False),
        ("another key", False),
    ],
)
@pytest.mark.asyncio
async def test_with_a_known_hosts_file_only_its_hosts_and_keys_are_accepted(
    *,
    listed: str,
    accepted: bool,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """SCOPES_GIT_SSH_KNOWN_HOSTS wins over trust on first use.

    Nothing is recorded, and the file is never written to.
    """
    path = tmp_path / "known_hosts"
    contents = {
        "this host, its key": f"{_name(sshd)} {sshd.public_key('host_key')}\n",
        "another host only": (f"[127.0.0.2]:{sshd.port} {sshd.public_key('host_key')}\n"),
        "another key": f"{_name(sshd)} {sshd.public_key('other_host_key')}\n",
    }[listed]
    path.write_text(contents)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    validate_git_cli_settings()
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)

    fetcher = await _sync(source)

    if accepted:
        assert _failures(emitted) == []
        assert fetcher.callbacks.updates
    else:
        assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]
    assert path.read_text() == contents
    clone = GitPolicyFetcher.repo_clone_path(_base(), source)
    host_port = ssh_host_port(source.url)
    assert host_port is not None, source.url
    assert not host_key_record(clone.parent, *host_port).exists()


@pytest.mark.asyncio
async def test_the_known_hosts_file_is_read_as_it_is_on_each_op(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """The known_hosts file is read as it is at each op.

    A file changed in place (a ConfigMap update) applies at the next op, and
    one that went away fails each SSH op as local, before git runs.
    """
    path = tmp_path / "known_hosts"
    path.write_text(f"{_name(sshd)} {sshd.public_key('host_key')}\n")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    await _sync(source)
    assert _failures(emitted) == []

    path.write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")
    origin.commit("master")
    await _sync(source)
    path.unlink()
    await _sync(source)

    assert _failures(emitted) == [
        {"op": "fetch", "reason": "host_key"},
        {"op": "fetch", "reason": "local"},
    ]


def test_a_known_hosts_file_that_cannot_be_read_stops_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="no readable file"):
        validate_git_cli_settings()

    (tmp_path / "missing").write_text("")
    validate_git_cli_settings()


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("with space", True),
        ("100%", True),
        ("a$b", True),
        ("kn'own", True),
        ('kn"own', True),
        ("back\\slash", True),
        ("a:b", False),
        ("plain", False),
    ],
)
def test_a_base_dir_the_host_key_records_cannot_be_read_from_stops_the_server(
    *, name: str, refused: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A BASE_DIR whose path ssh would misread stops the server.

    A clone's record is read by ssh as UserKnownHostsFile: whitespace, %, $,
    a quote or a backslash would make it another file.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / name))
    if not refused:
        validate_git_cli_settings()
        return
    with pytest.raises(ValueError, match="BASE_DIR"):
        validate_git_cli_settings()


def test_a_base_dir_ssh_cannot_take_is_fine_with_a_known_hosts_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "known_hosts"
    path.write_text("")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(path))
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "with space"))
    validate_git_cli_settings()


def test_the_git_command_line_trusts_on_first_use_with_the_host_s_record(tmp_path: Path) -> None:
    url = "ssh://git@h.example/r.git"
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=SSHAuthData(username="git", private_key="k"),
    )
    remote = git_cli._remote_for_git(url, source)
    record = host_key_record(tmp_path, "h.example", 22)
    options = git_cli._ssh_host_key_options(remote, record)
    assert "StrictHostKeyChecking=accept-new" in options
    assert f"UserKnownHostsFile={record}" in options
    assert "UpdateHostKeys=no" in options
    assert "CheckHostIP=no" in options
    assert "GlobalKnownHostsFile=/dev/null" in options


@pytest.mark.asyncio
async def test_with_a_relative_base_dir_a_changed_key_is_still_refused(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """With a relative BASE_DIR, a fetch still finds the record and refuses a changed key.

    A fetch runs git in the clone, so a record path relative to the server's
    working directory would name no file there.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", "relative-base")
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    await _sync(source)
    record = _record(source)
    assert _key_of(record, sshd) == {sshd.public_key("host_key")}

    record.write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")
    origin.commit("master")
    fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": "fetch", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []


@pytest.mark.asyncio
async def test_a_host_named_with_capitals_is_recorded_once_and_accepted(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    log_lines: _LogLines,
) -> None:
    """The sshd's host named ``LocalHost``: ssh records and checks it under one name.

    That is whatever its case.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    source.url = source.url.replace("127.0.0.1", "LocalHost")

    await _sync(source)
    head = origin.commit("master")
    fetcher = await _sync(source)

    assert _failures(emitted) == []
    assert fetcher.callbacks.updates[-1][1] == head
    recorded = [m for m in log_lines("INFO") if "Recorded the SSH host key" in m]
    assert len(recorded) == 1


def test_one_record_per_host_and_port_whatever_the_case(tmp_path: Path) -> None:
    clones = tmp_path / "git_sources"
    record = host_key_record(clones, "GitHub.com", 22)

    assert record == host_key_record(clones, "github.com", 22)
    assert record != host_key_record(clones, "github.com", 2222)
    assert record != host_key_record(clones, "gitlab.com", 22)
    assert record.parent == clones
    assert record.name.startswith(".host-")
    assert record.name.endswith(".known_hosts")


@pytest.mark.parametrize(
    ("url", "host_port"),
    [
        ("ssh://git@h.example/r.git", ("h.example", 22)),
        ("git+ssh://h.example:2222/r.git", ("h.example", 2222)),
        ("ssh+git://git@[2001:db8::1]:2222/r.git", ("2001:db8::1", 2222)),
        ("git@h.example:org/r.git", ("h.example", 22)),
        ("h:r.git", ("h", 22)),
        ("git@[2001:db8::1]:r.git", ("2001:db8::1", 22)),
        ("ssh://git@GitHub.com/org/r.git", ("GitHub.com", 22)),
        ("https://h.example/r.git", None),
        ("ssh://git@/r.git", None),
        (":r.git", None),
        ("git@:r.git", None),
        ("./a:b", None),
        ("/srv/repos/r.git", None),
        ("git@[2001:db8::1]r.git", None),
    ],
)
def test_the_host_and_port_of_an_ssh_url(url: str, host_port: tuple[str, int] | None) -> None:
    """ssh://, git+ssh://, ssh+git:// and git's scp-like form name an SSH host.

    Capitals are kept and a one-character host included; a local path, a URL of
    another scheme, or one with no host does not name one.
    """
    assert ssh_host_port(url) == host_port


@pytest.mark.asyncio
async def test_only_ssh_s_own_refusal_is_a_host_key_refusal(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """A server's error that reads like ssh's is a git error, not a host key refusal.

    There is nothing to reset.
    """
    make_origin(git_http.root / "repo.git")
    git_http.error = "Host key verification failed."
    url = git_http.url("repo.git")
    source = GitPolicyScopeSource(
        source_type="git",
        url=url,
        branch="master",
        auth=SSHAuthData(username="git", private_key="k"),
    )

    with pytest.raises(git_cli.GitCliError) as info:
        await git_cli.cli_clone(url, tmp_path / "clone", source, remote="origin", timeout=30)

    assert "Host key verification failed" in str(info.value)
    assert not isinstance(info.value, git_cli.GitCliHostKeyError)


# --- the server user's known_hosts ------------------------------------------------


@pytest.fixture
def user_known_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home whose .ssh/known_hosts the test writes.

    git_cli reads it as the server user's (conftest turns that file off for
    every other test).
    """
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        git_cli,
        "_user_known_hosts_path",
        lambda: str(Path("~/.ssh/known_hosts").expanduser()),
    )
    return home / ".ssh" / "known_hosts"


@pytest.mark.asyncio
async def test_a_host_the_user_s_known_hosts_lists_is_taken_with_its_key(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    user_known_hosts: Path,
) -> None:
    """Its keys are the ones checked.

    ssh reads the file as the global known hosts and records nothing.
    """
    await asyncio.to_thread(
        user_known_hosts.write_text, f"{_name(sshd)} {sshd.public_key('host_key')}\n"
    )
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)

    fetcher = await _sync(source)

    assert _failures(emitted) == []
    assert fetcher.callbacks.updates
    record = _record(source)
    assert not record.exists() or record.read_text() == ""
    assert await asyncio.to_thread(user_known_hosts.read_text) == (
        f"{_name(sshd)} {sshd.public_key('host_key')}\n"
    )


@pytest.mark.asyncio
async def test_a_host_the_user_s_known_hosts_lists_with_another_key_is_refused(
    *,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    log_lines: _LogLines,
    user_known_hosts: Path,
) -> None:
    await asyncio.to_thread(
        user_known_hosts.write_text, f"{_name(sshd)} {sshd.public_key('other_host_key')}\n"
    )
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)

    fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []
    errors = [m for m in log_lines("ERROR") if "SSH key was refused" in m]
    assert len(errors) == 1, errors
    assert str(user_known_hosts) in errors[0], errors


@pytest.mark.asyncio
async def test_a_host_the_user_s_known_hosts_does_not_list_is_trusted_on_first_use(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    user_known_hosts: Path,
) -> None:
    await asyncio.to_thread(
        user_known_hosts.write_text, f"github.example {sshd.public_key('other_host_key')}\n"
    )
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)

    fetcher = await _sync(source)

    assert _failures(emitted) == []
    assert fetcher.callbacks.updates
    assert _key_of(_record(source), sshd) == {sshd.public_key("host_key")}


def test_the_user_s_known_hosts_is_read_only_when_it_can_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_known_hosts: Path
) -> None:
    """The user's known_hosts is not read when it cannot be.

    That is when it is missing, unreadable, at a path ssh would misread, or with
    SCOPES_GIT_SSH_KNOWN_HOSTS set.
    """
    assert git_cli.trusted_known_hosts() is None
    user_known_hosts.write_text("")
    assert git_cli.trusted_known_hosts() == str(user_known_hosts)
    strict = tmp_path / "strict_known_hosts"
    strict.write_text("")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(strict))
    assert git_cli.trusted_known_hosts() is None
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    spaced = tmp_path / "a home"
    (spaced / ".ssh").mkdir(parents=True)
    (spaced / ".ssh" / "known_hosts").write_text("")
    monkeypatch.setenv("HOME", str(spaced))
    assert git_cli.trusted_known_hosts() is None


@pytest.mark.asyncio
async def test_a_rotated_host_key_is_followed_through_the_user_s_known_hosts(
    *,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    log_lines: _LogLines,
    user_known_hosts: Path,
) -> None:
    """The file lists the host's key: synced.

    It then lists another key only (the host's key was taken out):
    refused, naming the file. It then lists the host's key again:
    synced, with nothing reset by hand but the backoff.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    source = _source(sshd, origin)
    await asyncio.to_thread(
        user_known_hosts.write_text, f"{_name(sshd)} {sshd.public_key('host_key')}\n"
    )
    await _sync(source)
    assert _failures(emitted) == []

    await asyncio.to_thread(
        user_known_hosts.write_text, f"{_name(sshd)} {sshd.public_key('other_host_key')}\n"
    )
    origin.commit("master")
    refused = await _sync(source)
    assert _failures(emitted) == [{"op": "fetch", "reason": "host_key"}]
    assert refused.callbacks.updates == []
    refusals = [m for m in log_lines("ERROR") if "SSH key was refused" in m]
    assert len(refusals) == 1, refusals
    assert str(user_known_hosts) in refusals[0], refusals

    await asyncio.to_thread(
        user_known_hosts.write_text, f"{_name(sshd)} {sshd.public_key('host_key')}\n"
    )
    GitPolicyFetcher.source_backoff.clear()
    head = origin.commit("master")
    synced = await _sync(source)
    assert _failures(emitted) == [{"op": "fetch", "reason": "host_key"}]
    assert synced.callbacks.updates[-1][1] == head
    assert not _record(source).exists() or _record(source).read_text() == ""


# --- the host keys an earlier release's libgit2 fetch recorded --------------------
#
# Release 0.10.0-rc.7 fetched some scope sources with libgit2, and recorded the SSH host
# keys it trusted on first use in one file of the clones' directory. Before the first op
# on a host with no record of its own, that host's lines of the file are copied into its
# record: the key trusted then is still the only one taken. Not for a host the server
# user's known_hosts lists: that release gave libgit2 the keys listed there alone. A
# libgit2 record the server cannot read fails the op, rather than letting the host be
# trusted on first use, which would replace the key trusted then for good.


def _libgit2_record() -> Path:
    clones = GitPolicyFetcher.base_dir(_base())
    return clones / ".libgit2-home" / ".ssh" / "recorded_known_hosts"


def _recorded_by_libgit2(*lines: str) -> None:
    record = _libgit2_record()
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("".join(lines))


def _line(sshd: Sshd, key_name: str, name: str = "") -> str:
    return f"{name or _name(sshd)} {sshd.public_key(key_name)}\n"


@pytest.mark.asyncio
async def test_a_host_that_offers_another_key_than_libgit2_recorded_is_refused(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    _recorded_by_libgit2(_line(sshd, "other_host_key"))

    fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []
    assert _record(source).read_text() == _line(sshd, "other_host_key")


@pytest.mark.asyncio
async def test_the_key_libgit2_recorded_lets_the_host_in(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    _recorded_by_libgit2(_line(sshd, "host_key"))

    fetcher = await _sync(source)

    assert _failures(emitted) == []
    assert fetcher.callbacks.updates
    assert _record(source).read_text() == _line(sshd, "host_key")


@pytest.mark.asyncio
async def test_only_the_host_s_own_lines_are_carried_over(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """Another port of the same address, and another host, keep to the libgit2 record."""
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    _recorded_by_libgit2(
        _line(sshd, "other_host_key", name="[127.0.0.1]:1"),
        _line(sshd, "other_host_key", name="git.example.test"),
        _line(sshd, "host_key"),
    )

    await _sync(source)

    assert _failures(emitted) == []
    assert _record(source).read_text() == _line(sshd, "host_key")


@pytest.mark.asyncio
async def test_a_host_with_a_record_of_its_own_keeps_it(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """The git command line's record of the host is the one checked.

    The libgit2 record adds nothing to it.
    """
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    record = _record(source)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(_line(sshd, "host_key"))
    _recorded_by_libgit2(_line(sshd, "other_host_key"))

    await _sync(source)

    assert _failures(emitted) == []
    assert record.read_text() == _line(sshd, "host_key")


@pytest.mark.asyncio
async def test_a_set_known_hosts_file_is_the_only_one_read(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """With SCOPES_GIT_SSH_KNOWN_HOSTS set, neither record is read or written."""
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(_line(sshd, "host_key"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", str(known_hosts))
    _recorded_by_libgit2(_line(sshd, "other_host_key"))

    await _sync(source)

    assert _failures(emitted) == []
    assert not _record(source).exists()


@pytest.mark.asyncio
async def test_a_host_the_user_s_known_hosts_lists_takes_no_libgit2_key(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    user_known_hosts: Path,
) -> None:
    """A host the user's known_hosts lists takes no key from the libgit2 record.

    The host's key is the one libgit2 recorded, and not one the server
    user's known_hosts lists for it: refused, as without the libgit2 record.
    """
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    await asyncio.to_thread(user_known_hosts.write_text, _line(sshd, "other_host_key"))
    _recorded_by_libgit2(_line(sshd, "host_key"))

    fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": "clone", "reason": "host_key"}]
    assert fetcher.callbacks.updates == []
    assert not _record(source).exists()


@pytest.mark.asyncio
async def test_a_libgit2_record_that_cannot_be_read_fails_the_op(
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """A libgit2 record that cannot be read fails the op: the host is not trusted on first use.

    Trust on first use would record the key the host offers
    now, and the key libgit2 trusted would never be carried over again. The
    ERROR that reports the failure names the record it could not read.
    """
    source = _source(sshd, make_origin(tmp_path / "served" / "repo.git"))
    _libgit2_record().mkdir(parents=True)

    with capture_records() as logs:
        fetcher = await _sync(source)

    assert _failures(emitted) == [{"op": "clone", "reason": "local"}]
    assert fetcher.callbacks.updates == []
    assert not _record(source).exists()
    (error,) = [r["message"] for r in logs.deployed if r["level"].name == "ERROR"]
    assert f"cannot read {_libgit2_record()}" in error
