"""A sync that cannot open its scope clone.

Re-cloning a clone of a repository with tens of thousands of branches
takes minutes, during which every scope on it answers 503 or 409. So a
clone is deleted and cloned again only when opening it says it is not a
repository or is corrupt (pygit2.GitError, a missing head object). An
error of the server's own side while opening it (too many open files, a
permission, any OSError) is logged with the clone's path, the sync is
skipped, and the clone is kept for the next sync to retry. libgit2 reads an
object in a pack it cannot open as not found, so a head object read as
missing is read again through a new handle, once the process has shown it
can open the clone's object directories.

A delete of a clone holds the clone's lock, but a sync that will not fetch
the clone writes its FAILED fetch mark without it (_mark_sync_skipped): a
mark can land in a directory the delete has emptied, and the delete's rmdir
then fails with ENOTEMPTY. The delete runs once more for that error, and
for no other.
"""

import errno
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pygit2
import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.redaction_fixtures import capture_logs
from opal_server import git_cli, git_fetcher
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.git_clone import RecordedUpdates as _Updates
from opal_server.tests.git_clone import fresh_fetcher_state, on_path, updates_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from _typeshed import StrOrBytesPath

_DELETIONS = "opal_server.scopes.clone_deletions"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_fetcher_state(monkeypatch)


def _deletions(
    calls: list[tuple[str, dict[str, str] | None]],
) -> list[dict[str, str] | None]:
    return [tags for metric, tags in calls if metric == _DELETIONS]


def _commit(origin: pygit2.Repository, text: str) -> str:
    sig = pygit2.Signature("opal-test", "opal-test@example.com")
    builder = origin.TreeBuilder()
    builder.insert("policy.rego", origin.create_blob(text.encode()), pygit2.GIT_FILEMODE_BLOB)
    ref = "refs/heads/main"
    parents = [origin.references[ref].target] if ref in origin.references else []
    return str(origin.create_commit(ref, sig, sig, text, builder.write(), parents))


async def _cloned(tmp_path: Path) -> tuple[pygit2.Repository, GitPolicyFetcher]:
    """A local origin, and a fetcher whose clone of it has landed."""
    origin = pygit2.init_repository(str(tmp_path / "origin"), bare=True)
    _commit(origin, "package p\n")
    origin.set_head("refs/heads/main")
    source = GitPolicyScopeSource(
        source_type="git",
        url=str(tmp_path / "origin"),
        branch="main",
        auth=NoAuthData(auth_type="none"),
    )
    fetcher = GitPolicyFetcher(tmp_path / "base", "s1", source, callbacks=_Updates())
    await fetcher.fetch_and_notify_on_changes()
    assert (fetcher._repo_path / ".git").is_dir()
    return origin, fetcher


def _inode(path: Path) -> int:
    return path.stat().st_ino


def _object_dirs(git_dir: Path, which: str) -> list[Path]:
    objects = git_dir / "objects"
    if which == "fan-out":
        fanout = [d for d in objects.iterdir() if d.is_dir() and len(d.name) == 2]
        assert fanout, "the clone has no loose objects: the case proves nothing"
        return fanout
    return [objects / which if which else objects]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory it cannot")
@pytest.mark.parametrize("unreadable", ["pack", "", "fan-out"], ids=["pack", "objects", "fan-out"])
@pytest.mark.asyncio
async def test_an_unreadable_object_store_keeps_the_clone_and_skips_the_sync(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]], unreadable: str
) -> None:
    """A directory of the object store this server cannot read.

    For objects/pack pygit2 raises OSError (Permission denied); for objects/ or a loose object's
    fan-out directory libgit2 reads the commit as not found, which is no missing commit. The clone
    stays, the sync is skipped with a WARNING naming the clone, and once it can be read the next
    sync syncs.

    Mutation: deleting the clone on that OSError, letting it out of the
    sync, or judging the commit missing without checking the directories,
    fails here.
    """
    origin, fetcher = await _cloned(tmp_path)
    git_dir = fetcher._repo_path / ".git"
    before = _inode(git_dir)
    new_head = _commit(origin, "package p\n# two\n")
    GitPolicyFetcher.repos.clear()  # a fresh open, as in another process
    dirs = _object_dirs(git_dir, unreadable)
    for directory in dirs:
        directory.chmod(0)
    try:
        with capture_logs() as logs:
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        for directory in dirs:
            directory.chmod(0o755)

    assert _inode(git_dir) == before, "the clone was deleted"
    assert _deletions(emitted) == []
    assert [tags for metric, tags in emitted if metric == "opal_server.scopes.git_op_skipped"] == [
        {"reason": "clone_unreadable"}
    ]
    warnings = [
        json.loads(line)["record"]
        for line in logs.serialized
        if json.loads(line)["record"]["level"]["name"] == "WARNING"
    ]
    assert any(
        str(fetcher._repo_path) in w["message"] and "Permission denied" in w["message"]
        for w in warnings
    ), [w["message"] for w in warnings]

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert updates_of(fetcher)[-1][1] == new_head
    assert _inode(git_dir) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a directory it cannot read")
@pytest.mark.asyncio
async def test_a_delete_that_leaves_files_behind_is_not_followed_by_a_clone(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """A corrupt clone whose delete cannot finish is not cloned again into what is left.

    The delete cannot finish (a directory in it this
    server cannot read): the next clone would fail into a directory that is
    still there, and back the source off for a fault of this server's. It is
    not attempted; an ERROR names the path, and the clone not made counts
    once in git_op_failures, with reason local, which backs nothing off.

    Mutation: cloning after a delete that failed (a second count), not
    counting the clone not made, or counting it with a reason that backs the
    source off fails here.
    """
    _origin, fetcher = await _cloned(tmp_path)
    git_dir = fetcher._repo_path / ".git"
    (git_dir / "config").write_text("[core\nbroken")
    stuck = git_dir / "info"
    stuck.mkdir(exist_ok=True)
    (stuck / "kept").write_text("")
    stuck.chmod(0)
    GitPolicyFetcher.repos.clear()
    try:
        with capture_logs() as logs:
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        stuck.chmod(0o755)

    assert fetcher.clone_source_id not in GitPolicyFetcher.source_backoff
    failures = [tags for metric, tags in emitted if metric == "opal_server.scopes.git_op_failures"]
    assert failures == [{"op": "clone", "reason": "local"}], failures
    errors = [
        json.loads(line)["record"]["message"]
        for line in logs.serialized
        if json.loads(line)["record"]["level"]["name"] == "ERROR"
    ]
    assert any(str(fetcher._repo_path) in e for e in errors), errors


_EMFILE_SCRIPT = textwrap.dedent(
    """
    import asyncio, json, os, resource, sys
    from pathlib import Path

    from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
    from opal_server import git_fetcher
    from opal_server.git_fetcher import GitPolicyFetcher

    base, url = sys.argv[1], sys.argv[2]
    deletes = []
    real_rmtree_unless_locked = git_fetcher._rmtree_unless_locked

    def rmtree_unless_locked(path, **kwargs):
        deletes.append(path)
        return real_rmtree_unless_locked(path, **kwargs)

    git_fetcher._rmtree_unless_locked = rmtree_unless_locked
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
    )
    fetcher = GitPolicyFetcher(Path(base), "s1", source)
    git_dir = fetcher._repo_path / ".git"
    before = os.stat(git_dir).st_ino

    async def main():
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 512), hard))
        held = []
        try:
            while True:
                held.append(os.open(os.devnull, os.O_RDONLY))
        except OSError:
            pass
        try:
            await fetcher.fetch_and_notify_on_changes(force_fetch=True)
            outcome = "returned"
        except BaseException as exc:
            outcome = repr(exc)
        finally:
            for fd in held:
                os.close(fd)
        return outcome

    outcome = asyncio.run(main())
    print(json.dumps({
        "outcome": outcome,
        "kept": git_dir.is_dir() and os.stat(git_dir).st_ino == before,
        "deletes": len(deletes),
    }))
    """
)


@pytest.mark.asyncio
async def test_too_many_open_files_keeps_the_clone(tmp_path: Path) -> None:
    """A sync that opens its clone with no file descriptor left keeps the clone.

    The process has no file descriptor left when the sync opens its clone
    (EMFILE, real, in a process of its own): no delete of the clone is tried,
    the clone is kept and the sync returns, with a WARNING naming the clone.

    Mutation: answering the id marker read that fails with EMFILE as a
    problem of the clone (one made for another source) tries its delete
    here.
    """
    _origin, fetcher = await _cloned(tmp_path)
    done = _sync_out_of_file_descriptors(tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    expected = {"outcome": "returned", "kept": True, "deletes": 0}
    assert result == expected, done.stderr[-2000:]
    assert str(fetcher._repo_path) in done.stderr
    assert "Too many open files" in done.stderr


def _sync_out_of_file_descriptors(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """One sync of the clone in tmp_path/base, in a process of its own (_EMFILE_SCRIPT)."""
    env = dict(os.environ, DD_TRACE_ENABLED="false")
    return subprocess.run(  # noqa: S603  # the test's own script, run by this Python
        [
            sys.executable,
            "-c",
            _EMFILE_SCRIPT,
            str(tmp_path / "base"),
            str(tmp_path / "origin"),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        check=False,
    )


def _pack_everything(clone: Path) -> None:
    """Repack the clone into one pack, no object left loose.

    Its branch's head object is then read from a pack, which libgit2 has to open.
    """
    subprocess.run(  # noqa: S603  # the test's own fixed git command
        [on_path("git"), "-C", str(clone), "repack", "-a", "-d", "-q"],
        check=True,
        capture_output=True,
    )
    repo = pygit2.Repository(str(clone))
    try:
        head = str(repo.references["refs/remotes/origin/main"].target)
    finally:
        repo.free()
    loose = clone / ".git" / "objects" / head[:2] / head[2:]
    assert not loose.exists(), "the head object is loose: the case proves nothing"


# The probe's reads at the process's limit of open files, as other threads that
# take and free descriptors meanwhile would put them. Each handle _get_valid_repo
# opens is opened with descriptors free. A read through it lists the handle's
# object database, then takes every descriptor left and reads: libgit2 then
# reads a healthy head object in a pack as not found. With "every", each read is
# at the limit, and the descriptors stay taken until the next handle is opened
# or _get_valid_repo ends; with "first", only the first read is, and they are
# given back right after it. It prints what each read gave: "found", "missing",
# or the error it raised.
_READ_AT_THE_LIMIT_SCRIPT = textwrap.dedent(
    """
    import asyncio, json, os, resource, sys
    from pathlib import Path

    import pygit2
    from opal_common.monitoring import metrics
    from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
    from opal_server import git_fetcher
    from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

    base, url, limited = sys.argv[1], sys.argv[2], sys.argv[3]
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 512), hard))
    counted = []
    metrics.increment = lambda m, tags=None: counted.append([m, tags])
    metrics.gauge = lambda m, v, tags=None: None
    held, reads = [], []

    def take_descriptors():
        try:
            while True:
                held.append(os.open(os.devnull, os.O_RDONLY))
        except OSError:
            pass

    def give_back():
        while held:
            os.close(held.pop())

    class AtTheLimit(pygit2.Repository):
        def __init__(self, *args, **kwargs):
            give_back()
            super().__init__(*args, **kwargs)

        def get(self, key, default=None):
            if limited == "every" or not reads:
                self.odb  # listed before the descriptors run out
                take_descriptors()
            try:
                found = super().get(key, default)
            except OSError as e:
                reads.append(repr(e))
                raise
            finally:
                if limited == "first":
                    give_back()
            reads.append("missing" if found is None else "found")
            return found

    real_get_valid_repo = GitPolicyFetcher._get_valid_repo

    def get_valid_repo_at_the_limit(self):
        self._get_repo()  # the cached handle, a plain one, as in a warm process
        git_fetcher.Repository = AtTheLimit
        try:
            return real_get_valid_repo(self)
        finally:
            git_fetcher.Repository = pygit2.Repository
            give_back()

    GitPolicyFetcher._get_valid_repo = get_valid_repo_at_the_limit

    class Updates(PolicyFetcherCallbacks):
        def __init__(self):
            self.heads = []

        async def on_update(self, old_head, head):
            self.heads.append(head)

    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
    )
    updates = Updates()
    fetcher = GitPolicyFetcher(Path(base), "s1", source, callbacks=updates)
    git_dir = fetcher._repo_path / ".git"
    before = os.stat(git_dir).st_ino
    asyncio.run(fetcher.fetch_and_notify_on_changes(force_fetch=True))
    print(json.dumps({
        "kept": git_dir.is_dir() and os.stat(git_dir).st_ino == before,
        "reads": reads,
        "counted": counted,
        "heads": updates.heads,
    }))
    """
)


def _sync_with_reads_at_the_limit(tmp_path: Path, limited: str) -> tuple[dict[str, Any], str]:
    """One sync of the clone in tmp_path/base, in a process of its own: what it printed, and stderr.

    The process's probe reads meet its limit of open files as ``limited``
    says (_READ_AT_THE_LIMIT_SCRIPT).
    """
    env = dict(
        os.environ,
        DD_TRACE_ENABLED="false",
        OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES="true",
    )
    done = subprocess.run(  # noqa: S603  # the test's own script, run by this Python
        [
            sys.executable,
            "-c",
            _READ_AT_THE_LIMIT_SCRIPT,
            str(tmp_path / "base"),
            str(tmp_path / "origin"),
            limited,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["reads"][:1] == ["missing"], (
        f"the first read of the head at the limit gave {result['reads'][:1]}, "
        "not missing: the case proves nothing"
    )
    return result, done.stderr


def _counted(result: dict[str, Any], metric: str) -> list[Any]:
    return [tags for name, tags in result["counted"] if name == metric]


def _warnings_naming(stderr: str, path: Path) -> list[str]:
    return [line for line in stderr.splitlines() if "WARNING" in line and str(path) in line]


@pytest.mark.asyncio
async def test_a_head_object_read_at_the_open_file_limit_keeps_the_clone(tmp_path: Path) -> None:
    """A head object read as not found at the open file limit keeps the clone.

    The probe reads the branch's head object, in a pack, when the process
    has no file descriptor left to open the pack: libgit2 reads it as not
    found, which says nothing about the clone. The check that follows cannot
    open the clone's objects directory either (EMFILE): the clone is kept,
    the sync skipped with a WARNING naming the clone.

    Mutation: calling the clone invalid on the first read, or reading again
    without first proving that the process can open files (the second
    handle opens, and its read meets the limit as the first did), deletes
    the clone here.
    """
    _origin, fetcher = await _cloned(tmp_path)
    _pack_everything(fetcher._repo_path)

    result, stderr = _sync_with_reads_at_the_limit(tmp_path, "every")

    assert result["kept"], stderr[-2000:]
    assert _counted(result, _DELETIONS) == []
    assert _counted(result, "opal_server.scopes.git_op_skipped") == [{"reason": "clone_unreadable"}]
    warnings = _warnings_naming(stderr, fetcher._repo_path)
    assert any("Too many open files" in w for w in warnings), warnings


@pytest.mark.asyncio
async def test_a_head_object_found_on_a_second_read_keeps_the_clone(tmp_path: Path) -> None:
    """A head object found on a second read, through a new handle, keeps the clone.

    The first read of the head object met the open file limit and read
    it as not found; by the check, descriptors are free again. The object is
    read once more through a new handle, found, and the sync goes on with
    the clone it has: a WARNING says the first read missed it.

    Mutation: no second read deletes the clone here.
    """
    origin, fetcher = await _cloned(tmp_path)
    _pack_everything(fetcher._repo_path)
    new_head = _commit(origin, "package p\n# two\n")

    result, stderr = _sync_with_reads_at_the_limit(tmp_path, "first")

    assert result["kept"], stderr[-2000:]
    assert _counted(result, _DELETIONS) == []
    assert result["heads"][-1:] == [new_head]
    warnings = _warnings_naming(stderr, fetcher._repo_path)
    assert any("only on a second read" in w for w in warnings), warnings


@pytest.mark.asyncio
async def test_a_clone_that_is_not_a_repository_is_deleted_and_cloned_again(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """A config git cannot parse: pygit2 says the repository is unusable (GitError).

    The clone is deleted, counted with its reason, and cloned again.
    """
    origin, fetcher = await _cloned(tmp_path)
    (fetcher._repo_path / ".git" / "config").write_text("[core\nbroken")
    GitPolicyFetcher.repos.clear()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _deletions(emitted) == [{"reason": "invalid"}]
    repo = pygit2.Repository(str(fetcher._repo_path))
    try:
        assert str(repo.references["refs/remotes/origin/main"].target) == str(
            origin.references["refs/heads/main"].target
        )
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_clone_missing_its_head_object_is_deleted_and_counted(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """Refs intact, the object the branch names gone: corrupt beyond use."""
    origin, fetcher = await _cloned(tmp_path)
    git_dir = fetcher._repo_path / ".git"
    head = str(origin.references["refs/heads/main"].target)
    (git_dir / "objects").rename(tmp_path / "objects-moved-away")
    (git_dir / "objects").mkdir()
    (git_dir / "objects" / "pack").mkdir()
    GitPolicyFetcher.repos.clear()

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    assert _deletions(emitted) == [{"reason": "missing_object"}]
    repo = pygit2.Repository(str(fetcher._repo_path))
    try:
        assert repo.get(head) is not None
    finally:
        repo.free()


@pytest.mark.asyncio
async def test_a_deletion_is_counted_only_once_it_happened(
    tmp_path: Path, emitted: list[tuple[str, dict[str, str] | None]]
) -> None:
    """A corrupt clone is counted as deleted only once a sync deleted it.

    A corrupt clone another process's git op holds the lock of is not
    deleted, and not counted; once the lock is free the next sync deletes it,
    counts it once and clones it again.

    Mutation: counting before the delete counts the skipped one too.
    """
    _origin, fetcher = await _cloned(tmp_path)
    (fetcher._repo_path / ".git" / "config").write_text("[core\nbroken")
    GitPolicyFetcher.repos.clear()
    held = git_cli.take_clone_lock(fetcher._repo_path)
    assert held is not None
    try:
        await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    finally:
        git_cli.drop_clone_lock(held)
    assert _deletions(emitted) == []
    assert (fetcher._repo_path / ".git" / "config").read_text() == "[core\nbroken"

    await fetcher.fetch_and_notify_on_changes(force_fetch=True)
    assert _deletions(emitted) == [{"reason": "invalid"}]
    pygit2.Repository(str(fetcher._repo_path)).free()


def _mark_written_as_its_directory_goes(
    monkeypatch: pytest.MonkeyPatch, clone: Path, *, every_try: bool
) -> list[StrOrBytesPath]:
    """Write the FAILED fetch mark again each time a delete of ``clone`` removes its directory.

    While a delete walks ``clone``, a sync skipped outside lock_source
    writes the FAILED fetch mark (_mark_sync_skipped): just after the delete
    removes .git/opal-fetched, the mark writer makes it again. Once, or on
    each removal with ``every_try``. Returns the list of the marks written,
    one entry each.
    """
    marks = clone / ".git" / git_fetcher._FETCH_MARKS_DIR
    assert marks.is_dir(), "the clone has no fetch marks: the case proves nothing"
    real_rmdir = os.rmdir
    written: list[StrOrBytesPath] = []

    def rmdir(path: StrOrBytesPath, *, dir_fd: int | None = None) -> None:
        real_rmdir(path, dir_fd=dir_fd)
        if Path(os.fsdecode(path)).name != marks.name:
            return
        if every_try or not written:
            git_fetcher._write_fetch_marks(marks, [git_fetcher._FETCH_MARK_FAILED], time.time())
            written.append(path)

    monkeypatch.setattr(os, "rmdir", rmdir)
    return written


def _rmtree_tries(monkeypatch: pytest.MonkeyPatch, clone: Path) -> list[str | os.PathLike[str]]:
    """The list of the rmtree calls on ``clone``, one entry each."""
    # Passes on whatever the code under test gives rmtree, so no one overload of it applies.
    real_rmtree = cast("Callable[..., None]", shutil.rmtree)
    tries: list[str | os.PathLike[str]] = []

    def rmtree(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> None:
        if Path(path) == clone:
            tries.append(path)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    return tries


_CLONE_DELETERS = {
    "rmtree_unless_locked": git_fetcher._rmtree_unless_locked,
    "reclaim": git_fetcher.reclaim_clone_dir_unless_busy,
}


@pytest.mark.parametrize("deleter", list(_CLONE_DELETERS))
@pytest.mark.asyncio
async def test_a_fetch_mark_written_during_a_delete_does_not_keep_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleter: str
) -> None:
    """A FAILED fetch mark written during a delete does not keep the clone: the delete runs again.

    A FAILED fetch mark lands in .git/opal-fetched after the delete
    emptied and removed it: the delete of .git fails with ENOTEMPTY, and the
    delete runs once more, under the locks it holds. The clone is gone.

    Mutation: no second try leaves the clone there, and raises ENOTEMPTY.
    """
    _origin, fetcher = await _cloned(tmp_path)
    clone = fetcher._repo_path
    written = _mark_written_as_its_directory_goes(monkeypatch, clone, every_try=False)
    tries = _rmtree_tries(monkeypatch, clone)

    assert _CLONE_DELETERS[deleter](str(clone)) is True

    assert len(written) == 1, "no mark was written during the delete"
    assert len(tries) == 2
    assert not clone.exists(follow_symlinks=False)


@pytest.mark.parametrize("deleter", list(_CLONE_DELETERS))
@pytest.mark.asyncio
async def test_a_clone_written_into_on_every_try_raises_after_the_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleter: str
) -> None:
    """A directory written into again during the second try too raises the second ENOTEMPTY.

    The second ENOTEMPTY raises, as one did before, and no third try is made.

    Mutation: retrying until it succeeds tries a third time here.
    """
    _origin, fetcher = await _cloned(tmp_path)
    clone = fetcher._repo_path
    written = _mark_written_as_its_directory_goes(monkeypatch, clone, every_try=True)

    with pytest.raises(OSError, match=r"Directory not empty|File exists") as raised:
        _CLONE_DELETERS[deleter](str(clone))

    assert raised.value.errno in (errno.ENOTEMPTY, errno.EEXIST), raised.value
    assert len(written) == 2
    assert (clone / ".git" / git_fetcher._FETCH_MARKS_DIR).is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a directory it cannot read")
@pytest.mark.parametrize("deleter", list(_CLONE_DELETERS))
@pytest.mark.asyncio
async def test_a_delete_refused_permission_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleter: str
) -> None:
    """A delete refused permission (EACCES) raises at once, with no second try.

    A directory in the clone this server cannot read fails the delete with
    EACCES, which a second try would only meet again: it raises at once.

    Mutation: retrying on any OSError tries twice here.
    """
    _origin, fetcher = await _cloned(tmp_path)
    clone = fetcher._repo_path
    stuck = clone / ".git" / "info"
    stuck.mkdir(exist_ok=True)
    (stuck / "kept").write_text("")
    tries = _rmtree_tries(monkeypatch, clone)
    stuck.chmod(0)
    try:
        with pytest.raises(PermissionError) as raised:
            _CLONE_DELETERS[deleter](str(clone))
    finally:
        stuck.chmod(0o755)

    assert raised.value.errno == errno.EACCES, raised.value
    assert len(tries) == 1


@pytest.mark.asyncio
async def test_a_clone_is_made_after_a_delete_a_fetch_mark_landed_in(
    tmp_path: Path,
    emitted: list[tuple[str, dict[str, str] | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_clone deletes what is at the clone's path first.

    A FAILED fetch mark written while that delete runs does not stop the clone: no ERROR that the
    path is still there, no clone counted as not made (reason local), and the clone that follows is
    made.

    Mutation: a delete that is not tried again on ENOTEMPTY logs that ERROR,
    counts git_op_failures {clone, local}, and makes no clone.
    """
    origin, fetcher = await _cloned(tmp_path)
    clone = fetcher._repo_path
    written = _mark_written_as_its_directory_goes(monkeypatch, clone, every_try=False)
    GitPolicyFetcher.repos.clear()

    with capture_logs() as logs:
        await fetcher._clone()

    assert len(written) == 1, "no mark was written during the delete"
    errors = [
        json.loads(line)["record"]["message"]
        for line in logs.serialized
        if json.loads(line)["record"]["level"]["name"] == "ERROR"
    ]
    assert errors == []
    failures = [tags for metric, tags in emitted if metric == "opal_server.scopes.git_op_failures"]
    assert failures == []
    repo = pygit2.Repository(str(clone))
    try:
        assert str(repo.references["refs/remotes/origin/main"].target) == str(
            origin.references["refs/heads/main"].target
        )
    finally:
        repo.free()
