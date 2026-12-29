"""``GET /policy`` serves the bundle of the policy repo's clone at the configured location.

The location is the one the server's configuration gives
(``POLICY_REPO_CLONE_PATH``, ``POLICY_REPO_CLONE_FOLDER_PREFIX``,
``POLICY_REPO_REUSE_CLONE_PATH``).

The request has no say in which repository that is: the route takes no
parameters for the clone's location, and ignores query parameters of
those names.

Its ``path`` parameters are the folders of the policy repo the bundle is of,
each relative to the repo's root, with or without a leading ``/``. Without
one, the bundle is of the whole repo; a folder the repo does not have gets
404.
"""

from pathlib import Path
from typing import Any, ClassVar, cast, override

import httpx2
import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from git.repo import Repo
from opal_server.config import opal_server_config
from opal_server.policy.bundles import api as bundles_api
from opal_server.policy.bundles.api import router

CLONE_LOCATION = ("base_clone_path", "clone_subdirectory_prefix", "use_fixed_path")


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The clone's location in the server's configuration, a fixed path.

    No repository is there yet.
    """
    clone = tmp_path / "regoclone" / "opal_repo_clone"
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_PATH", str(clone.parent))
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", clone.name)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    return clone


@pytest.fixture
def head(configured: Path) -> str:
    """The head commit of the policy repo at the configured location.

    The repo has ``root.rego`` and ``team/team.rego``.
    """
    return _repo(configured)


@pytest.fixture
def client(head: str) -> TestClient:
    """A client of the route, whose policy repo has ``root.rego`` and ``team/team.rego``."""
    del head  # requested for its repo at the configured location
    return _route()


def _route() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def _repo(path: Path, name: str = "root") -> str:
    """A non-bare repository at ``path``; the hash of its one commit.

    The commit is of ``{name}.rego`` and ``team/team.rego``.
    """
    repo = pygit2.init_repository(str(path))
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    blob_mode = pygit2.enums.FileMode.BLOB
    team = repo.TreeBuilder()
    team.insert("team.rego", repo.create_blob(b"package team\n"), blob_mode)
    root = repo.TreeBuilder()
    root.insert(f"{name}.rego", repo.create_blob(f"package {name}\n".encode()), blob_mode)
    root.insert("team", team.write(), pygit2.enums.FileMode.TREE)
    commit = repo.create_commit("HEAD", signature, signature, "commit", root.write(), [])
    repo.free()
    return str(commit)


def _module_paths(response: httpx2.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return sorted(module["path"] for module in response.json()["policy_modules"])


def test_without_a_path_the_bundle_is_of_the_whole_repo(client: TestClient) -> None:
    paths = _module_paths(client.get("/policy"))

    assert paths == ["root.rego", "team/team.rego"]


@pytest.mark.parametrize("path", ["team", "/team"])
def test_a_path_limits_the_bundle_to_that_folder(client: TestClient, path: str) -> None:
    paths = _module_paths(client.get("/policy", params={"path": path}))

    assert paths == ["team/team.rego"]


def test_a_path_the_repo_does_not_have_gets_404(client: TestClient) -> None:
    response = client.get("/policy", params=[("path", "team"), ("path", "nope")])

    assert response.status_code == 404, response.text


@pytest.fixture(params=["fixed path", "random suffix"])
def other_location(request: pytest.FixtureRequest, tmp_path: Path) -> dict[str, str]:
    """Query parameters naming another repository, with its own ``.git``, of ``decoy.rego``."""
    folder = tmp_path / "elsewhere"
    if request.param == "fixed path":
        _repo(folder / "decoy", "decoy")
        use_fixed_path = "true"
    else:
        _repo(folder / "decoy-1", "decoy")
        use_fixed_path = "false"
    return {
        "base_clone_path": str(folder),
        "clone_subdirectory_prefix": "decoy",
        "use_fixed_path": use_fixed_path,
    }


def test_the_route_takes_no_parameters_for_the_clones_location() -> None:
    parameters = cast(FastAPI, _route().app).openapi()["paths"]["/policy"]["get"]["parameters"]
    names = {parameter["name"] for parameter in parameters}

    assert names.isdisjoint(CLONE_LOCATION)
    assert {"base_hash", "path"} <= names


def test_parameters_naming_another_location_still_get_the_configured_repo(
    client: TestClient, head: str, other_location: dict[str, str]
) -> None:
    response = client.get("/policy", params=other_location)

    assert response.status_code == 200, response.text
    assert response.json()["hash"] == head
    assert "root.rego" in response.text
    assert "decoy.rego" not in response.text


@pytest.mark.usefixtures("configured")
def test_without_the_configured_clone_parameters_naming_another_location_get_503(
    other_location: dict[str, str],
) -> None:
    response = _route().get("/policy", params=other_location)

    assert response.status_code == 503, response.text
    assert "decoy.rego" not in response.text


class _Recorded(Repo):
    """A git.Repo that records itself in ``opened``, and whether it was closed."""

    opened: ClassVar[list[_Recorded]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.closed = False
        self.opened.append(self)

    @override
    def close(self) -> None:
        self.closed = True
        super().close()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[_Recorded]:
    """Each git.Repo the route opens, and whether it was closed."""
    repos: list[_Recorded] = []
    monkeypatch.setattr(_Recorded, "opened", repos)
    monkeypatch.setattr(bundles_api, "Repo", _Recorded)
    return repos


@pytest.mark.parametrize(
    ("params", "status"),
    [({}, 200), ({"base_hash": "0" * 40}, 200), ({"path": "nope"}, 404)],
    ids=["bundle", "base-hash", "missing-path"],
)
def test_each_request_closes_the_repo_it_opened(
    client: TestClient, opened: list[_Recorded], params: dict[str, str], status: int
) -> None:
    """Every git.Repo a request opens is closed: its own, and its build's; the 404 included.

    An open git.Repo keeps `git cat-file` processes, and the packs they read,
    until it is closed.
    """
    for _ in range(3):
        assert client.get("/policy", params=params).status_code == status

    assert len(opened) == (3 if status == 404 else 6)
    assert all(repo.closed for repo in opened)
