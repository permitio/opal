"""GET /scopes/summary: the stored scopes in short, each with the commit of its branch.

The commit is the head of the scope's branch in this server's clone, which a
bundle would be made of: nothing is fetched, and another server may be at
another one. Nothing of a scope's data entries or credentials is shown, and
nothing git says.
"""

from collections import defaultdict
from contextlib import suppress
from typing import TYPE_CHECKING

import pygit2
from opal_common.http_utils import redact_url
from opal_common.schemas.scopes import ScopeSummary, ScopeSummaryPage
from opal_server.git_fetcher import (
    GitPolicyFetcher,
    _served_clone_problem,
    remote_branch_commit,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from opal_server.scopes.scope_repository import ScopePage

# How many scopes a page holds at most, and unless the caller asks for fewer.
SUMMARY_PAGE_SIZE = 1000


def _branch_heads(clone: Path, branches: Iterable[str]) -> dict[str, str]:
    """The commit each of ``branches`` is at in ``clone``, read with one handle.

    A branch without one is left out: the clone is not there yet or is not
    served (``clone_id_problem``), it has no such branch, or the commit cannot
    be read. The scope's sync and its policy route report which of them it is.
    """
    heads: dict[str, str] = {}
    if _served_clone_problem(clone) is not None:
        return heads
    # A handle of its own: the cached one may be freed meanwhile by a purge.
    try:
        repo = pygit2.Repository(str(clone))
    except pygit2.GitError:
        return heads
    try:
        for branch in branches:
            with suppress(KeyError, ValueError, pygit2.GitError):
                heads[branch] = str(remote_branch_commit(repo, "origin", branch).id)
    finally:
        repo.free()
    return heads


def summarize(page: ScopePage, base_dir: Path) -> ScopeSummaryPage:
    """The answer of GET /scopes/summary for ``page``.

    It reads the clones' directories: run it on a thread. Each clone is opened
    once and each branch looked up once, however many of the scopes share them.

    Args:
        page: The scopes to list, their clone ids computed.
        base_dir: BASE_DIR, whose git_sources directory holds the clones.

    Returns:
        The answer.
    """
    clones = [GitPolicyFetcher.repo_clone_path(base_dir, s.policy) for s in page.scopes]
    branches: dict[Path, set[str]] = defaultdict(set)
    for scope, clone in zip(page.scopes, clones, strict=True):
        branches[clone].add(scope.policy.branch)
    heads = {clone: _branch_heads(clone, names) for clone, names in branches.items()}
    return ScopeSummaryPage(
        scopes=[
            ScopeSummary(
                scope_id=scope.scope_id,
                url=redact_url(scope.policy.url),
                branch=scope.policy.branch,
                revision=scope.revision,
                commit=heads[clone].get(scope.policy.branch),
            )
            for scope, clone in zip(page.scopes, clones, strict=True)
        ],
        unreadable=page.unreadable,
        next=page.next,
    )
