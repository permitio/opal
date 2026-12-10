"""Clones for tests to start from: one made by git and laid out as the
scopes fetcher lays out its clones (a ``.git`` directory and no worktree
checked out), the layout of the refs of a clone an earlier release made, and
an empty clone where a scope fetcher looks for its source's."""

import shutil
import subprocess
from functools import partial
from pathlib import Path

import pygit2
from opal_server.git_cli import cli_clone, write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher

# Taken at import: tests put a git of their own first on PATH, or a stand-in
# in subprocess.Popen's place, for the git ops they test, not for the clone
# they start from.
_GIT = shutil.which("git") or "git"
_POPEN = subprocess.Popen


def git_clone(url: str, dest: Path) -> None:
    """Clone ``url`` to ``dest`` with git.

    The repo-root conftest keeps every git config of the machine out.

    Raises:
        subprocess.CalledProcessError: git failed; its stderr is on the error.
    """
    args = [_GIT, "clone", "--quiet", "--no-checkout", "--", url, str(dest)]
    with _POPEN(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    ) as git:
        _, stderr = git.communicate()
    if git.returncode != 0:
        raise subprocess.CalledProcessError(git.returncode, args, stderr=stderr)


def unpack_refs(git_dir: Path) -> None:
    """Move every ref of ``git_dir``'s packed-refs into a file of its own, and
    remove packed-refs: how an earlier release, which cloned with libgit2,
    left a clone's refs until its first repack."""
    packed = git_dir / "packed-refs"
    for line in packed.read_text().splitlines():
        if line.startswith(("#", "^")):
            continue
        oid, name = line.split(" ", 1)
        loose = git_dir / name
        loose.parent.mkdir(parents=True, exist_ok=True)
        loose.write_text(f"{oid}\n")
    packed.unlink()


def empty_scope_clone(fetcher: GitPolicyFetcher) -> None:
    """A clone with no commit where ``fetcher`` looks for its source's,
    recorded as this server records the clones it made, so that a sync of it
    fetches rather than clones again."""
    path = fetcher._repo_path
    repo = pygit2.init_repository(str(path))
    try:
        repo.remotes.create(fetcher._remote, fetcher._source.url)
        repo.config["opal.cloned"] = True
    finally:
        repo.free()
    write_clone_id_marker(path / ".git", path.name)


def land_git_op(op: partial) -> None:
    """What a scope fetcher's git op (``op``, as run_git_cli_op is given it)
    leaves when it succeeds: for a clone, a clone with no commit of its
    source; for a fetch, nothing new. For tests that stand in for git."""
    if op.func is cli_clone:
        url, path = op.args[0], op.args[1]
        repo = pygit2.init_repository(str(path))
        try:
            repo.remotes.create(op.keywords["remote"], url)
        finally:
            repo.free()
