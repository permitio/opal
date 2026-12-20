"""Refs that git cannot hold beside each other: ``release`` and ``release/1.0``.

Once a remote has deleted one and made the other, git cannot fetch the new one
into a clone that holds the old one, until the old one is removed from it.
"""

from collections.abc import (  # inspect.signature evaluates annotations
    Iterable,  # noqa: TC003  # see above
    Sequence,  # noqa: TC003  # see above
)

#: git's exit status for a fetch that ran to its end and could not write every
#: ref: one that clashes with a ref the clone holds, or whose lock is taken. A
#: fetch git could not make or finish (no connection, no such repository or
#: branch, a refused credential) ends with 128.
REFS_NOT_WRITTEN = 1
# How many branches a log line names.
_LOGGED_BRANCHES = 10


def folders_of(ref: str) -> list[str]:
    """Return every folder ``ref`` is in: refs/a and refs, for refs/a/b."""
    folders = []
    while "/" in ref:
        ref = ref.rpartition("/")[0]
        folders.append(ref)
    return folders


def refs_in_the_way(ref: str, refs: Iterable[str]) -> list[str]:
    """Return those of ``refs`` that git cannot hold beside ``ref``.

    They are the folders ``ref`` is in, and the refs in the folder ``ref``.
    """
    folders = folders_of(ref)
    return [name for name in refs if name in folders or name.startswith(f"{ref}/")]


def branches_to_log(branches: Sequence[str]) -> str:
    """Return the names of ``branches`` for a log line: the first ones, when they are many."""
    named = ", ".join(branches[:_LOGGED_BRANCHES])
    if len(branches) > _LOGGED_BRANCHES:
        named += f" and {len(branches) - _LOGGED_BRANCHES} more"
    return named
