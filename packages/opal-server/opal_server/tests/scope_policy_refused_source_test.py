"""A scope whose stored source this release refuses is not served.

A scope stored with a source this release refuses (a path on the server's disk without
SCOPES_GIT_ALLOW_LOCAL_SOURCES, a host on the server itself or its link without
SCOPES_GIT_ALLOW_LOCAL_ADDRESSES, one on a private address without
SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES, a host not in SCOPES_GIT_ALLOWED_HOSTS), before this release or
while a setting allowed it, keeps the clone made then: each sync is refused before git runs, and
leaves the clone as it is. GET /scopes/{scope_id}/policy answers such a scope 503, whatever its
clone holds, and logs why at ERROR, naming the setting; so does the default scope's bundle, served
for an unknown scope id. POLICY_REPO_URL is not checked, as a sync does not check it. The check
reads the URL alone: no host name is resolved on the request path.

Clients poll the route, so the ERROR is logged at most once per scope per
REFUSAL_LOG_INTERVAL_SECONDS on a worker, with the count of requests
refused since the line before; so is the ERROR of a 409 for a branch the
clone lacks, or for a policy file that is not UTF-8. Every request still
gets its answer and its metrics event.
"""

import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Never, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.authentication.deps import JWTAuthenticator
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_server import policy_refusals
from opal_server.config import opal_server_config
from opal_server.git_cli import write_clone_id_marker
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.policy_refusals import REFUSAL_LOG_INTERVAL_SECONDS
from opal_server.scopes import api as scopes_api
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.tests.git_clone import ManualClock, TimeWith
from opal_server.tests.git_clone import run_git as _git
from opal_server.tests.scope_fakes import UNUSED_SCOPES_SERVICE
from opal_server.tests.scope_fakes import DisabledAuthenticator as _Authenticator
from opal_server.tests.scope_fakes import RecordingPubSub as _PubSub
from opal_server.tests.scope_fakes import ScopeStore as _Scopes

BRANCH = "main"
POLICY = 'package x\n\nanswer := "from the clone"\n'
LOCAL_SOURCES = "OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES"
LOCAL_ADDRESSES = "OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES"
PRIVATE_ADDRESSES = "OPAL_SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES"


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    path = tmp_path / "server-side-repo"
    _git("init", "-q", "-b", BRANCH, str(path))
    (path / "x.rego").write_text(POLICY)
    _git("add", ".", cwd=path)
    _git("commit", "-q", "-m", "c", cwd=path)
    return path


@pytest.fixture(autouse=True)
def _settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The source settings an upgraded server runs with by default.

    As a server upgraded to this release runs by default: no local sources,
    local addresses or private addresses allowed, and no allow-list.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "opal"))
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", [])
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", "")
    # No wait for a fresh fetch of a request without base_hash: these requests
    # are about the source check (scope_policy_fresh_fetch_test).
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_FRESH_FETCH_WAIT_SECONDS", 0.0)
    GitPolicyFetcher.reset_caches()
    yield
    GitPolicyFetcher.reset_caches()


def _stored_with_clone(scope_id: str, url: str, origin: Path) -> Scope:
    """A scope on ``url``, with a clone of it this release made while a setting allowed it.

    A scope on ``url``, with a clone of it (of ``origin``, whatever ``url``
    says) that this release made while a setting allowed the source: its
    CLONE_ID_MARKER is there, so only the source check keeps it from being
    served.
    """
    source = GitPolicyScopeSource(source_type="git", url=url, branch=BRANCH, auth=NoAuthData())
    clone = GitPolicyFetcher.repo_clone_path(Path(opal_server_config.BASE_DIR), source)
    clone.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "-q", "--no-checkout", str(origin), str(clone))
    write_clone_id_marker(clone / ".git", clone.name)
    return Scope(scope_id=scope_id, policy=source)


def _client(*scopes: Scope, pubsub: _PubSub | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(
        init_scope_router(
            cast(ScopeRepository, _Scopes(scopes)),
            cast(JWTAuthenticator, _Authenticator()),
            cast(PubSubEndpoint, pubsub or _PubSub()),
            UNUSED_SCOPES_SERVICE,
        ),
        prefix="/scopes",
    )
    return TestClient(app)


def _errors(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


def _sources(origin: Path) -> dict[str, tuple[str, str]]:
    return {
        "a path on the server's disk": (str(origin), LOCAL_SOURCES),
        "a file:// URL": (f"file://{origin}", LOCAL_SOURCES),
        "a loopback address": ("http://127.0.0.1:9/policy.git", LOCAL_ADDRESSES),
        "a cloud metadata address": (
            "https://169.254.169.254/policy.git",
            LOCAL_ADDRESSES,
        ),
        "the name localhost": ("ssh://git@localhost/policy.git", LOCAL_ADDRESSES),
        "a private address": ("git@10.0.0.5:org/policy.git", PRIVATE_ADDRESSES),
    }


_SOURCE_NAMES = [
    "a path on the server's disk",
    "a file:// URL",
    "a loopback address",
    "a cloud metadata address",
    "the name localhost",
    "a private address",
]


@pytest.mark.parametrize("kind", _SOURCE_NAMES)
def test_a_scope_whose_source_is_refused_is_not_served(kind: str, origin: Path) -> None:
    url, setting = _sources(origin)[kind]
    http = _client(_stored_with_clone("s", url, origin))

    with capture_records() as logs:
        answer = http.get("/scopes/s/policy")

    assert answer.status_code == 503, answer.text
    assert "from the clone" not in answer.text
    assert answer.headers.get("Retry-After") not in {None, ""}
    [error] = [e for e in _errors(logs) if "is not served" in e]
    assert "s" in error, error
    assert setting in error, error
    assert str(origin) not in error, error
    assert url not in error, error


@pytest.mark.parametrize("kind", _SOURCE_NAMES)
def test_the_setting_that_allows_the_source_serves_it(
    kind: str, origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, setting = _sources(origin)[kind]
    monkeypatch.setattr(opal_server_config, setting.removeprefix("OPAL_"), True)
    http = _client(_stored_with_clone("s", url, origin))

    answer = http.get("/scopes/s/policy")

    assert answer.status_code == 200, answer.text
    assert [m["rego"] for m in answer.json()["policy_modules"]] == [POLICY]


def test_a_host_the_allow_list_leaves_out_is_not_served(
    origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOWED_HOSTS", ["github.com"])
    http = _client(_stored_with_clone("s", "https://git.example.test/org/policy.git", origin))

    with capture_records() as logs:
        answer = http.get("/scopes/s/policy")

    assert answer.status_code == 503, answer.text
    [error] = [e for e in _errors(logs) if "is not served" in e]
    assert "OPAL_SCOPES_GIT_ALLOWED_HOSTS" in error, error


def test_the_policy_repo_url_is_served_whatever_the_settings(
    origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POLICY_REPO_URL, which the operator sets, may be read from the server's disk.

    POLICY_REPO_URL, which the operator sets, is the default scope's source
    in scopes mode: git may read it from the server's disk.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", str(origin))
    http = _client(_stored_with_clone("default", str(origin), origin))

    answer = http.get("/scopes/default/policy")

    assert answer.status_code == 200, answer.text
    assert [m["rego"] for m in answer.json()["policy_modules"]] == [POLICY]


def test_an_unknown_scope_is_not_served_a_default_scope_whose_source_is_refused(
    origin: Path,
) -> None:
    http = _client(_stored_with_clone("default", str(origin), origin))

    with capture_records() as logs:
        answer = http.get("/scopes/unknown/policy")

    assert answer.status_code == 503, answer.text
    assert "from the clone" not in answer.text
    [error] = [e for e in _errors(logs) if "is not served" in e]
    assert LOCAL_SOURCES in error, error


@pytest.mark.parametrize(("stored", "asked"), [("s", "s"), ("default", "unknown")])
def test_no_fetch_is_asked_for_and_no_leader_told_of_a_refused_source(
    origin: Path, stored: str, asked: str
) -> None:
    """No fetch heals it: a note of the refusal would have its branch fetched for nothing."""
    pubsub = _PubSub()
    http = _client(_stored_with_clone(stored, str(origin), origin), pubsub=pubsub)

    assert http.get(f"/scopes/{asked}/policy").status_code == 503

    assert pubsub.published == []


def test_no_host_name_is_resolved_on_the_request_path(
    origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name whose DNS points at the server now is the sync's to refuse.

    A name whose DNS points at the server now is the sync's to refuse
    (check_stored_source): the bundle request reads the URL alone.
    """
    looked_up: list[bytes | str | None] = []

    def _getaddrinfo(host: bytes | str | None, *_args: object, **_kwargs: object) -> Never:
        looked_up.append(host)
        msg = f"resolved {host} on the request path"
        raise AssertionError(msg)

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    http = _client(_stored_with_clone("s", "https://git.example.test/org/policy.git", origin))

    answer = http.get("/scopes/s/policy")

    assert answer.status_code == 200, answer.text
    assert looked_up == []


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock the route counts REFUSAL_LOG_INTERVAL_SECONDS on, which the test moves on."""
    clock = ManualClock()
    monkeypatch.setattr(policy_refusals, "time", TimeWith(clock))
    return clock


def _events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str] | None]:
    sent: list[dict[str, str] | None] = []
    monkeypatch.setattr(
        scopes_api.metrics, "event", lambda *_args, **kwargs: sent.append(kwargs.get("tags"))
    )
    return sent


def _refused_counts(lines: list[str]) -> list[int]:
    return [int(line.rsplit("since the last such line: ", 1)[1].split(";")[0]) for line in lines]


def test_a_refused_source_is_logged_once_per_interval_with_the_count(
    origin: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused source's ERROR is throttled and counts the requests it stands for.

    Mutation: logging the ERROR on every request, or a line without the
    count of the requests it stands for, fails here.
    """
    events = _events(monkeypatch)
    http = _client(_stored_with_clone("s", str(origin), origin))

    with capture_records() as logs:
        first = [http.get("/scopes/s/policy").status_code for _ in range(3)]
        clock.now += REFUSAL_LOG_INTERVAL_SECONDS
        later = [http.get("/scopes/s/policy").status_code for _ in range(2)]

    assert first + later == [503] * 5
    assert len(events) == 5
    lines = [e for e in _errors(logs) if "is not served" in e]
    assert _refused_counts(lines) == [1, 3], lines
    assert all(LOCAL_SOURCES in line for line in lines), lines


def test_each_scope_s_refusals_are_logged_on_their_own(origin: Path) -> None:
    http = _client(
        _stored_with_clone("a", str(origin), origin),
        _stored_with_clone("b", f"file://{origin}", origin),
    )

    with capture_records() as logs:
        for scope_id in ("a", "b", "a", "b"):
            assert http.get(f"/scopes/{scope_id}/policy").status_code == 503

    lines = [e for e in _errors(logs) if "is not served" in e]
    assert len(lines) == 2, lines
    assert ["scope a " in lines[0], "scope b " in lines[1]] == [True, True], lines


def test_a_missing_branch_s_409_is_logged_once_per_interval_with_the_count(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored branch that cannot be a ref gets its 409 at once; its ERROR is throttled.

    A stored branch that cannot be a ref (x~1) gets its 409 at once, with no
    clone; its ERROR is throttled like a refused source's.
    """
    events = _events(monkeypatch)
    scope = Scope(
        scope_id="s",
        policy=GitPolicyScopeSource(
            source_type="git",
            url="https://git.example.test/org/policy.git",
            branch="x~1",
            auth=NoAuthData(),
        ),
    )
    http = _client(scope)

    with capture_records() as logs:
        first = [http.get("/scopes/s/policy").status_code for _ in range(3)]
        clock.now += REFUSAL_LOG_INTERVAL_SECONDS
        later = [http.get("/scopes/s/policy").status_code for _ in range(2)]

    assert first + later == [409] * 5
    assert len(events) == 5
    lines = [e for e in _errors(logs) if "non-retryable" in e]
    assert _refused_counts(lines) == [1, 3], lines


@pytest.mark.parametrize(
    ("stored", "asked", "event_count"),
    [
        pytest.param("s", ["s"] * 5, 5, id="its own scope"),
        pytest.param("default", [f"unknown-{n}" for n in range(5)], 0, id="the default scope"),
    ],
)
def test_a_file_that_is_not_utf8_is_a_409_logged_once_per_interval_with_the_count(
    origin: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stored: str,
    asked: list[str],
    event_count: int,
) -> None:
    """Only the log names the file. The answer is no 503: the same commit gets it again.

    Mutation: without its own arm, the error is a ValueError as any other, a 503 with a WARNING
    for every request; keyed by the requested id, the default scope's refusals log a line each.
    """
    events = _events(monkeypatch)
    (origin / "latin.rego").write_bytes(b"package latin\n# name-\xe9\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-q", "-m", "latin", cwd=origin)
    http = _client(_stored_with_clone(stored, "https://git.example.test/org/policy.git", origin))

    with capture_records() as logs:
        answers = [http.get(f"/scopes/{scope_id}/policy") for scope_id in asked[:3]]
        clock.now += REFUSAL_LOG_INTERVAL_SECONDS
        answers += [http.get(f"/scopes/{scope_id}/policy") for scope_id in asked[3:]]

    assert [answer.status_code for answer in answers] == [409] * 5
    assert not [answer.text for answer in answers if "latin.rego" in answer.text]
    lines = _errors(logs)
    assert _refused_counts(lines) == [1, 3], lines
    assert all("'latin.rego'" in line and "(line 2)" in line for line in lines), lines
    statuses = [tags["status"] for tags in events if tags is not None and "status" in tags]
    assert statuses == ["409"] * event_count


def test_the_default_scope_s_missing_branch_is_logged_once_per_interval_for_all_ids(
    origin: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default scope's missing branch keeps that path's 503 and one throttled ERROR.

    An unknown scope id is served the default scope's bundle; when the
    default scope's branch is missing, the answer stays that path's 503, and
    its ERROR names the branch and is throttled with one key for every
    requested id, since a caller can send any number of them.

    Mutation: keying the throttle by the requested id, or not throttling,
    logs a line per id here; dropping the path's BranchHeadNotFoundError arm
    logs a WARNING; a message that does not name the branch fails too.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 0)
    stored = _stored_with_clone("default", "https://git.example.test/org/policy.git", origin)
    missing = Scope(
        scope_id="default",
        policy=stored.policy.model_copy(update={"branch": "no-such-branch"}),
    )
    http = _client(missing)

    with capture_records() as logs:
        first = [http.get(f"/scopes/unknown-{n}/policy") for n in range(3)]
        clock.now += REFUSAL_LOG_INTERVAL_SECONDS
        later = [http.get(f"/scopes/other-{n}/policy") for n in range(2)]

    answers = [(r.status_code, r.headers.get("retry-after")) for r in first + later]
    assert answers == [(503, "5")] * 5
    lines = [e for e in _errors(logs) if "Default-scope bundle" in e]
    assert _refused_counts(lines) == [1, 3], lines
    assert "origin/no-such-branch" in lines[0], lines
