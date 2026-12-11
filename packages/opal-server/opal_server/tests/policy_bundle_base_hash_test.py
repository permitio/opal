"""Which ``base_hash`` the policy bundle of ``GET /policy`` is diffed from.

``GET /policy?base_hash=`` returns the changes since the commit the client
already has. The policy repo's clone holds every branch of the repository,
not only the one the repo watcher tracks (``POLICY_REPO_MAIN_BRANCH``), so a
commit is diffed from only when ``base_hash`` is its full 40-character hash
and it is in the history of the tracked branch's head. Any other
``base_hash`` (a short hash, a branch or tag name, a revision expression, a
tag object, another branch's commit, a commit not in the clone) gets the full
bundle, which names nothing of other branches, and never an error.

opal-client sends the ``hash`` of the last bundle it loaded: the full hash of
the tracked branch's head then, so it keeps getting diff bundles.
"""

import shutil
from dataclasses import dataclass
from typing import Callable

import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from opal_common.git_utils.branch_tracker import BranchTracker
from opal_common.git_utils.repo_cloner import RepoClonePathFinder, RepoCloner
from opal_server.config import opal_server_config
from opal_server.policy.bundles.api import router
from tenacity import stop_after_attempt

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

OTHER_FILE = "other_branch_plan.rego"


@dataclass
class Clone:
    """The tracked branch (master) has ``root``, ``first`` and ``head``; the
    branch ``other`` grew from ``root`` and has ``other_first`` and
    ``other_head``, with ``other.rego`` and OTHER_FILE, which master does not
    have."""

    client: TestClient
    root: str
    first: str
    head: str
    other_first: str
    other_head: str
    other_tree: str
    other_blob: str
    tag_on_other: str
    tag_on_first: str


@pytest.fixture(autouse=True)
def _clone_path(monkeypatch, tmp_path):
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_PATH", str(tmp_path / "regoclone")
    )
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", "opal_repo_clone"
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_MAIN_BRANCH", "master")


async def _clone(make_origin, tmp_path) -> Clone:
    """The policy repo, cloned and checked out as the repo watcher does it, and
    a client of the bundle route.

    The origin also has the branches ``dev`` and ``feature/x`` (see
    make_origin). The clone gets two annotated tags, one on ``other_head``
    and one on ``first``, and a local branch ``other``.
    """
    origin = make_origin(tmp_path / "origin.git")
    root = str(origin.repo.references["refs/heads/master"].target)
    origin.branch("other")
    first = origin.commit("master", {"first.rego": "package first\n"})
    head = origin.commit("master", {"head.rego": "package head\n"})
    other_first = origin.commit("other", {"other.rego": "package other\n"})
    other_head = origin.commit("other", {OTHER_FILE: "package plan\n"})

    path = RepoClonePathFinder(
        base_clone_path=opal_server_config.POLICY_REPO_CLONE_PATH,
        clone_subdirectory_prefix=opal_server_config.POLICY_REPO_CLONE_FOLDER_PREFIX,
        use_fixed_path=opal_server_config.POLICY_REPO_REUSE_CLONE_PATH,
    ).create_new_clone_path()
    cloner = RepoCloner(
        origin.url,
        path,
        branch_name=opal_server_config.POLICY_REPO_MAIN_BRANCH,
        retry_config={"stop": stop_after_attempt(1), "reraise": True},
    )
    cloned = (await cloner.clone()).repo
    BranchTracker(cloned, branch_name=opal_server_config.POLICY_REPO_MAIN_BRANCH)
    cloned.close()

    repo = pygit2.Repository(path)
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    commit_type = pygit2.enums.ObjectType.COMMIT
    tag_on_other = repo.create_tag("on-other", other_head, commit_type, signature, "")
    tag_on_first = repo.create_tag("on-first", first, commit_type, signature, "")
    other_commit = repo[other_head]
    assert isinstance(other_commit, pygit2.Commit)
    repo.branches.local.create("other", other_commit)
    other_tree = other_commit.tree
    other_blob = other_tree[OTHER_FILE].id
    repo.free()

    app = FastAPI()
    app.include_router(router)
    return Clone(
        client=TestClient(app, raise_server_exceptions=False),
        root=root,
        first=first,
        head=head,
        other_first=other_first,
        other_head=other_head,
        other_tree=str(other_tree.id),
        other_blob=str(other_blob),
        tag_on_other=str(tag_on_other),
        tag_on_first=str(tag_on_first),
    )


def _policy(clone: Clone, base_hash: str) -> Response:
    return clone.client.get("/policy", params={"base_hash": base_hash})


def _assert_full(response: Response, clone: Clone):
    assert response.status_code == 200, response.text
    bundle = response.json()
    assert bundle["hash"] == clone.head
    assert bundle["old_hash"] is None
    assert bundle["deleted_files"] is None
    named = (clone.other_first, clone.other_head, "other.rego", OTHER_FILE)
    for text in (*named, "dev.rego"):
        assert text not in response.text


# The values a client could send that name something other than a commit of
# the tracked branch's history by its full hash.
_FULL_BUNDLE_FORMS: list[tuple[str, Callable[[Clone], str]]] = [
    ("other head, full hash", lambda c: c.other_head),
    ("other head, 7 hex", lambda c: c.other_head[:7]),
    ("other head, 4 hex", lambda c: c.other_head[:4]),
    ("other head, 39 hex", lambda c: c.other_head[:39]),
    ("other head, upper case", lambda c: c.other_head.upper()),
    ("other head + newline", lambda c: c.other_head + "\n"),
    ("space + other head", lambda c: " " + c.other_head),
    ("other head~1", lambda c: c.other_head + "~1"),
    ("other head^", lambda c: c.other_head + "^"),
    ("other head^{commit}", lambda c: c.other_head + "^{commit}"),
    ("other first commit, full hash", lambda c: c.other_first),
    ("other head's tree, full hash", lambda c: c.other_tree),
    ("other head's file, full hash", lambda c: c.other_blob),
    ("tag object on other head", lambda c: c.tag_on_other),
    ("tag name on-other", lambda c: "on-other"),
    ("origin/other", lambda c: "origin/other"),
    ("refs/remotes/origin/other", lambda c: "refs/remotes/origin/other"),
    ("local branch other", lambda c: "other"),
    ("refs/heads/other", lambda c: "refs/heads/other"),
    ("FETCH_HEAD", lambda c: "FETCH_HEAD"),
    ("HEAD", lambda c: "HEAD"),
    ("@", lambda c: "@"),
    (":/<text>", lambda c: ":/commit on other"),
    ("no such ref", lambda c: "origin/nope"),
    ("no such object", lambda c: "0" * 40),
    ("own first commit, 7 hex", lambda c: c.first[:7]),
    ("own head~1", lambda c: c.head + "~1"),
    ("tag object on own first commit", lambda c: c.tag_on_first),
    ("tag name on-first", lambda c: "on-first"),
    ("option --all", lambda c: "--all"),
    ("option -n", lambda c: "-n"),
    ("empty", lambda c: ""),
    ("10000 characters", lambda c: "x" * 10_000),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_hash",
    [form for _, form in _FULL_BUNDLE_FORMS],
    ids=[label for label, _ in _FULL_BUNDLE_FORMS],
)
async def test_a_base_hash_that_is_not_the_full_hash_of_a_tracked_commit_gets_the_full_bundle(
    make_origin, tmp_path, base_hash
):
    clone = await _clone(make_origin, tmp_path)

    _assert_full(_policy(clone, base_hash(clone)), clone)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_hash",
    [lambda c: c.first, lambda c: c.root],
    ids=["own first commit", "root commit every branch shares"],
)
async def test_a_full_hash_from_the_tracked_branchs_history_gets_a_diff(
    make_origin, tmp_path, base_hash
):
    clone = await _clone(make_origin, tmp_path)
    base = base_hash(clone)

    response = _policy(clone, base)

    assert response.status_code == 200, response.text
    bundle = response.json()
    assert (bundle["old_hash"], bundle["hash"]) == (base, clone.head)
    assert OTHER_FILE not in response.text and "other.rego" not in response.text


@pytest.mark.asyncio
async def test_the_tracked_branchs_head_gets_an_empty_diff(make_origin, tmp_path):
    clone = await _clone(make_origin, tmp_path)

    response = _policy(clone, clone.head)

    assert response.status_code == 200, response.text
    bundle = response.json()
    assert (bundle["old_hash"], bundle["hash"]) == (clone.head, clone.head)
    assert bundle["policy_modules"] == [] and bundle["data_modules"] == []


@pytest.mark.asyncio
async def test_no_base_hash_gets_the_full_bundle(make_origin, tmp_path):
    clone = await _clone(make_origin, tmp_path)

    _assert_full(clone.client.get("/policy"), clone)
