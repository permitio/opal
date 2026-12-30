"""The index of the clone and branch each stored scope is on."""

from collections.abc import Collection

from opal_server.scopes.branches import TrackedBranches

# What a scope's bundle is filtered by, where a test does not care.
_ALL = "all"


def _on(
    tracked: TrackedBranches, source_id: str, asked: Collection[str] | None = None
) -> dict[str, list[str]]:
    return {branch: list(ids) for branch, ids in tracked.on(source_id, asked).items()}


def test_a_scope_is_on_the_branch_it_was_noted_with_last() -> None:
    tracked = TrackedBranches()
    tracked.note("s1", "repo-a", "main", _ALL)
    tracked.note("s2", "repo-a", "main", _ALL)
    assert tracked.rank("s1") == 2

    tracked.note("s1", "repo-b", "dev", _ALL)
    assert _on(tracked, "repo-a") == {"main": ["s2"]}
    assert _on(tracked, "repo-b") == {"dev": ["s1"]}
    assert tracked.source_of("s1") == "repo-b"
    assert tracked.place_of("s1") == ("repo-b", "dev")
    assert (tracked.rank("s1"), tracked.rank("s2")) == (1, 1)

    tracked.forget("s1")
    tracked.forget("s1")
    assert _on(tracked, "repo-b") == {}
    assert tracked.source_of("s1") is None
    assert tracked.place_of("s1") is None
    assert tracked.rank("s1") == 0
    assert [tracked.has(*place) for place in (("repo-a", "main"), ("repo-b", "dev"))] == [
        True,
        False,
    ]


def test_a_fetch_brings_the_branches_whose_names_start_with_one_it_asked_for() -> None:
    tracked = TrackedBranches()
    for branch in ("release", "release-2", "main"):
        tracked.note(branch, "repo", branch, _ALL)
    assert set(tracked.on("repo", {"release"})) == {"release", "release-2"}
    assert set(tracked.on("repo", {"release-2"})) == {"release-2"}
    assert set(tracked.on("repo")) == {"release", "release-2", "main"}
    assert _on(tracked, "another") == {}


def test_a_full_read_replaces_what_was_noted_before_it() -> None:
    tracked = TrackedBranches()
    tracked.note("gone", "repo", "main", _ALL)
    tracked.note("moved", "repo", "main", _ALL)
    before = tracked.mark()
    tracked.replace(
        [("moved", "repo", "dev", _ALL, False), ("s", "repo", "main", _ALL, False)], since=before
    )
    assert _on(tracked, "repo") == {"dev": ["moved"], "main": ["s"]}


def test_a_full_read_leaves_what_was_noted_while_it_ran() -> None:
    """The read may have seen the scope before it was stored, or before it moved."""
    tracked = TrackedBranches()
    tracked.note("moved", "repo", "main", _ALL)
    tracked.note("same", "repo", "main", _ALL)
    before = tracked.mark()
    tracked.note("new", "repo", "main", _ALL)
    tracked.note("moved", "repo", "dev", _ALL)
    tracked.note("same", "repo", "main", _ALL)
    tracked.replace([("moved", "repo", "main", _ALL, False)], since=before)
    assert _on(tracked, "repo") == {"main": ["same", "new"], "dev": ["moved"]}


def test_a_scope_is_polled_as_its_record_said_last() -> None:
    """Mutation: keeping what a scope on the same branch was noted with first fails here."""
    tracked = TrackedBranches()
    tracked.note("starts", "repo", "main", _ALL)
    tracked.note("stops", "repo", "main", _ALL, polled=True)
    tracked.note("polled", "repo", "main", _ALL, polled=True)
    assert tracked.polled() == ["stops", "polled"]

    tracked.note("starts", "repo", "main", _ALL, polled=True)
    tracked.note("stops", "repo", "main", _ALL)
    assert tracked.polled() == ["starts", "polled"]

    before = tracked.mark()
    tracked.replace(
        [("starts", "repo", "main", _ALL, False), ("new", "repo", "dev", _ALL, True)], since=before
    )
    assert tracked.polled() == ["new"]
    assert tracked.count() == 2


def test_a_read_of_some_scopes_forgets_only_those_it_asked_for() -> None:
    """It says nothing of another scope.

    Mutation: forgetting every scope the read did not find, as a full read does, fails here.
    """
    tracked = TrackedBranches()
    for scope_id in ("moved", "gone", "other"):
        tracked.note(scope_id, "repo", "main", _ALL, polled=scope_id != "other")
    before = tracked.mark()
    tracked.replace(
        [("moved", "repo", "dev", _ALL, True)], since=before, asked=["moved", "gone", "unknown"]
    )
    assert _on(tracked, "repo") == {"dev": ["moved"], "main": ["other"]}
    assert tracked.count() == 2


def test_a_read_of_some_scopes_leaves_what_was_noted_while_it_ran() -> None:
    """A scope deleted before the read reached it, and stored again since, is there."""
    tracked = TrackedBranches()
    tracked.note("again", "repo", "main", _ALL, polled=True)
    tracked.note("moved", "repo", "main", _ALL, polled=True)
    before = tracked.mark()
    tracked.note("again", "repo", "main", _ALL, polled=True)
    tracked.note("moved", "repo", "dev", _ALL, polled=True)
    tracked.replace([("moved", "repo", "main", _ALL, True)], since=before, asked=["again", "moved"])
    assert _on(tracked, "repo") == {"main": ["again"], "dev": ["moved"]}


def test_the_scopes_of_a_branch_are_told_apart_by_their_filters() -> None:
    """Those with the same ones get the same bundle. A scope's filters can change on its branch.

    Mutation: a ``note`` that returns early for a scope that is still on its branch, without
    taking its filters over, has s2 among the scopes of the old ones.
    """
    tracked = TrackedBranches()
    tracked.note("s1", "repo", "main", "rego")
    tracked.note("s2", "repo", "main", "rego")
    tracked.note("s3", "repo", "main", "json")
    tracked.note("s4", "repo", "dev", "rego")
    assert tracked.by_filters("repo", "main") == {"rego": ["s1", "s2"], "json": ["s3"]}

    tracked.note("s2", "repo", "main", "json")
    assert tracked.by_filters("repo", "main") == {"rego": ["s1"], "json": ["s2", "s3"]}

    tracked.replace([("s1", "repo", "main", "json", False)], since=tracked.mark())
    assert tracked.by_filters("repo", "main") == {"json": ["s1"]}
    assert tracked.by_filters("repo", "gone") == {}
    assert tracked.by_filters("another", "main") == {}
