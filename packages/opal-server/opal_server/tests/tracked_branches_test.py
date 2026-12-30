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
    tracked.replace([("moved", "repo", "dev", False), ("s", "repo", "main", False)], since=before)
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
    tracked.replace([("moved", "repo", "main", False)], since=before)
    assert _on(tracked, "repo") == {"main": ["same", "new"], "dev": ["moved"]}


def test_a_scope_is_polled_as_its_record_said_last() -> None:
    """Mutation: keeping what a scope on the same branch was noted with first fails here."""
    tracked = TrackedBranches()
    tracked.note("starts", "repo", "main")
    tracked.note("stops", "repo", "main", polled=True)
    tracked.note("polled", "repo", "main", polled=True)
    assert tracked.polled() == ["stops", "polled"]

    tracked.note("starts", "repo", "main", polled=True)
    tracked.note("stops", "repo", "main")
    assert tracked.polled() == ["starts", "polled"]

    before = tracked.mark()
    tracked.replace([("starts", "repo", "main", False), ("new", "repo", "dev", True)], since=before)
    assert tracked.polled() == ["new"]
    assert tracked.count() == 2


def test_a_read_of_some_scopes_forgets_only_those_it_asked_for() -> None:
    """It says nothing of another scope.

    Mutation: forgetting every scope the read did not find, as a full read does, fails here.
    """
    tracked = TrackedBranches()
    for scope_id in ("moved", "gone", "other"):
        tracked.note(scope_id, "repo", "main", polled=scope_id != "other")
    before = tracked.mark()
    tracked.replace(
        [("moved", "repo", "dev", True)], since=before, asked=["moved", "gone", "unknown"]
    )
    assert _on(tracked, "repo") == {"dev": ["moved"], "main": ["other"]}
    assert tracked.count() == 2


def test_a_read_of_some_scopes_leaves_what_was_noted_while_it_ran() -> None:
    """A scope deleted before the read reached it, and stored again since, is there."""
    tracked = TrackedBranches()
    tracked.note("again", "repo", "main", polled=True)
    tracked.note("moved", "repo", "main", polled=True)
    before = tracked.mark()
    tracked.note("again", "repo", "main", polled=True)
    tracked.note("moved", "repo", "dev", polled=True)
    tracked.replace([("moved", "repo", "main", True)], since=before, asked=["again", "moved"])
    assert _on(tracked, "repo") == {"main": ["again"], "dev": ["moved"]}
