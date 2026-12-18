"""The ``path`` parameters of ``GET /policy``: the folders of the policy repo
the bundle is of, each relative to the repo's root, with or without a leading
``/``.

Without one, the bundle is of the whole repo; a folder the repo does not
have gets 404.
"""

from pathlib import Path

import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_server.config import opal_server_config
from opal_server.policy.bundles.api import router


@pytest.fixture
def client(monkeypatch, tmp_path) -> TestClient:
    """A client of the route, whose policy repo has ``root.rego`` and
    ``team/team.rego``."""
    clone = tmp_path / "regoclone" / "opal_repo_clone"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(clone.parent))
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", clone.name
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    _repo(clone)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def _repo(path: Path) -> None:
    repo = pygit2.init_repository(str(path))
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    blob_mode = pygit2.enums.FileMode.BLOB
    team = repo.TreeBuilder()
    team.insert("team.rego", repo.create_blob(b"package team\n"), blob_mode)
    root = repo.TreeBuilder()
    root.insert("root.rego", repo.create_blob(b"package root\n"), blob_mode)
    root.insert("team", team.write(), pygit2.enums.FileMode.TREE)
    repo.create_commit("HEAD", signature, signature, "commit", root.write(), [])
    repo.free()


def _module_paths(response) -> list:
    assert response.status_code == 200, response.text
    return sorted(module["path"] for module in response.json()["policy_modules"])


def test_without_a_path_the_bundle_is_of_the_whole_repo(client):
    paths = _module_paths(client.get("/policy"))

    assert paths == ["root.rego", "team/team.rego"]


@pytest.mark.parametrize("path", ["team", "/team"])
def test_a_path_limits_the_bundle_to_that_folder(client, path):
    paths = _module_paths(client.get("/policy", params={"path": path}))

    assert paths == ["team/team.rego"]


def test_a_path_the_repo_does_not_have_gets_404(client):
    response = client.get("/policy", params=[("path", "team"), ("path", "nope")])

    assert response.status_code == 404, response.text


@pytest.fixture
def opened(monkeypatch):
    """Each git.Repo the route opens, and whether it was closed."""
    from git.repo import Repo
    from opal_server.policy.bundles import api as bundles_api

    repos = []

    class _Recorded(Repo):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.closed = False
            repos.append(self)

        def close(self):
            self.closed = True
            super().close()

    monkeypatch.setattr(bundles_api, "Repo", _Recorded)
    return repos


@pytest.mark.parametrize(
    "params, status",
    [({}, 200), ({"base_hash": "0" * 40}, 200), ({"path": "nope"}, 404)],
    ids=["bundle", "base-hash", "missing-path"],
)
def test_each_request_closes_the_repo_it_opened(client, opened, params, status):
    """An open git.Repo keeps `git cat-file` processes, and the packs they
    read, until it is closed: every request closes its own, the 404
    included."""
    for _ in range(3):
        assert client.get("/policy", params=params).status_code == status

    assert len(opened) == 3
    assert all(repo.closed for repo in opened)
