"""``GET /policy`` serves the bundle of the policy repo's clone at the location
the server's configuration gives (``POLICY_REPO_CLONE_PATH``,
``POLICY_REPO_CLONE_FOLDER_PREFIX``, ``POLICY_REPO_REUSE_CLONE_PATH``).

The request has no say in which repository that is: the route takes no
parameters for the clone's location, and ignores query parameters of
those names.
"""

from pathlib import Path

import pygit2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_server.config import opal_server_config
from opal_server.policy.bundles.api import router

CLONE_LOCATION = ("base_clone_path", "clone_subdirectory_prefix", "use_fixed_path")


def _repo(path: Path, file_name: str) -> str:
    """A non-bare repository at ``path``, with one commit, of ``file_name``."""
    repo = pygit2.init_repository(str(path))
    signature = pygit2.Signature("opal-test", "opal-test@example.com")
    builder = repo.TreeBuilder()
    blob = repo.create_blob(b"package p\n")
    builder.insert(file_name, blob, pygit2.enums.FileMode.BLOB)
    commit = repo.create_commit(
        "HEAD", signature, signature, "commit", builder.write(), []
    )
    repo.free()
    return str(commit)


@pytest.fixture
def configured(monkeypatch, tmp_path) -> Path:
    """The clone's location in the server's configuration, a fixed path; no
    repository is there yet."""
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_PATH", str(tmp_path / "regoclone")
    )
    monkeypatch.setattr(
        opal_server_config, "POLICY_REPO_CLONE_FOLDER_PREFIX", "opal_repo_clone"
    )
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_REUSE_CLONE_PATH", True)
    return tmp_path / "regoclone" / "opal_repo_clone"


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(params=["fixed path", "random suffix"])
def other_location(request, tmp_path) -> dict:
    """Query parameters naming another repository, with its own ``.git``, whose
    only file is ``decoy.rego``."""
    folder = tmp_path / "elsewhere"
    if request.param == "fixed path":
        _repo(folder / "decoy", "decoy.rego")
        use_fixed_path = "true"
    else:
        _repo(folder / "decoy-1", "decoy.rego")
        use_fixed_path = "false"
    return {
        "base_clone_path": str(folder),
        "clone_subdirectory_prefix": "decoy",
        "use_fixed_path": use_fixed_path,
    }


def test_the_route_takes_no_parameters_for_the_clones_location(client):
    parameters = client.app.openapi()["paths"]["/policy"]["get"]["parameters"]
    names = {parameter["name"] for parameter in parameters}

    assert names.isdisjoint(CLONE_LOCATION)
    assert {"base_hash", "path"} <= names


def test_the_configured_repo_is_served(client, configured):
    head = _repo(configured, "configured.rego")

    response = client.get("/policy")

    assert response.status_code == 200, response.text
    assert response.json()["hash"] == head
    assert "configured.rego" in response.text


def test_parameters_naming_another_location_still_get_the_configured_repo(
    client, configured, other_location
):
    head = _repo(configured, "configured.rego")

    response = client.get("/policy", params=other_location)

    assert response.status_code == 200, response.text
    assert response.json()["hash"] == head
    assert "configured.rego" in response.text
    assert "decoy.rego" not in response.text


def test_without_the_configured_clone_parameters_naming_another_location_get_503(
    client, configured, other_location
):
    response = client.get("/policy", params=other_location)

    assert response.status_code == 503, response.text
    assert "decoy.rego" not in response.text
