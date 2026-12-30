"""The index of the clone and branch each stored scope is on."""

from collections.abc import Collection

from opal_server.scopes.branches import TrackedBranches


def _on(
    tracked: TrackedBranches, source_id: str, asked: Collection[str] | None = None
) -> dict[str, list[str]]:
    return {branch: list(ids) for branch, ids in tracked.on(source_id, asked).items()}


def test_a_scope_is_on_the_branch_it_was_noted_with_last() -> None:
    tracked = TrackedBranches()
    tracked.note("s1", "repo-a", "main")
    tracked.note("s2", "repo-a", "main")
    assert tracked.rank("s1") == 2

    tracked.note("s1", "repo-b", "dev")
    assert _on(tracked, "repo-a") == {"main": ["s2"]}
    assert _on(tracked, "repo-b") == {"dev": ["s1"]}
    assert tracked.source_of("s1") == "repo-b"
    assert (tracked.rank("s1"), tracked.rank("s2")) == (1, 1)

    tracked.forget("s1")
    tracked.forget("s1")
    assert _on(tracked, "repo-b") == {}
    assert tracked.source_of("s1") is None
    assert tracked.rank("s1") == 0


def test_a_fetch_brings_the_branches_whose_names_start_with_one_it_asked_for() -> None:
    tracked = TrackedBranches()
    for branch in ("release", "release-2", "main"):
        tracked.note(branch, "repo", branch)
    assert set(tracked.on("repo", {"release"})) == {"release", "release-2"}
    assert set(tracked.on("repo", {"release-2"})) == {"release-2"}
    assert set(tracked.on("repo")) == {"release", "release-2", "main"}
    assert _on(tracked, "another") == {}


def test_a_full_read_replaces_what_was_noted_before_it() -> None:
    tracked = TrackedBranches()
    tracked.note("gone", "repo", "main")
    tracked.note("moved", "repo", "main")
    before = tracked.mark()
    tracked.replace([("moved", "repo", "dev"), ("s", "repo", "main")], since=before)
    assert _on(tracked, "repo") == {"dev": ["moved"], "main": ["s"]}


def test_a_full_read_leaves_what_was_noted_while_it_ran() -> None:
    """The read may have seen the scope before it was stored, or before it moved."""
    tracked = TrackedBranches()
    tracked.note("moved", "repo", "main")
    tracked.note("same", "repo", "main")
    before = tracked.mark()
    tracked.note("new", "repo", "main")
    tracked.note("moved", "repo", "dev")
    tracked.note("same", "repo", "main")
    tracked.replace([("moved", "repo", "main")], since=before)
    assert _on(tracked, "repo") == {"main": ["same", "new"], "dev": ["moved"]}
