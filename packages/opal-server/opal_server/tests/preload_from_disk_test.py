"""SCOPES_KEEP_LAST_POLICY=disk: a server that restarts serves the clones on its disk at once.

Without it the preload of a restart fetches every clone before it forks a worker, and a git host
that does not answer keeps the server from Ready for as long as that takes. With it the preload
asks no host for a clone it has: the leader's first sync pass does.

Each test gives a server one or more lives on the same BASE_DIR. A life is the preload of
gunicorn's master, in a process that remembers nothing, and then the leader of its workers. The
clones, the fetches and the syncs are the real ones.
"""

import asyncio
import datetime as dt
import shutil
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import opal_server.scopes.task as task_module
import pygit2
import pytest
from opal_common import logger as opal_common_logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, UserPassAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import CapturedRecords, capture_records, starting_with
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, GitCliLocalError, GitCliTimeoutError
from opal_server.git_fetcher import BranchHeadObjectMissingError, GitPolicyFetcher
from opal_server.scopes import last_policy
from opal_server.scopes.last_policy import look_at_clones
from opal_server.scopes.owed import RETRY_PACE
from opal_server.scopes.readiness import required_clones
from opal_server.scopes.task import ScopesPolicyWatcherTask
from opal_server.server import OpalServer
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.hung_clone_reclone_test import _join_marker_threads, _mark
from opal_server.tests.policy_copies_fakes import sealing_key
from opal_server.tests.scope_fakes import WritableScopeStore, git_scope
from opal_server.tests.scope_leader import Leader
from opal_server.tests.scope_policy_clone_wait_test import until

STARTING = "Starting from the scope clones on the disk"
UNKNOWN_AGE = "Cannot tell how old the policy is"
# How a failed op ends, as its on_gone is told (git_cli.OnGone).
_OP_FAILED = False

REFUSED = GitCliError(128, "fatal: unable to access the remote: Failed to connect to its port")
HANGS = GitCliTimeoutError("git ran past its timeout")
# Such a fetch does not end its sync: what the clone holds is looked at all the same.
NO_LOOKUP = GitCliLocalError(128, "fatal: no address for git.example.com")
an_outage = pytest.mark.parametrize(
    "outage",
    [
        pytest.param(REFUSED, id="refuses"),
        pytest.param(HANGS, id="hangs"),
        pytest.param(NO_LOOKUP, id="no lookup"),
    ],
)


class _Git:
    """What git was asked to clone and fetch, by URL. The ops on a URL in ``down`` fail."""

    def __init__(self) -> None:
        self.clones: list[str] = []
        self.fetches: list[str] = []
        self.down: dict[str, Exception] = {}

    def forget(self) -> None:
        del self.clones[:], self.fetches[:]


class _Store(WritableScopeStore):
    """Counts its reads: ``all``, or the id of the one scope that was read."""

    def __init__(self, scopes: Iterable[Scope]) -> None:
        super().__init__(scopes)
        self.reads: list[str] = []

    @override
    async def get(self, scope_id: str) -> Scope:
        self.reads.append(scope_id)
        return await super().get(scope_id)

    @override
    async def all(self) -> list[Scope]:
        self.reads.append("all")
        return await super().all()


class _Server:
    """A server whose BASE_DIR outlives its restarts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, base_dir: Path, git: _Git) -> None:
        self._monkeypatch = monkeypatch
        self.base_dir = base_dir
        self.git = git
        self.store = _Store([])

    def starts(self, keep: str = "disk") -> Leader:
        """The master's preload, in a new process; then the leader that is forked from it."""
        self._is_a_new_process(keep)
        ScopesPolicyWatcherTask.preload_scopes()
        return Leader(self.base_dir, store=self.store)

    def starts_without_a_preload(self) -> Leader:
        """``opal-server run``, in a new process: a worker, which becomes the leader."""
        self._is_a_new_process("disk")
        self.starts_a_worker()
        return Leader(self.base_dir, store=self.store)

    @staticmethod
    def starts_a_worker() -> None:
        """What a worker does before it serves, in the process there is."""
        OpalServer(init_policy_watcher=False, broadcaster_uri=None, enable_jwks_endpoint=False)

    def _is_a_new_process(self, keep: str) -> None:
        self._monkeypatch.setattr(opal_server_config, "SCOPES_KEEP_LAST_POLICY", keep)
        GitPolicyFetcher.reset_caches()
        GitPolicyFetcher.source_backoff.clear()
        GitPolicyFetcher.started_from_disk_at = None
        self.git.forget()
        del self.store.reads[:]

    def ran_before(self, *scopes: Scope) -> None:
        """An earlier life, whose clients were told the heads of the scopes' branches."""
        for scope in scopes:
            self.store.scopes[scope.scope_id] = scope
        leader = self.starts("off")
        asyncio.run(leader.runs_pass())
        for scope in scopes:
            assert leader.told_ref(scope.scope_id) == self.serves(scope.scope_id)

    def clone(self, scope_id: str) -> Path:
        return GitPolicyFetcher.repo_clone_path(self.base_dir, self.store.scopes[scope_id].policy)

    def fetcher(self, scope_id: str) -> GitPolicyFetcher:
        return GitPolicyFetcher(self.base_dir, scope_id, self.store.scopes[scope_id].policy)

    def serves(self, scope_id: str) -> str:
        """The commit of the bundle that a client of the scope gets."""
        return self.fetcher(scope_id).make_bundle().hash


@pytest.fixture(autouse=True)
def _a_process_that_did_nothing_yet(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(GitPolicyFetcher, "started_from_disk_at", None)
    monkeypatch.setattr(required_clones, "_landed", set())
    monkeypatch.setattr(required_clones, "_stored", {})
    monkeypatch.setattr(required_clones, "_logged_missing", set())
    monkeypatch.setattr(required_clones, "_on_disk", {})
    monkeypatch.setattr(required_clones, "_scanned", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch) -> _Git:
    asked = _Git()
    real_clone, real_fetch = git_fetcher.cli_clone, git_fetcher.cli_fetch

    async def cli_clone(url: str, *args: Any, **kwargs: Any) -> None:
        asked.clones.append(url)
        if url in asked.down:
            kwargs["on_gone"](_OP_FAILED)
            raise asked.down[url]
        await real_clone(url, *args, **kwargs)

    async def cli_fetch(
        repo_path: Path, remote: str, source: GitPolicyScopeSource, **kwargs: Any
    ) -> None:
        asked.fetches.append(source.url)
        if source.url in asked.down:
            kwargs["on_gone"](_OP_FAILED)
            raise asked.down[source.url]
        await real_fetch(repo_path, remote, source, **kwargs)

    monkeypatch.setattr(git_fetcher, "cli_clone", cli_clone)
    monkeypatch.setattr(git_fetcher, "cli_fetch", cli_fetch)
    return asked


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git: _Git, no_redis: None) -> _Server:
    del no_redis  # requested for its setup only
    made = _Server(monkeypatch, tmp_path / "base", git)
    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)
    monkeypatch.setattr(task_module, "ScopeRepository", lambda _db: made.store)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(made.base_dir))
    # No repack at the end of a pass: these tests are not about it.
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    return made


def _gut(clone: Path) -> None:
    """Remove every object of the clone, as a disk that lost them; its refs stay."""
    objects = clone / ".git" / "objects"
    shutil.rmtree(objects)
    (objects / "pack").mkdir(parents=True)


def _lose_the_head_of_dev(clone: Path) -> None:
    """The clone's ref of ``dev`` names a commit that it does not have."""
    dev = clone / ".git" / "refs" / "remotes" / "origin" / "dev"
    dev.parent.mkdir(parents=True, exist_ok=True)
    dev.write_text(f"{'1' * 40}\n")


def _leave_half_made(clone: Path) -> None:
    """Leave of the clone what a process that died early in its first clone leaves."""
    shutil.rmtree(clone)
    pygit2.init_repository(str(clone)).free()


def _leave_what_a_killed_git_leaves(clone: Path) -> list[Path]:
    left = [
        clone / ".git" / "refs" / "remotes" / "origin" / "master.lock",
        clone / ".git" / "packed-refs.lock",
        clone / ".git" / "objects" / "pack" / "tmp_pack_Ab12Cd",
    ]
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    return left


def _started_from_disk(logs: CapturedRecords) -> list[str]:
    return [record["message"] for record in starting_with(logs.deployed, STARTING)]


# --- the preload ----------------------------------------------------------------------


@an_outage
def test_a_restart_during_an_outage_serves_its_clones_and_asks_no_git_host(
    server: _Server, git: _Git, git_origin: GitOrigin, outage: Exception
) -> None:
    """Two scopes share the clone, and each is served its own branch.

    Without the change the preload fetches, and waits for the host. A preload that walks the
    scopes reads each of them.
    """
    server.ran_before(
        git_scope("s0", git_origin.url, "master"), git_scope("s1", git_origin.url, "dev")
    )
    before = {scope_id: server.serves(scope_id) for scope_id in ("s0", "s1")}
    git.down[git_origin.url] = outage

    with capture_records() as logs:
        server.starts()

    assert git.clones == git.fetches == []
    assert server.store.reads == ["all"]
    assert {scope_id: server.serves(scope_id) for scope_id in ("s0", "s1")} == before
    assert before["s0"] != before["s1"]
    [line] = _started_from_disk(logs)
    assert "1 are served as they are" in line
    assert "0 are missing or damaged" in line
    assert starting_with(logs.deployed, UNKNOWN_AGE) == []


def test_redis_starts_from_the_disk_too(
    server: _Server, git: _Git, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With all that the copies in Redis need. Mutation: for ``disk`` alone, it fetches."""
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    before = server.serves("s0")
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", sealing_key("k1"))
    monkeypatch.setattr(opal_server_config, "SCOPES_REMOTE_CHECK_INTERVAL", 600.0)

    with capture_records() as logs:
        server.starts("redis")

    assert git.clones == git.fetches == []
    assert server.serves("s0") == before
    assert len(_started_from_disk(logs)) == 1


def test_with_the_setting_off_a_restart_fetches_before_it_ends(
    server: _Server, git: _Git, git_origin: GitOrigin
) -> None:
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    pushed = git_origin.commit()

    with capture_records() as logs:
        server.starts("off")

    assert git.fetches == [git_origin.url]
    assert server.serves("s0") == pushed
    assert _started_from_disk(logs) == []
    assert GitPolicyFetcher.started_from_disk_at is None


@pytest.mark.parametrize("orphan", [False, True], ids=["empty disk", "only an orphan"])
def test_a_new_server_clones_everything_before_its_preload_ends(
    server: _Server,
    git: _Git,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    orphan: bool,
) -> None:
    """Also what SCOPES_READY_REQUIRED_REPOS does not list: it has nothing to serve yet.

    A clone that no stored scope uses is nothing to start from. Without the rule only the required
    repository is cloned.
    """
    required, other, gone = (make_origin(tmp_path / name) for name in ("required", "other", "gone"))
    if orphan:
        server.ran_before(git_scope("deleted", gone.url, "master"))
        del server.store.scopes["deleted"]
    for scope_id, origin in (("s0", required), ("s1", other)):
        server.store.scopes[scope_id] = git_scope(scope_id, origin.url, "master")
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [required.url])

    with capture_records() as logs:
        server.starts()

    assert sorted(git.clones) == sorted([required.url, other.url])
    assert _started_from_disk(logs) == []


def test_a_restart_waits_only_for_the_missing_clones_of_required_repositories(
    server: _Server,
    git: _Git,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first pass clones the other one, and tells its scope's clients.

    Those of the required one come to the server once it is Ready, and get what the preload cloned.
    Without the list the preload makes both clones (the test below).
    """
    kept, required, other = (make_origin(tmp_path / name) for name in ("kept", "required", "other"))
    server.ran_before(git_scope("s0", kept.url, "master"))
    server.store.scopes["s1"] = git_scope("s1", required.url, "master")
    server.store.scopes["s2"] = git_scope("s2", other.url, "master")
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [required.url])

    leader = server.starts()

    assert git.clones == [required.url]
    assert git.fetches == []
    assert required_clones.missing(server.base_dir) == []

    asyncio.run(leader.runs_pass())

    assert git.clones == [required.url, other.url]
    assert leader.clients.notices == [("s2", server.serves("s2"))]


def test_without_a_list_a_restart_waits_for_every_missing_clone(
    server: _Server, git: _Git, tmp_path: Path, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """Two scopes on one missing clone cost one clone, and what is there is not fetched."""
    kept, first, second = (make_origin(tmp_path / name) for name in ("kept", "first", "second"))
    server.ran_before(git_scope("s0", kept.url, "master"))
    for scope_id, origin, branch in (
        ("s1", first, "master"),
        ("s2", first, "dev"),
        ("s3", second, "master"),
    ):
        server.store.scopes[scope_id] = git_scope(scope_id, origin.url, branch)

    with capture_records() as logs:
        server.starts()

    assert sorted(git.clones) == sorted([first.url, second.url])
    assert git.fetches == []
    [line] = _started_from_disk(logs)
    assert "1 are served as they are" in line
    assert "2 are missing or damaged, and 2 of those are cloned before" in line


@an_outage
def test_a_required_clone_that_cannot_be_made_does_not_keep_the_others_from_being_served(
    server: _Server,
    git: _Git,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    outage: Exception,
) -> None:
    """The preload ends after one try, and readiness goes on waiting for the missing clone.

    By the name that the clone has with the scope's credentials, which only the stored scope tells.
    """
    kept, required = (make_origin(tmp_path / name) for name in ("kept", "required"))
    server.ran_before(git_scope("s0", kept.url, "master"))
    head = server.serves("s0")
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_PER_CREDENTIALS", True)
    server.store.scopes["s1"] = Scope(
        scope_id="s1",
        policy=GitPolicyScopeSource(
            source_type="git",
            url=required.url,
            branch="master",
            auth=UserPassAuthData(username="u", password="p"),
        ),
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [required.url])
    git.down = {kept.url: outage, required.url: outage}

    server.starts()

    assert git.clones == [required.url]
    assert git.fetches == []
    assert server.serves("s0") == head
    assert required_clones.missing(server.base_dir) == [server.clone("s1").name]


@an_outage
def test_a_scope_stored_on_head_does_not_keep_its_clone_from_being_served(
    server: _Server, git: _Git, git_origin: GitOrigin, outage: Exception
) -> None:
    """Nor does the first pass take the clone away while the host is down.

    PUT /scopes refuses the name now, and earlier releases stored it. Mutation: a look at the ref
    itself, which names another ref and no commit, in either place takes the clone for damaged.
    """
    server.ran_before(
        git_scope("s0", git_origin.url, "HEAD"), git_scope("s1", git_origin.url, "dev")
    )
    before = {scope_id: server.serves(scope_id) for scope_id in ("s0", "s1")}
    git.down[git_origin.url] = outage

    leader = server.starts()

    assert git.clones == git.fetches == []

    asyncio.run(leader.runs_pass())

    assert git.clones == []
    assert {scope_id: server.serves(scope_id) for scope_id in ("s0", "s1")} == before


@pytest.mark.parametrize("branch", ["master", "HEAD"])
@pytest.mark.parametrize("damage", [_gut, _leave_half_made], ids=["objects gone", "half made"])
def test_a_damaged_clone_is_not_served_but_made_again(
    server: _Server,
    git: _Git,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    *,
    damage: Callable[[Path], None],
    branch: str,
) -> None:
    """Counted as one it can serve, the clone waits for the first pass, and its scope with it."""
    kept, damaged = (make_origin(tmp_path / name) for name in ("kept", "damaged"))
    server.ran_before(git_scope("s0", kept.url, "master"), git_scope("s1", damaged.url, branch))
    head = server.serves("s1")
    damage(server.clone("s1"))

    with capture_records() as logs:
        server.starts()

    assert git.clones == [damaged.url]
    assert git.fetches == []
    assert server.serves("s1") == head
    [line] = _started_from_disk(logs)
    assert "1 are served as they are" in line
    assert "1 are missing or damaged" in line


def test_a_clone_that_lost_the_head_of_one_of_its_scopes_branches_is_made_again(
    server: _Server, git: _Git, tmp_path: Path, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """The branch of the clone's first scope can be read, and that of its second one can't.

    A look at the first scope's branch only starts from the clone, and the second scope's clients
    get an error until the first pass. A sync of the first scope does not see the damage either: it
    fetches the clone, and leaves it as it is.
    """
    kept, damaged = (make_origin(tmp_path / name) for name in ("kept", "damaged"))
    server.ran_before(
        git_scope("s0", kept.url, "master"),
        git_scope("s1", damaged.url, "master"),
        git_scope("s2", damaged.url, "dev"),
    )
    head = server.serves("s2")
    _lose_the_head_of_dev(server.clone("s2"))

    server.starts()

    assert git.clones == [damaged.url]
    assert git.fetches == []
    assert server.serves("s2") == head


@an_outage
@pytest.mark.parametrize("alone", [False, True], ids=["beside a whole clone", "the only clone"])
def test_during_an_outage_a_clone_that_lost_one_branch_s_head_serves_the_others(
    server: _Server,
    git: _Git,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
    *,
    alone: bool,
    outage: Exception,
) -> None:
    """The server is ready with it, and keeps it through its first pass.

    Mutation: the clone is deleted before it is made again, and the server serves none of its
    scopes and does not get ready before the host is back.
    """
    damaged, kept = (make_origin(tmp_path / name) for name in ("damaged", "kept"))
    scopes = [git_scope("s0", damaged.url, "master"), git_scope("s1", damaged.url, "dev")]
    if not alone:
        scopes.append(git_scope("s2", kept.url, "master"))
    server.ran_before(*scopes)
    monkeypatch.setattr(opal_server_config, "SCOPES_READY_REQUIRED_REPOS", [damaged.url])
    head = server.serves("s0")
    _lose_the_head_of_dev(server.clone("s1"))
    git.down = {damaged.url: outage, kept.url: outage}

    leader = server.starts()

    # Alone, it is fetched first for s0, whose failure can back its host off.
    assert alone or git.clones == [damaged.url]
    assert required_clones.missing(server.base_dir) == []
    assert server.serves("s0") == head

    asyncio.run(leader.runs_pass())

    assert server.serves("s0") == head
    with pytest.raises(BranchHeadObjectMissingError):
        server.serves("s1")

    git.down.clear()
    asyncio.run(leader.refresh("s1"))

    assert {server.serves("s0"), server.serves("s1")} == {
        str(damaged.repo.references[f"refs/heads/{branch}"].target) for branch in ("master", "dev")
    }


def test_what_a_killed_git_left_in_a_clone_does_not_keep_it_from_being_served(
    server: _Server, git: _Git, git_origin: GitOrigin
) -> None:
    """The preload removes it, as at any start: a lock left there fails every later fetch."""
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    head = server.serves("s0")
    left = _leave_what_a_killed_git_leaves(server.clone("s0"))

    leader = server.starts()

    assert git.clones == git.fetches == []
    assert server.serves("s0") == head
    assert [path for path in left if path.exists()] == []

    pushed = git_origin.commit()
    asyncio.run(leader.runs_pass())

    assert leader.clients.notices == [("s0", pushed)]


def test_a_clone_on_which_an_op_hung_is_kept_and_the_log_says_so(
    server: _Server, git: _Git, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleted, as SCOPES_GIT_RECLONE_HUNG_ON_START asks, it leaves nothing to serve.

    The first fetch that works removes the marker.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", True)
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    head = server.serves("s0")
    _join_marker_threads()  # those of the fetches so far, which remove every marker
    marker = _mark(server.clone("s0"))

    with capture_records() as logs:
        leader = server.starts()

    assert git.clones == git.fetches == []
    assert server.serves("s0") == head
    assert marker.exists()
    warnings = [r["message"] for r in logs.deployed if r["level"].name == "WARNING"]
    assert [m for m in warnings if "OPAL_SCOPES_GIT_RECLONE_HUNG_ON_START is ignored" in m]

    asyncio.run(leader.runs_pass())
    _join_marker_threads()

    assert git.fetches == [git_origin.url]
    assert not marker.exists()


def test_a_restart_with_no_clone_it_can_serve_starts_as_a_new_server(
    server: _Server, git: _Git, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has nothing to start from: SCOPES_GIT_RECLONE_HUNG_ON_START is not ignored either."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_RECLONE_HUNG_ON_START", True)
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    head = server.serves("s0")
    _gut(server.clone("s0"))

    with capture_records() as logs:
        server.starts()

    assert git.clones == [git_origin.url]
    assert server.serves("s0") == head
    assert _started_from_disk(logs) == []
    assert [r for r in logs.emitted if "HUNG_ON_START is ignored" in r["message"]] == []


def test_a_clone_with_no_record_of_its_last_fetch_is_named_in_a_warning(
    server: _Server,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """How old its policy is cannot be told, so the log has to say that it is served."""
    dated, undated = (make_origin(tmp_path / name) for name in ("dated", "undated"))
    server.ran_before(git_scope("s0", dated.url, "master"), git_scope("s1", undated.url, "master"))
    (server.clone("s1") / ".git" / "FETCH_HEAD").unlink()
    fetched = (server.clone("s0") / ".git" / "FETCH_HEAD").stat().st_mtime
    monkeypatch.setattr(last_policy, "time", SimpleNamespace(time=lambda: fetched + 5400.0))

    with capture_records() as logs:
        server.starts()

    [line] = _started_from_disk(logs)
    assert "2 are served as they are" in line
    assert line.endswith("was fetched 1.5 hours ago")
    [warning] = starting_with(logs.deployed, UNKNOWN_AGE)
    assert warning["level"].name == "WARNING"
    assert server.clone("s1").name in warning["message"]
    assert server.clone("s0").name not in warning["message"]


def _put_in_the_place_of(taken: Path, other: Path) -> None:
    shutil.rmtree(taken)
    shutil.copytree(other, taken)


def _point_at_the_remote_of(taken: Path, other: Path) -> None:
    repo, of = pygit2.Repository(str(taken)), pygit2.Repository(str(other))
    url = of.remotes["origin"].url
    assert url is not None
    repo.remotes.set_url("origin", url)
    repo.free()
    of.free()


@pytest.mark.parametrize("swap", [_put_in_the_place_of, _point_at_the_remote_of])
def test_a_clone_of_another_repository_is_nothing_to_start_from(
    server: _Server,
    tmp_path: Path,
    make_origin: Callable[[Path], GitOrigin],
    swap: Callable[[Path, Path], None],
) -> None:
    """Started from, it would be another scope's policy."""
    one, other = (make_origin(tmp_path / name) for name in ("one", "other"))
    scopes = [git_scope("s0", one.url, "master"), git_scope("s1", other.url, "master")]
    server.ran_before(*scopes)
    swap(server.clone("s0"), server.clone("s1"))

    found = look_at_clones(
        server.base_dir, [(scope, GitPolicyFetcher.source_id(scope.policy)) for scope in scopes]
    )

    assert list(found.usable) == [server.clone("s1").name]
    assert [scope.scope_id for scope in found.to_clone] == ["s0"]


# --- the first pass, and after it ---------------------------------------------------------


def test_the_first_pass_brings_and_tells_what_was_pushed_while_the_server_was_down(
    server: _Server, git: _Git, git_origin: GitOrigin
) -> None:
    """Another server may have served a client the new commit already.

    Until the pass this one can tell that the client is ahead of its clone: the policy route then
    answers 503, and never the older policy.
    """
    server.ran_before(*(git_scope(s, git_origin.url, "master") for s in ("s0", "s1")))
    old = server.serves("s0")
    pushed = git_origin.commit()

    leader = server.starts()

    assert server.serves("s0") == old
    assert server.fetcher("s0").branch_behind(pushed)

    asyncio.run(leader.runs_pass())

    assert git.fetches == [git_origin.url]
    assert sorted(leader.clients.notices) == [("s0", pushed), ("s1", pushed)]
    assert server.serves("s0") == pushed
    assert not server.fetcher("s0").branch_behind(pushed)


@an_outage
def test_an_outage_that_outlasts_the_start_is_caught_up_with_when_it_ends(
    server: _Server, git: _Git, git_origin: GitOrigin, outage: Exception
) -> None:
    """The first pass tells nobody, and the leader fetches again without being asked."""
    server.ran_before(*(git_scope(s, git_origin.url, "master") for s in ("s0", "s1")))
    old = server.serves("s0")
    pushed = git_origin.commit()
    git.down[git_origin.url] = outage
    leader = server.starts()

    async def _the_outage_ends() -> None:
        clock = LoopClock()
        async with leader.trying_again():
            await leader.runs_pass()
            assert git_origin.url in git.fetches
            assert leader.clients.tries == []
            assert server.serves("s0") == old
            git.down.clear()
            clock.advance(RETRY_PACE[-1])
            await until(lambda: not leader.service.fetches)
            await until(lambda: not leader.service.owed)

    asyncio.run(_the_outage_ends())

    assert sorted(leader.clients.notices) == [("s0", pushed), ("s1", pushed)]


@an_outage
@pytest.mark.parametrize("moved", [False, True], ids=["same head", "new head"])
def test_a_scope_stored_while_the_server_was_down_is_told_nothing_before_a_fetch_works(
    server: _Server, git: _Git, git_origin: GitOrigin, outage: Exception, *, moved: bool
) -> None:
    """Its clients may have a newer commit, from another server: the clone's head is no news.

    Told as at a scope's first sync, they would hear of the old head. And a branch that was
    compared without these scopes has to be compared again although the fetch does not move it:
    else nobody tells them.
    """
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    for scope_id in ("s1", "s2"):
        server.store.scopes[scope_id] = git_scope(scope_id, git_origin.url, "master")
    head = git_origin.commit() if moved else server.serves("s0")
    git.down[git_origin.url] = outage
    leader = server.starts()

    async def _the_outage_ends() -> None:
        clock = LoopClock()
        async with leader.trying_again():
            await leader.runs_pass()
            assert leader.clients.tries == []
            assert not leader.service.owed
            assert [leader.told_ref(s) for s in ("s1", "s2")] == [None, None]
            git.down.clear()
            clock.advance(RETRY_PACE[-1])
            await until(lambda: not leader.service.fetches)
            await until(lambda: not leader.service.owed)

    asyncio.run(_the_outage_ends())

    told = ["s0", "s1", "s2"] if moved else ["s1", "s2"]
    assert sorted(leader.clients.notices) == [(scope_id, head) for scope_id in told]
    assert [leader.told_ref(s) for s in ("s0", "s1", "s2")] == [head] * 3


@an_outage
def test_a_commit_fetched_before_the_restart_and_told_to_nobody_is_told_during_the_outage(
    server: _Server, git: _Git, git_origin: GitOrigin, outage: Exception
) -> None:
    """The clone says what the clients were told, so its newer head is news for them.

    A start that tells nothing until a fetch works leaves them on the old policy for as long as
    the host is down, with the new one on the disk.
    """
    server.store.scopes["s0"] = git_scope("s0", git_origin.url, "master")
    earlier = server.starts("off")

    async def _stopped_before_it_told_the_commit() -> str:
        await earlier.runs_pass()
        pushed = git_origin.commit()
        earlier.clients.refuses = lambda _scope_id: True
        await earlier.runs_pass()
        return pushed

    pushed = asyncio.run(_stopped_before_it_told_the_commit())
    assert server.serves("s0") == pushed
    assert earlier.told_ref("s0") != pushed
    git.down[git_origin.url] = outage
    leader = server.starts()

    async def _tells() -> None:
        async with leader.telling_owed_scopes():
            await leader.runs_pass()
            await until(lambda: leader.clients.notices)
            await until(lambda: not leader.service.owed)

    asyncio.run(_tells())

    assert leader.clients.notices == [("s0", pushed)]
    assert leader.told_ref("s0") == pushed


@pytest.mark.usefixtures("keep_log_sinks")
def test_a_clone_the_preload_made_counts_as_read_from_the_remote(
    server: _Server, git: _Git, tmp_path: Path, make_origin: Callable[[Path], GitOrigin]
) -> None:
    """Its scopes are told although the host is gone again by the first pass.

    The preload syncs one of them, which has a record then. The leader is forked from a process
    that forgot its fetches (reset_caches): only the marks in the clone tell it. The start is the
    master's: counted from the worker's own, the clone is older than it.
    """
    kept, missing = (make_origin(tmp_path / name) for name in ("kept", "missing"))
    server.ran_before(git_scope("s0", kept.url, "master"))
    for scope_id in ("s1", "s2"):
        server.store.scopes[scope_id] = git_scope(scope_id, missing.url, "master")
    leader = server.starts()
    server.starts_a_worker()
    git.down = {kept.url: REFUSED, missing.url: REFUSED}

    async def _tells() -> None:
        async with leader.telling_owed_scopes():
            await leader.runs_pass()
            await until(lambda: leader.clients.notices)
            await until(lambda: not leader.service.owed)

    asyncio.run(_tells())

    assert git.clones == [missing.url]
    assert leader.clients.notices == [("s2", server.serves("s2"))]


@an_outage
@pytest.mark.usefixtures("keep_log_sinks")
def test_without_a_preload_a_policy_request_that_cannot_fetch_tells_nobody_the_old_head(
    server: _Server, git: _Git, git_origin: GitOrigin, outage: Exception
) -> None:
    """A request can ask for a fetch as soon as the leader listens, before its first pass.

    Only the start of the worker comes before that. Noted later than there, the sync takes the
    head on the disk for news: after a fetch that found no address it looks at the clone.
    """
    server.ran_before(git_scope("s0", git_origin.url, "master"))
    server.store.scopes["s1"] = git_scope("s1", git_origin.url, "master")
    head = server.serves("s0")
    git.down[git_origin.url] = outage
    leader = server.starts_without_a_preload()

    async def _a_client_asks_twice() -> None:
        await leader.refresh("s1", fresh_within=10.0)
        assert git_origin.url in git.fetches
        assert leader.clients.tries == []
        assert leader.told_ref("s1") is None
        git.down.clear()
        await leader.refresh("s1", fresh_within=10.0)

    asyncio.run(_a_client_asks_twice())

    assert leader.clients.notices == [("s1", head)]
    assert leader.told_ref("s1") == head


@pytest.mark.parametrize(
    ("brought", "expected"),
    [
        pytest.param("nothing", False, id="nothing"),
        pytest.param("before", False, id="a fetch before the start"),
        pytest.param("another branch", False, id="another branch"),
        pytest.param("failed", False, id="a fetch that failed"),
        pytest.param("branch", True, id="the branch"),
        pytest.param("every branch", True, id="every branch"),
    ],
)
def test_which_fetches_count_as_a_read_since_the_start(
    tmp_path: Path, *, brought: str, expected: bool
) -> None:
    """What the process itself remembers: there are no marks in this clone."""
    clone = tmp_path / "clone"
    start = dt.datetime.now(dt.UTC)
    before, after = start - dt.timedelta(seconds=1), start + dt.timedelta(seconds=1)
    GitPolicyFetcher.started_from_disk_at = start
    if brought == "before":
        GitPolicyFetcher.repos_last_fetched[clone.name] = before
        GitPolicyFetcher.branch_attempts[clone.name] = {"master": (before, True)}
    elif brought == "another branch":
        GitPolicyFetcher.branch_attempts[clone.name] = {"dev": (after, True)}
    elif brought == "failed":
        GitPolicyFetcher.branch_attempts[clone.name] = {"master": (after, False)}
    elif brought == "branch":
        GitPolicyFetcher.branch_attempts[clone.name] = {"master": (after, True)}
    elif brought == "every branch":
        GitPolicyFetcher.repos_last_fetched[clone.name] = after

    assert GitPolicyFetcher.read_since_start(clone, "master") is expected


def test_without_a_start_from_the_disk_every_head_counts_as_read(tmp_path: Path) -> None:
    """With the setting off a scope's first sync tells what the clone holds, as before."""
    assert GitPolicyFetcher.read_since_start(tmp_path / "clone", "master")
