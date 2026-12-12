"""Scope sources are fetched with git only: OPAL_SCOPES_GIT_FETCH_WITH_CLI
and OPAL_SCOPES_REPO_CLONES_SHARDS are no longer read.

A scopes server whose environment still sets the first to a false value, or
the second above 1, says so in one WARNING at start, once per process, and
fetches with git, one clone per repository, all the same.

pygit2 works on the clone on disk only: nothing in opal_server or opal_common
clones, fetches, sends refs, lists a remote's refs or connects through it, so
the libgit2 and libssh2 it bundles never open a connection; and the libgit2
it bundles is 1.9.7 or later. The server image runs this file too, so both
hold for the pygit2 it ships.
"""

import ast
import os
from pathlib import Path
from types import ModuleType
from typing import Callable, Iterator, List

import opal_common
import opal_server
import pygit2
import pytest
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_server import git_cli
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import validate_git_cli_settings
from opal_server.git_fetcher import GitPolicyFetcher, PolicyFetcherCallbacks

_FETCH_WITH_CLI = "OPAL_SCOPES_GIT_FETCH_WITH_CLI"
_SHARDS = "OPAL_SCOPES_REPO_CLONES_SHARDS"


@pytest.fixture(autouse=True)
def _scopes_server(monkeypatch):
    """Scopes on, fresh fetcher state, neither variable set, and no process
    that has given the WARNING yet."""
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.delenv(_FETCH_WITH_CLI, raising=False)
    monkeypatch.delenv(_SHARDS, raising=False)
    monkeypatch.setattr(git_cli, "_removed_settings_warned_pids", set())
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


@pytest.fixture
def warnings() -> Callable[[], List[str]]:
    records: List[str] = []
    sink = logger.add(
        lambda m: records.append(m.record["message"]),
        level="WARNING",
        filter=lambda r: r["level"].name == "WARNING",
    )
    yield lambda: list(records)
    logger.remove(sink)


def _start_with_the_environment(monkeypatch) -> None:
    """What a server started now reads: every setting the environment sets,
    read as a fresh config reads it, then the start-up check of the scope git
    settings, run twice (the pre-fork preload and the worker of one
    process)."""
    fresh = OpalServerConfig(prefix="OPAL_")
    for name, entry in fresh.entries.items():
        if f"OPAL_{entry.key}" in os.environ:
            monkeypatch.setattr(opal_server_config, name, getattr(fresh, name))
    validate_git_cli_settings()
    validate_git_cli_settings()


def _source(url: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=NoAuthData(auth_type="none")
    )


def _named(lines: List[str], variable: str) -> List[str]:
    return [line for line in lines if variable in line]


@pytest.mark.parametrize("value", ["false", "0", "No", " off "])
@pytest.mark.asyncio
async def test_a_false_fetch_with_cli_is_named_once_and_a_sync_runs_git(
    value, monkeypatch, warnings, git_origin, tmp_path
):
    monkeypatch.setenv(_FETCH_WITH_CLI, value)

    _start_with_the_environment(monkeypatch)
    source = _source(git_origin.url)
    fetcher = GitPolicyFetcher(
        tmp_path, "scope-1", source, callbacks=PolicyFetcherCallbacks()
    )
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    clone = GitPolicyFetcher.repo_clone_path(tmp_path, source)
    # git clones with no checkout; a libgit2 clone checks the branch out.
    assert sorted(os.listdir(clone)) == [".git"]
    assert fetcher.has_branch_ref()
    [line] = _named(warnings(), _FETCH_WITH_CLI)
    assert "no longer read" in line
    assert "fetched with git" in line
    assert _SHARDS not in line


@pytest.mark.parametrize("shards", ["2", "3", " 16 "])
def test_shards_above_1_are_named_in_the_same_one_warning(
    shards, monkeypatch, warnings
):
    monkeypatch.setenv(_FETCH_WITH_CLI, "false")
    monkeypatch.setenv(_SHARDS, shards)

    _start_with_the_environment(monkeypatch)

    [line] = [w for w in warnings() if "no longer read" in w]
    assert _FETCH_WITH_CLI in line
    assert f"{_SHARDS}={shards.strip()}" in line
    assert "one clone per repository" in line


def test_shards_above_1_alone_are_named(monkeypatch, warnings):
    monkeypatch.setenv(_SHARDS, "3")

    _start_with_the_environment(monkeypatch)

    [line] = [w for w in warnings() if "no longer read" in w]
    assert f"{_SHARDS}=3" in line
    assert _FETCH_WITH_CLI not in line


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {_FETCH_WITH_CLI: "true"},
        {_FETCH_WITH_CLI: "maybe"},
        {_SHARDS: "1"},
        {_SHARDS: "0"},
        {_SHARDS: "three"},
        {_FETCH_WITH_CLI: "true", _SHARDS: "1"},
    ],
    ids=[
        "unset",
        "true",
        "not-a-boolean",
        "1-shard",
        "0-shards",
        "not-a-number",
        "both-noops",
    ],
)
def test_what_changes_nothing_is_not_warned_about(environment, monkeypatch, warnings):
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)

    _start_with_the_environment(monkeypatch)

    assert not _named(warnings(), _FETCH_WITH_CLI)
    assert not _named(warnings(), _SHARDS)


def test_a_server_without_scopes_says_nothing(monkeypatch, warnings):
    monkeypatch.setenv(_FETCH_WITH_CLI, "false")
    monkeypatch.setenv(_SHARDS, "3")
    monkeypatch.setattr(opal_server_config, "SCOPES", False)

    _start_with_the_environment(monkeypatch)

    assert not [w for w in warnings() if "no longer read" in w]


def test_the_settings_are_gone_from_the_config():
    config = OpalServerConfig(prefix="OPAL_UNSET_FOR_DEFAULTS_")

    assert "SCOPES_GIT_FETCH_WITH_CLI" not in config.entries
    assert "SCOPES_REPO_CLONES_SHARDS" not in config.entries


def test_every_branch_of_a_url_maps_to_its_one_clone():
    ids = {
        GitPolicyFetcher.source_id(
            GitPolicyScopeSource(
                source_type="git",
                url="https://h.example/r.git",
                branch=f"b{i}",
                auth=NoAuthData(auth_type="none"),
            )
        )
        for i in range(64)
    }

    assert len(ids) == 1
    assert Path(ids.pop()).name.endswith("-0")
    assert GitPolicyFetcher.repo_source_ids("https://h.example/r.git") == [
        f"{GitPolicyFetcher.repo_hash('https://h.example/r.git')}-0"
    ]


# The libgit2 that pygit2 1.21.0 bundles.
_LIBGIT2_FLOOR = (1, 9, 7)

# What pygit2 has only for reaching a remote: a clone, and the callbacks that
# carry a connection's credentials and host key check.
_NETWORK_NAMES = frozenset({"clone_repository", "RemoteCallbacks"})

# The methods of a Remote that connect to it (ls_remotes is list_heads' older
# name), and a repository's submodules, whose add and update clone.
_NETWORK_ATTRIBUTES = frozenset(
    {"fetch", "push", "ls_remotes", "list_heads", "connect", "submodules"}
)


def _from_pygit2(node: ast.ImportFrom) -> bool:
    return node.level == 0 and (node.module or "").split(".")[0] == "pygit2"


def _imports_pygit2(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] == "pygit2" for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and _from_pygit2(node):
            return True
    return False


def _pygit2_network_uses(source: str, filename: str) -> List[str]:
    """Each place in ``source`` where pygit2 could reach a remote, as
    ``<filename>:<line>: <name>``.

    Only a module that imports pygit2 is looked at; OPAL's other fetch and
    connect calls are its data fetchers', its broadcaster's and GitPython's
    (which runs git). In it, an attribute with one of the names counts,
    called or not (a Remote's fetch can be handed to an executor), whatever
    it is read from: a walk cannot tell a Remote from another object.
    """
    tree = ast.parse(source, filename)
    if not _imports_pygit2(tree):
        return []
    uses: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and _from_pygit2(node):
            names = [a.name for a in node.names if a.name in _NETWORK_NAMES | {"*"}]
        elif isinstance(node, ast.Attribute) and (
            node.attr in _NETWORK_NAMES | _NETWORK_ATTRIBUTES
        ):
            names = [node.attr]
        else:
            continue
        uses.extend(f"{filename}:{node.lineno}: {name}" for name in names)
    return uses


def _package_modules(package: ModuleType) -> Iterator[Path]:
    """The package's modules, its tests left out: the server runs none of
    them."""
    root = Path(package.__file__).parent
    for path in sorted(root.rglob("*.py")):
        if "tests" not in path.relative_to(root).parts:
            yield path


def test_pygit2_bundles_libgit2_1_9_7_or_later():
    floor = ".".join(str(part) for part in _LIBGIT2_FLOOR)

    assert pygit2.LIBGIT2_VER >= _LIBGIT2_FLOOR, (
        f"pygit2 {pygit2.__version__} bundles libgit2 {pygit2.LIBGIT2_VERSION}, "
        f"older than {floor}: pin a pygit2 that bundles libgit2 {floor} or later "
        "in packages/opal-server/requirements.txt and docker/lock/requirements.txt"
    )


def test_opal_opens_no_connection_through_pygit2():
    walked: List[str] = []
    uses: List[str] = []
    for package in (opal_server, opal_common):
        root = Path(package.__file__).parent
        for path in _package_modules(package):
            name = f"{package.__name__}/{path.relative_to(root)}"
            walked.append(name)
            uses += _pygit2_network_uses(path.read_text(encoding="utf-8"), name)

    # The walk read the modules that use pygit2 the most.
    assert {"opal_server/git_cli.py", "opal_server/git_fetcher.py"} <= set(walked)
    assert not uses, (
        "OPAL fetches with git (opal_server.git_cli) and reads the clone on disk "
        "with pygit2, so the libgit2 and libssh2 pygit2 bundles never connect. "
        "Reaching a remote through pygit2 at:\n" + "\n".join(uses)
    )


@pytest.mark.parametrize(
    "source",
    [
        "import pygit2\npygit2.clone_repository(url, path)",
        "from pygit2 import clone_repository",
        "from pygit2 import *",
        "import pygit2 as git2\ngit2.callbacks.RemoteCallbacks(credentials=key)",
        "from pygit2.callbacks import RemoteCallbacks as Callbacks",
        "from pygit2 import Repository\nRepository(path).remotes['origin'].fetch()",
        "import pygit2\nremote.push(['refs/heads/main'])",
        "import pygit2\nremote.ls_remotes()",
        "import pygit2\nremote.list_heads()",
        "import pygit2\nremote.connect()",
        "import pygit2\nloop.run_in_executor(None, remote.fetch)",
        "import pygit2.remotes\nrepo.submodules.update()",
        "def sync(path):\n    import pygit2\n    pygit2.Repository(path).remotes[0].fetch()",
    ],
    ids=[
        "clone_repository",
        "import-clone_repository",
        "import-star",
        "RemoteCallbacks",
        "import-RemoteCallbacks",
        "fetch",
        "push",
        "ls_remotes",
        "list_heads",
        "connect",
        "fetch-handed-on",
        "submodule-update",
        "import-in-a-function",
    ],
)
def test_the_walk_finds_each_way_to_a_remote(source):
    assert _pygit2_network_uses(source, "module.py")


@pytest.mark.parametrize(
    "source",
    [
        "import pygit2\nrepo = pygit2.Repository(path)\nremote = repo.remotes['origin']\n"
        "url, specs = remote.url, remote.fetch_refspecs\n"
        "repo.remotes.set_url('origin', url)",
        "from git import Repo\nRepo(path).remotes.origin.fetch()",
        "fetcher.fetch(url)\nbroadcaster.connect()",
    ],
    ids=["local-remote-config", "gitpython", "no-pygit2"],
)
def test_the_walk_passes_local_reads_and_other_fetches(source):
    assert _pygit2_network_uses(source, "module.py") == []
