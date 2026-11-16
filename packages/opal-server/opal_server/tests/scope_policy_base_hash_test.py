"""Which ``base_hash`` a scope's policy bundle is diffed from.

``GET /scopes/{scope_id}/policy?base_hash=`` returns the changes since the
commit the client already has. A scope's clone is shared by every scope of the
same repository, and holds every branch of it, so a commit is diffed from only
when ``base_hash`` is its full 40-character hash and it is in the history of
the scope's own branch head. Any other ``base_hash`` (a short hash, a branch
name, a revision expression, another branch's commit, a commit not in the
clone) gets the full bundle, which names nothing of other branches.

opal-client sends the ``hash`` of the last bundle it loaded: the full hash of
its scope's branch head, so it keeps getting diff bundles.
"""

import shutil

import pygit2
import pytest
from opal_common.schemas.policy import PolicyBundle
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.git_cli_fetch_test import _fetcher, _source

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in ("repos", "repos_last_fetched", "repo_locks", "source_backoff"):
        monkeypatch.setattr(GitPolicyFetcher, name, {})
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


async def _clone(git_origin, tmp_path):
    """The master scope's fetcher, after a fetch, and the commits of the
    origin: master has ``first`` and then ``head``; ``dev`` branched from
    ``first`` and has ``dev_head`` with ``dev.rego``, which master does not
    have."""
    first = str(git_origin.repo.references["refs/heads/master"].target)
    dev_head = str(git_origin.repo.references["refs/heads/dev"].target)
    head = git_origin.commit("master", {"policy.rego": "package p\n# two\n"})
    fetcher = _fetcher(tmp_path / "base", _source(git_origin.url))
    await fetcher.fetch_and_notify_on_changes()
    return fetcher, first, head, dev_head


def _assert_full(bundle: PolicyBundle, head: str, *absent: str):
    assert bundle.hash == head
    assert bundle.old_hash is None
    assert bundle.deleted_files is None
    dumped = bundle.model_dump_json()
    for text in ("dev.rego", *absent):
        assert text not in dumped


@pytest.mark.asyncio
async def test_a_full_hash_from_the_scopes_own_history_gets_a_diff(
    git_origin, tmp_path
):
    fetcher, first, head, _ = await _clone(git_origin, tmp_path)

    bundle = fetcher.make_bundle(first)

    assert (bundle.old_hash, bundle.hash) == (first, head)
    assert [module.path for module in bundle.policy_modules] == ["policy.rego"]


@pytest.mark.asyncio
async def test_the_scopes_own_head_gets_an_empty_diff(git_origin, tmp_path):
    fetcher, _, head, _ = await _clone(git_origin, tmp_path)

    bundle = fetcher.make_bundle(head)

    assert (bundle.old_hash, bundle.hash) == (head, head)
    assert bundle.policy_modules == [] and bundle.data_modules == []


@pytest.mark.asyncio
async def test_another_branchs_commit_gets_the_full_bundle(git_origin, tmp_path):
    """Diffed from, it would name that branch's head and its files."""
    fetcher, _, head, dev_head = await _clone(git_origin, tmp_path)

    _assert_full(fetcher.make_bundle(dev_head), head, dev_head)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "origin/dev",
        "refs/remotes/origin/dev",
        "origin/feature/x",
        "dev",
        "origin/master",
        "HEAD",
        "HEAD~1",
        "origin/dev~0",
        "origin/dev^{commit}",
        ":/dev",
        "--all",
        "-n",
        "",
        " ",
        "x" * 10_000,
    ],
)
async def test_a_name_that_is_not_a_full_hash_gets_the_full_bundle(
    git_origin, tmp_path, name
):
    fetcher, _, head, dev_head = await _clone(git_origin, tmp_path)

    _assert_full(fetcher.make_bundle(name), head, dev_head)


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [4, 7, 12, 39])
async def test_a_short_hash_gets_the_full_bundle(git_origin, tmp_path, length):
    fetcher, first, head, dev_head = await _clone(git_origin, tmp_path)

    for commit in (first, dev_head):
        _assert_full(fetcher.make_bundle(commit[:length]), head, dev_head)


@pytest.mark.asyncio
async def test_a_hash_that_is_not_in_the_clone_gets_the_full_bundle(
    git_origin, tmp_path
):
    fetcher, first, head, dev_head = await _clone(git_origin, tmp_path)

    for base_hash in ("0" * 40, "f" * 40, first.upper(), first + "0", first + "^"):
        _assert_full(fetcher.make_bundle(base_hash), head, dev_head)


@pytest.mark.asyncio
async def test_a_hash_of_a_tree_or_a_file_gets_the_full_bundle(git_origin, tmp_path):
    fetcher, _, head, dev_head = await _clone(git_origin, tmp_path)
    tree = git_origin.repo[head].tree
    for base_hash in (str(tree.id), str(tree["policy.rego"].id)):
        _assert_full(fetcher.make_bundle(base_hash), head, dev_head)


@pytest.mark.asyncio
async def test_the_hash_of_a_tag_object_gets_the_full_bundle(git_origin, tmp_path):
    """A tag object's hash is not a commit's hash, also for a tag on a commit
    of the scope's own history.

    A scope's clone never fetches tags; these are made in it.
    """
    fetcher, first, head, dev_head = await _clone(git_origin, tmp_path)
    clone = GitPolicyFetcher.repo_clone_path(tmp_path / "base", _source(git_origin.url))
    repo = pygit2.Repository(str(clone))
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    commit_type = pygit2.enums.ObjectType.COMMIT
    tags = [
        repo.create_tag(name, target, commit_type, signature, "")
        for name, target in (("on-first", first), ("on-dev", dev_head))
    ]
    repo.free()

    for tag in tags:
        _assert_full(fetcher.make_bundle(str(tag)), head, dev_head)


@pytest.mark.asyncio
async def test_a_head_a_force_push_took_off_the_branch_gets_the_full_bundle(
    git_origin, tmp_path
):
    """A client's last bundle may be of a commit a force-push has since taken
    off the scope's branch: it is no longer in the branch's history, so the
    client gets the full bundle once."""
    fetcher, first, old_head, dev_head = await _clone(git_origin, tmp_path)
    git_origin.repo.references["refs/heads/master"].set_target(first)
    new_head = git_origin.commit("master", {"policy.rego": "package p\n# three\n"})
    await fetcher.fetch_and_notify_on_changes(force_fetch=True)

    _assert_full(fetcher.make_bundle(old_head), new_head, old_head, dev_head)
