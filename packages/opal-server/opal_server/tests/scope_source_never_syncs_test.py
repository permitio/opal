"""PUT /scopes refuses a policy source that every clone and fetch would refuse.

Some sources pass the URL checks of PUT /scopes, yet every clone and fetch
refuses them before git runs, whatever the server's settings
(git_cli.source_refusal): an scp-like URL with a password, a credential in
the query string, the fragment or a path parameter, a URL that is not
http(s) whose user holds its password, a user, password or token with a
newline or a NUL, and an SSH URL whose host cannot be told. PUT used to store
such a scope with 201, and the scope never got its policy. It now answers 422
with the reason the sync would log, never the URL, and stores nothing.

Every URL form a sync can use is still taken. A scope stored with a refused
source before is still read: the sync pass, at start as later, refuses it
with a WARNING, counted as source_refused, and goes on with the other scopes.
"""

import shutil
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.tests.log_capture import capture_records
from opal_server import git_fetcher
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliRefusedSourceError, cli_clone, source_refusal
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.scope_branch_not_a_ref_test import _client, _PubSub, _Scopes, _service

type _Auth = NoAuthData | SSHAuthData | GitHubTokenAuthData | UserPassAuthData

# In every refused source: no reply may hold it.
_PASSWORD = "pw-never-in-a-reply"
_HOST = "git.example.com"
# A real key: PUT /scopes checks an SSH key before it checks the URL.
_KEY = (
    Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    )
    .decode()
)
_SSH_KEY = SSHAuthData(username="git", private_key=_KEY)

_SCP_PASSWORD = "an scp-like URL with a password cannot be given to git; use an SSH key"
_URL_CREDENTIAL = (
    "the source's URL carries a credential in its query string, fragment or path; "
    "use the source's token auth instead"
)
_USER_HOLDS_PASSWORD = (
    "the password cannot be taken out of the source's URL, as its user holds it: "
    "remove the password, which git does not use for a URL that is not http(s)"
)
_NEWLINE_OR_NUL = (
    "a user, password or token with a newline or a NUL cannot be given to git: "
    "take it out of the source's URL or auth"
)
_SSH_HOST = (
    "the SSH host of the source's URL cannot be told: write it as "
    "ssh://[user@]host[:port]/path or [user@]host:path"
)

# Each source PUT /scopes refuses now, and the reason it gives.
_REFUSED: list[tuple[str, _Auth | None, str]] = [
    (f"git:{_PASSWORD}@{_HOST}:org/policy.git", _SSH_KEY, _SCP_PASSWORD),
    (f"https://{_HOST}/org/policy.git?private_token={_PASSWORD}", None, _URL_CREDENTIAL),
    (f"https://{_HOST}/org/policy.git?ref=main&access_token={_PASSWORD}", None, _URL_CREDENTIAL),
    (f"https://{_HOST}/org/policy.git#access_token={_PASSWORD}", None, _URL_CREDENTIAL),
    (f"https://{_HOST}/org/policy.git;private_token={_PASSWORD}", None, _URL_CREDENTIAL),
    (f"ssh://{_PASSWORD}:{_PASSWORD}@{_HOST}/org/policy.git", _SSH_KEY, _USER_HOLDS_PASSWORD),
    (f"git://{_PASSWORD}x:{_PASSWORD}@{_HOST}/org/policy.git", None, _USER_HOLDS_PASSWORD),
    (f"https://alice:{_PASSWORD}%0A@{_HOST}/org/policy.git", None, _NEWLINE_OR_NUL),
    (f"https://{_PASSWORD}%00@{_HOST}/org/policy.git", None, _NEWLINE_OR_NUL),
    (
        f"https://{_HOST}/org/policy.git",
        GitHubTokenAuthData(token=f"{_PASSWORD}\n"),
        _NEWLINE_OR_NUL,
    ),
    (
        f"https://{_HOST}/org/policy.git",
        UserPassAuthData(username="alice", password=f"{_PASSWORD}\0"),
        _NEWLINE_OR_NUL,
    ),
    (f"git@[{_HOST}]x:org/policy.git", _SSH_KEY, _SSH_HOST),
]
_REFUSED_IDS = [
    "scp-like-with-a-password",
    "credential-in-the-query",
    "credential-after-another-parameter",
    "credential-in-the-fragment",
    "credential-as-a-path-parameter",
    "ssh-user-holds-the-password",
    "git-user-holds-the-password",
    "newline-in-the-url-password",
    "nul-in-the-url-user",
    "newline-in-the-token",
    "nul-in-the-password",
    "ssh-host-cannot-be-told",
]

# Every URL form a sync can use: PUT /scopes takes each, as before.
_TAKEN: list[tuple[str, _Auth | None]] = [
    ("https://github.com/org/policy.git", None),
    ("https://github.com/org/policy", None),
    ("http://git.example.com/org/policy.git", None),
    ("HTTPS://github.com/org/policy.git", None),
    ("https://git.example.com:8443/org/policy.git", None),
    ("https://gitlab.example.com/group/subgroup/policy.git", None),
    ("https://dev.azure.com/org/project/_git/policy", None),
    ("https://user:token@github.com/org/policy.git", None),
    ("https://token@github.com/org/policy.git", None),
    ("https://x-access-token:tok@github.com/org/policy.git", None),
    ("https://tok:x-oauth-basic@github.com/org/policy.git", None),
    ("https://user%40corp.example:p%40ss@git.example.com/org/policy.git", None),
    ("https://git.example.com/org/policy.git?ref=main", None),
    ("https://github.com/org/policy.git", GitHubTokenAuthData(token="tok")),
    ("https://git.example.com/org/policy.git", UserPassAuthData(username="u", password="p")),
    ("ssh://git@github.com/org/policy.git", _SSH_KEY),
    ("ssh://git@github.com:2222/org/policy.git", _SSH_KEY),
    ("ssh://github.com/org/policy", _SSH_KEY),
    ("ssh://git:unused@github.com/org/policy.git", _SSH_KEY),
    ("git+ssh://git@github.com/org/policy.git", _SSH_KEY),
    ("ssh+git://git@github.com/org/policy.git", _SSH_KEY),
    ("git@github.com:org/policy.git", _SSH_KEY),
    ("git@github.com:org/policy", _SSH_KEY),
    ("github.com:org/policy.git", _SSH_KEY),
    ("org-1@ssh.dev.azure.com:v3/org/project/policy", _SSH_KEY),
    ("[git.example.com:2222]:org/policy.git", _SSH_KEY),
    ("git://git.example.com/org/policy.git", None),
    ("git://git.example.com:9418/org/policy", None),
]
_TAKEN_IDS = [
    "https",
    "https-without-.git",
    "http",
    "https-in-capitals",
    "https-with-a-port",
    "https-subgroups",
    "https-azure",
    "https-user-and-password",
    "https-user-alone",
    "https-x-access-token",
    "https-x-oauth-basic",
    "https-percent-encoded-user-info",
    "https-query-without-a-credential",
    "https-with-token-auth",
    "https-with-userpass-auth",
    "ssh",
    "ssh-with-a-port",
    "ssh-without-a-user-or-.git",
    "ssh-with-a-password-it-drops",
    "git+ssh",
    "ssh+git",
    "scp-like",
    "scp-like-without-.git",
    "scp-like-without-a-user",
    "scp-like-azure",
    "scp-like-with-a-port",
    "git",
    "git-with-a-port",
]


def _source(url: str, auth: _Auth | None) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(
        source_type="git", url=url, branch="master", auth=auth or NoAuthData()
    )


def _scope(scope_id: str, url: str, auth: _Auth | None) -> Scope:
    return Scope(scope_id=scope_id, policy=_source(url, auth))


# --- PUT /scopes -----------------------------------------------------------


@pytest.mark.parametrize(("url", "auth", "reason"), _REFUSED, ids=_REFUSED_IDS)
def test_put_refuses_a_source_no_sync_can_use_and_never_repeats_its_url(
    *, url: str, auth: _Auth | None, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For a new scope and for an update of a stored one: 422, nothing stored or published."""
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    stored = _scope("s-stored", "https://github.com/org/policy.git", None)
    store, pubsub = _Scopes([stored]), _PubSub()
    client = _client(store, pubsub, tmp_path)

    for scope_id in ("s-new", "s-stored"):
        response = client.put("/scopes", json=_scope(scope_id, url, auth).model_dump())

        assert response.status_code == 422, response.text
        assert response.json() == {"detail": {"error": reason}}
        assert _PASSWORD not in response.text
        assert _HOST not in response.text
    assert store.scopes == {"s-stored": stored}
    assert pubsub.published == []


@pytest.mark.parametrize(("url", "auth"), _TAKEN, ids=_TAKEN_IDS)
def test_put_takes_every_url_form_a_sync_can_use(
    *, url: str, auth: _Auth | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    store = _Scopes([])
    scope = _scope("s1", url, auth)

    response = _client(store, _PubSub(), tmp_path).put("/scopes", json=scope.model_dump())

    assert response.status_code == 201, response.text
    assert store.scopes == {"s1": scope}
    assert source_refusal(scope.policy) is None


# --- the same check as each clone and fetch --------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(("url", "auth", "reason"), _REFUSED, ids=_REFUSED_IDS)
@pytest.mark.asyncio
async def test_a_clone_refuses_each_with_the_reason_put_gives(
    url: str, auth: _Auth | None, reason: str, tmp_path: Path
) -> None:
    """The reason PUT gives is the one the clone's error gives, before git runs."""
    source = _source(url, auth)
    dest = tmp_path / "clones" / "cli"

    assert source_refusal(source) == reason
    with pytest.raises(GitCliRefusedSourceError) as info:
        await cli_clone(url, dest, source, remote="origin", timeout=60)

    assert info.value.stderr_tail == f"fatal: {reason}"
    assert not dest.exists()


# --- a scope stored before PUT refused its source --------------------------


@pytest.fixture
def fetcher_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No fetcher state from another test, and none left for the next."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.asyncio
@pytest.mark.usefixtures("fetcher_state")
async def test_stored_scopes_with_such_sources_are_read_and_refused_by_the_sync_pass(
    *,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    failures: list[dict[str, str] | None],
) -> None:
    """The sync pass, as a start's preload runs it, reads every stored scope and goes on.

    Each refused one gets one WARNING with the reason PUT gives now, is
    counted as source_refused and has no clone; the served one is cloned.
    """
    make_origin(git_http.root / "repo.git")
    refused = [_scope(f"s-refused-{i}", url, auth) for i, (url, auth, _) in enumerate(_REFUSED)]
    served = _scope("s-served", git_http.url("repo.git"), None)
    base_dir = tmp_path / "opal"
    svc = _service(base_dir, _Scopes([*refused, served]), _PubSub())

    with capture_records() as logs:
        await svc.sync_scopes(notify_on_changes=False, run_due_repacks=False)

    assert GitPolicyFetcher.repo_clone_path(base_dir, served.policy).exists()
    assert failures.count({"op": "clone", "reason": "source_refused"}) == len(refused)
    warnings = [str(r["message"]) for r in logs.deployed if r["level"].name == "WARNING"]
    for scope, (_, _, reason) in zip(refused, _REFUSED, strict=True):
        assert not GitPolicyFetcher.repo_clone_path(base_dir, scope.policy).exists()
        lines = [w for w in warnings if f" for scope {scope.scope_id}: " in w]
        assert len(lines) == 1, warnings
        assert lines[0].startswith("Refused to clone ")
        assert f": {reason}. Only a change to the scope's source fixes this." in lines[0]
