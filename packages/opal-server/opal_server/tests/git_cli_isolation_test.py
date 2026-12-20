"""The git command-line fetch and clone (``opal_server.git_cli``) are isolated.

They are isolated from what would change what they do: the system's and the
server user's git config (only their safe.directory reaches git),
``~/.netrc``, hooks wherever they are configured, transports no scope source
uses, and the server's own environment. Each test shows, with a plain git given the same setup, that
what it plants does take effect when git is not isolated.

Real git against local remotes only (see git_cli_test).
"""

import asyncio
import base64
import datetime as dt
import os
import shutil
import ssl
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path

import pygit2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from opal_common.schemas.policy_source import GitHubTokenAuthData, GitPolicyScopeSource
from opal_server.config import opal_server_config
from opal_server.git_cli import GitCliError, cli_clone, cli_fetch
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.git_clone import git_source_with as _source
from opal_server.tests.git_clone import on_path
from opal_server.tests.git_clone import remote_refs as _refs

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_REAL_GIT = shutil.which("git")


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


async def _clone(url: str, dest: Path, source: GitPolicyScopeSource | None = None) -> None:
    await cli_clone(url, dest, source or _source(url), remote="origin", timeout=60)


async def _fetch(clone: Path, source: GitPolicyScopeSource) -> None:
    await cli_fetch(clone, "origin", source, prune=False, timeout=60)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The server user's home (HOME), with an empty ``.gitconfig`` and XDG git config.

    That is what a plain git reads, and git_cli does not pass on.
    """
    path = tmp_path / "home"
    (path / ".config" / "git").mkdir(parents=True)
    (path / ".gitconfig").write_text("")
    (path / ".config" / "git" / "config").write_text("")
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture
def system_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A system git config that every git reads, as it reads /etc/gitconfig.

    Every git reads it unless told to read none (GIT_CONFIG_NOSYSTEM): a
    ``git`` first on PATH points git at it.
    """
    path = tmp_path / "system.gitconfig"
    path.write_text("")
    shims = tmp_path / "bin"
    shims.mkdir()
    shim = shims / "git"
    shim.write_text(
        f'#!/bin/sh\nGIT_CONFIG_SYSTEM="${{GIT_CONFIG_SYSTEM:-{path}}}" exec \'{_REAL_GIT}\' "$@"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    return path


def _plain_git(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Git as anyone would run it with this home and PATH, reading every config.

    It reads the home's ``.gitconfig`` and XDG config, and a system config
    of this test (``system.gitconfig`` in the home, or system_config's),
    never this machine's own.
    """
    system = home.parent / "system.gitconfig"
    if not system.exists():
        system = home / "system.gitconfig"
        system.touch()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_SYSTEM": str(system),
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        [on_path("git"), *args],
        env=env,
        cwd=home,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _helper(marker: Path) -> str:
    """A credential helper that records each call and answers with other credentials.

    It answers with credentials the source does not have.
    """
    return (
        f"\"!f() {{ echo $1 >> '{marker}'; "
        'test $1 = get && echo username=someone && echo password=else; }; f"'
    )


@pytest.mark.asyncio
async def test_git_reads_neither_the_system_nor_the_user_s_git_config(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    home: Path,
    system_config: Path,
) -> None:
    """No clone or fetch sends or asks what the system and user git configs set.

    A User-Agent, extra headers and credential helpers, in the system
    config, ``~/.gitconfig`` and ``~/.config/git/config``: a plain git sends
    and asks them all, and no clone or fetch here, failing or succeeding, with
    a token or without, sends or asks any of them.
    """
    origin = make_origin(git_http.root / "repo.git")
    markers = {level: tmp_path / f"{level}-helper" for level in ("system", "user")}
    await asyncio.to_thread(
        system_config.write_text,
        "[http]\n\tuserAgent = opal-test-system\n"
        f"[credential]\n\thelper = {_helper(markers['system'])}\n",
    )
    (home / ".gitconfig").write_text(
        "[http]\n\textraHeader = X-Opal-Test-User: read\n"
        f"[credential]\n\thelper = {_helper(markers['user'])}\n"
    )
    (home / ".config" / "git" / "config").write_text(
        "[http]\n\textraHeader = X-Opal-Test-Xdg: read\n"
    )
    url = git_http.url("repo.git")
    token = _source(url, GitHubTokenAuthData(token="the-token"))

    git_http.authorization = _basic("git", "the-token")
    control = _plain_git(home, "ls-remote", url)
    planted = git_http.requests[-1][2]
    assert control.returncode != 0
    assert planted.get("User-Agent") == "opal-test-system"
    assert planted.get("X-Opal-Test-User") == planted.get("X-Opal-Test-Xdg") == "read"
    assert markers["system"].exists()
    assert markers["user"].exists()
    for marker in markers.values():
        marker.unlink()
    asked = len(git_http.requests)

    await _clone(url, tmp_path / "cli", token)
    origin.commit("master")
    await _fetch(tmp_path / "cli", token)
    git_http.authorization = _basic("someone", "else")
    for source in (_source(url), token):
        with pytest.raises(GitCliError):
            await _fetch(tmp_path / "cli", source)
        with pytest.raises(GitCliError):
            await _clone(url, tmp_path / "failed", source)

    assert [m for m in markers.values() if m.exists()] == []
    for _, _, headers in git_http.requests[asked:]:
        assert headers.get("User-Agent") != "opal-test-system"
        assert "X-Opal-Test-User" not in headers
        assert "X-Opal-Test-Xdg" not in headers
        assert headers.get("Authorization") != _basic("someone", "else")


@pytest.mark.asyncio
async def test_no_credentials_from_the_user_s_netrc_are_sent(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path, home: Path
) -> None:
    """No request carries the credentials ``~/.netrc`` has for the host.

    Libcurl, which git's HTTP transport runs on, sends the credentials
    ``~/.netrc`` has for the host. A plain git clones with them; here a source with no auth gets the
    401, one with a token clones with its token, and no request carries
    them.
    """
    make_origin(git_http.root / "repo.git")
    (home / ".netrc").write_text("machine 127.0.0.1 login nrcuser password nrcpass\n")
    (home / ".netrc").chmod(0o600)
    netrc = _basic("nrcuser", "nrcpass")
    url = git_http.url("repo.git")
    git_http.authorization = netrc
    control = _plain_git(home, "ls-remote", url)
    assert control.returncode == 0, control.stderr
    assert git_http.requests[-1][2].get("Authorization") == netrc
    asked = len(git_http.requests)

    with pytest.raises(GitCliError):
        await _clone(url, tmp_path / "none", _source(url))
    git_http.authorization = _basic("git", "the-token")
    await _clone(url, tmp_path / "token", _source(url, GitHubTokenAuthData(token="the-token")))

    assert "refs/remotes/origin/master" in _refs(tmp_path / "token")
    sent = [h.get("Authorization") for _, _, h in git_http.requests[asked:]]
    assert netrc not in sent, sent


@pytest.mark.parametrize("level", ["system", "xdg", "global"])
@pytest.mark.asyncio
async def test_safe_directory_in_the_server_s_git_config_reaches_git(
    *,
    level: str,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The safe.directory values of the system, XDG and global git config reach git.

    pygit2, which reads the clones, refuses one another user owns unless
    safe.directory in the system, XDG or global git config names it; git here
    reads none of those configs, so their safe.directory values are given to
    it with the op's own config.

    A fetch of a clone git takes for another user's
    (GIT_TEST_ASSUME_DIFFERENT_OWNER) fails until one of them names the
    clone, and then fetches.
    """
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    clone = tmp_path / "cli"
    await _clone(url, clone)
    shims = tmp_path / "ownerbin"
    shims.mkdir()
    (shims / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" fetch "*) '
        "GIT_TEST_ASSUME_DIFFERENT_OWNER=1; export GIT_TEST_ASSUME_DIFFERENT_OWNER;; "
        "esac\n"
        f"exec '{_REAL_GIT}' \"$@\"\n"
    )
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    levels = pygit2.enums.ConfigLevel
    configs = {
        "system": (levels.SYSTEM, tmp_path / "etc", "gitconfig"),
        "xdg": (levels.XDG, home / ".config" / "git", "config"),
        "global": (levels.GLOBAL, home, ".gitconfig"),
    }
    search_path = pygit2.settings.search_path
    before = {at: search_path[at] for at, _, _ in configs.values()}
    try:
        for at, directory, _ in configs.values():
            search_path[at] = str(directory)
        with pytest.raises(GitCliError, match="dubious ownership"):
            await _fetch(clone, _source(url))
        _, directory, name = configs[level]
        directory.mkdir(exist_ok=True)
        (directory / name).write_text(f"[safe]\n\tdirectory = {clone.resolve()}\n")
        new = origin.commit("master")
        await _fetch(clone, _source(url))
    finally:
        for at, path in before.items():
            search_path[at] = path

    assert _refs(clone)["refs/remotes/origin/master"] == new


@pytest.mark.asyncio
async def test_a_safe_directory_with_no_value_does_not_stop_the_git_op(
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    home: Path,
) -> None:
    """``safe.directory`` with no value means an empty one to git, which clears the list."""
    origin = make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    clone = tmp_path / "cli"
    level = pygit2.enums.ConfigLevel.GLOBAL
    search_path = pygit2.settings.search_path
    before = search_path[level]
    search_path[level] = str(home)
    (home / ".gitconfig").write_text("[safe]\n\tdirectory\n")
    try:
        await _clone(url, clone)
        new = origin.commit("master")
        await _fetch(clone, _source(url))
    finally:
        search_path[level] = before

    assert _refs(clone)["refs/remotes/origin/master"] == new


@pytest.mark.asyncio
async def test_no_credential_helper_from_the_clone_s_own_config_is_run(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path, home: Path
) -> None:
    """A credential helper in the clone's own config is not run, where a plain git runs it.

    The clone's own config is read, but a credential helper there is not
    run, on a success (it would be handed the token to keep) or on a 401 (it
    would be asked for credentials): a plain git runs it.
    """
    make_origin(git_http.root / "repo.git")
    marker = tmp_path / "helper-calls"
    token = f"tok{uuid.uuid4().hex}"
    url = git_http.url("repo.git")
    source = _source(url, GitHubTokenAuthData(token=token))
    git_http.authorization = _basic("git", token)
    clone = tmp_path / "cli"
    await _clone(url, clone, source)
    repo = pygit2.Repository(str(clone))
    try:
        repo.config["credential.helper"] = _helper(marker).strip('"')
    finally:
        repo.free()
    control = _plain_git(home, "-C", str(clone), "fetch", "-q")
    assert marker.exists(), control.stderr
    marker.unlink()

    await _fetch(clone, source)
    git_http.authorization = _basic("someone", "else")
    with pytest.raises(GitCliError):
        await _fetch(clone, source)

    assert not marker.exists(), marker.read_text()


@pytest.mark.asyncio
async def test_git_asks_no_askpass_program_and_no_terminal_for_credentials(
    git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin], tmp_path: Path, home: Path
) -> None:
    """Git asks neither an askpass program nor a terminal for credentials, and fails.

    A server that asks for credentials the source does not have: a plain git
    asks the askpass program the clone's own config names (core.askPass); here
    git asks neither it nor a terminal, and fails, saying so.
    """
    make_origin(git_http.root / "repo.git")
    url = git_http.url("repo.git")
    clone = tmp_path / "cli"
    await _clone(url, clone)
    marker = tmp_path / "askpass-ran"
    askpass = tmp_path / "askpass.sh"
    askpass.write_text(f"#!/bin/sh\necho \"$1\" >> '{marker}'\necho someone\n")
    askpass.chmod(0o755)
    repo = pygit2.Repository(str(clone))
    try:
        repo.config["core.askPass"] = str(askpass)
    finally:
        repo.free()
    git_http.authorization = _basic("someone", "else")
    control = _plain_git(home, "-C", str(clone), "fetch", "-q")
    assert marker.exists(), control.stderr
    marker.unlink()

    with pytest.raises(GitCliError) as info:
        await _fetch(clone, _source(url))

    assert not marker.exists(), marker.read_text()
    assert "terminal prompts disabled" in info.value.stderr_tail


def _hook(path: Path, marker: Path) -> None:
    """A reference-transaction hook that records that it ran.

    It runs on every ref update a clone or fetch makes.
    """
    path.mkdir(parents=True, exist_ok=True)
    hook = path / "reference-transaction"
    hook.write_text(f"#!/bin/sh\necho \"$1\" >> '{marker}'\ncat > /dev/null\n")
    hook.chmod(0o755)


@pytest.mark.parametrize(
    "where", ["user hooksPath", "user templateDir", "clone hooksPath", "clone hooks"]
)
@pytest.mark.asyncio
async def test_no_hook_runs_wherever_it_is_configured(
    where: str, git_origin: GitOrigin, tmp_path: Path, home: Path
) -> None:
    """No hook runs on a clone or fetch here, wherever it is configured.

    A hook from a core.hooksPath in the user's config, copied into a new
    clone from an init.templateDir, or set up in the clone itself (its own
    core.hooksPath, or its hooks directory) runs on a plain git's clone or
    fetch, and never on one here.
    """
    marker = tmp_path / "hook-ran"
    hooks = tmp_path / "hooks"
    plain, cli = tmp_path / "plain", tmp_path / "cli"
    if where == "user hooksPath":
        _hook(hooks, marker)
        (home / ".gitconfig").write_text(f"[core]\n\thooksPath = {hooks}\n")
    elif where == "user templateDir":
        _hook(tmp_path / "template" / "hooks", marker)
        (home / ".gitconfig").write_text(f"[init]\n\ttemplateDir = {tmp_path / 'template'}\n")
    assert _plain_git(home, "clone", "-q", git_origin.url, str(plain)).returncode == 0
    await _clone(git_origin.url, cli)
    for clone in (plain, cli):
        if where == "clone hooksPath":
            _hook(hooks, marker)
            repo = pygit2.Repository(str(clone))
            try:
                repo.config["core.hooksPath"] = str(hooks)
            finally:
                repo.free()
        elif where == "clone hooks":
            _hook(clone / ".git" / "hooks", marker)
    git_origin.commit("master")
    assert _plain_git(home, "-C", str(plain), "fetch", "-q").returncode == 0
    assert marker.exists(), "the hook does not run on a plain git either"
    marker.unlink()

    new = git_origin.commit("master")
    await _fetch(cli, _source(git_origin.url))
    await _clone(git_origin.url, tmp_path / "cli2")

    assert not marker.exists(), marker.read_text()
    assert _refs(cli)["refs/remotes/origin/master"] == new
    assert not (tmp_path / "cli2" / ".git" / "hooks").exists()


@pytest.mark.asyncio
async def test_no_proxy_is_used(
    *,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    home: Path,
    blackhole: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the user's http.proxy nor the server's proxy variables reach git.

    Git would otherwise send the fetch to a proxy that never answers.
    """
    make_origin(git_http.root / "repo.git")
    proxy = f"http://127.0.0.1:{blackhole}"
    (home / ".gitconfig").write_text(
        f"[http]\n\tproxy = {proxy}\n\tlowSpeedLimit = 1\n\tlowSpeedTime = 1\n"
    )
    url = git_http.url("repo.git")
    control = _plain_git(home, "ls-remote", url)
    assert control.returncode != 0, control.stderr
    assert git_http.requests == [], control.stderr
    proxies = dict.fromkeys(
        ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "ALL_PROXY"), proxy
    )
    for name, value in proxies.items():
        monkeypatch.setenv(name, value)

    await cli_clone(url, tmp_path / "cli", _source(url), remote="origin", timeout=10)

    assert "refs/remotes/origin/master" in _refs(tmp_path / "cli")


@pytest.mark.asyncio
async def test_only_the_transports_scope_sources_use_are_allowed(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither ``ext::`` nor a ``git-remote-<name>`` on PATH runs here.

    ``ext::`` runs a command of the URL's choosing, and any
    ``git-remote-<name>`` on PATH serves ``<name>://``: neither is a
    transport a scope source uses, so neither runs here.
    """
    marker = tmp_path / "ran"
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    remote_helper = helpers / "git-remote-opaltest"
    remote_helper.write_text(f"#!/bin/sh\n: > '{marker}'\n")
    remote_helper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{helpers}{os.pathsep}{os.environ['PATH']}")
    urls = [f"ext::sh -c touch% {marker}", "opaltest://somewhere/repo.git"]
    for url in urls:
        _plain_git(home, "-c", "protocol.allow=always", "ls-remote", url)
        assert marker.exists(), url
        marker.unlink()

    for url in urls:
        with pytest.raises(GitCliError) as info:
            await _clone(url, tmp_path / "cli")
        assert "not allowed" in info.value.stderr_tail

    assert not marker.exists()


@pytest.fixture
def recorded_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], dict[str, str]]:
    """A ``git`` first on PATH that records the environment it was given, then runs git.

    The fixture gives a function that reads the file it records to.
    """
    shims = tmp_path / "envbin"
    shims.mkdir()
    out = tmp_path / "git-env"
    shim = shims / "git"
    shim.write_text(f"#!/bin/sh\nenv >> '{out}'\nexec '{_REAL_GIT}' \"$@\"\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")

    def _read() -> dict[str, str]:
        pairs = (line.split("=", 1) for line in out.read_text().splitlines())
        return dict(p for p in pairs if len(p) == 2)

    return _read


@pytest.mark.parametrize(
    ("server_env", "expected"),
    [
        (
            {"SSL_CERT_FILE": "/certs/ca.pem", "SSL_CERT_DIR": "/certs/dir"},
            {"GIT_SSL_CAINFO": "/certs/ca.pem", "GIT_SSL_CAPATH": "/certs/dir"},
        ),
        (
            {"SSL_CERT_FILE": "/certs/ca.pem", "GIT_SSL_CAINFO": "/git/ca.pem"},
            {"GIT_SSL_CAINFO": "/git/ca.pem"},
        ),
        ({}, {}),
    ],
    ids=["openssl", "git-s-own", "none"],
)
@pytest.mark.asyncio
async def test_ca_certificates_reach_git_from_openssl_s_variables(
    *,
    server_env: dict[str, str],
    expected: dict[str, str],
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_env: Callable[[], dict[str, str]],
) -> None:
    """SSL_CERT_FILE and SSL_CERT_DIR are given to git as its own, unless it has its own.

    They are the CA settings OpenSSL reads.
    """
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH"):
        monkeypatch.delenv(name, raising=False)
    for name, value in server_env.items():
        monkeypatch.setenv(name, value)

    await _clone(git_origin.url, tmp_path / "cli")

    env = recorded_env()
    assert {k: v for k, v in env.items() if k.startswith("GIT_SSL_")} == expected
    assert "SSL_CERT_FILE" not in env
    assert "SSL_CERT_DIR" not in env


def _ca_signed_localhost(tmp_path: Path) -> tuple[Path, ssl.SSLContext]:
    """A CA made for the test, valid for a day, and a server context with a leaf it signed.

    The context presents a certificate the CA signed for localhost. Returns
    the CA's PEM file, and the context.
    """
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OPAL test CA")])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])

    def _signed_by_the_ca(
        subject: x509.Name,
        public_key: ec.EllipticCurvePublicKey,
        extension: x509.ExtensionType,
        *,
        critical: bool,
    ) -> x509.Certificate:
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(extension, critical=critical)
            .sign(ca_key, hashes.SHA256())
        )

    ca = _signed_by_the_ca(
        ca_name,
        ca_key.public_key(),
        x509.BasicConstraints(ca=True, path_length=None),
        critical=True,
    )
    leaf = _signed_by_the_ca(
        leaf_name,
        key.public_key(),
        x509.SubjectAlternativeName([x509.DNSName("localhost")]),
        critical=False,
    )
    pem = serialization.Encoding.PEM
    ca_path, leaf_path, key_path = (tmp_path / n for n in ("ca.pem", "leaf.pem", "leaf.key"))
    ca_path.write_bytes(ca.public_bytes(pem))
    leaf_path.write_bytes(leaf.public_bytes(pem))
    key_path.write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(leaf_path, key_path)
    return ca_path, context


@pytest.mark.parametrize("where", ["SSL_CERT_FILE", "SSL_CERT_DIR", "neither"])
@pytest.mark.asyncio
async def test_an_https_server_is_trusted_where_openssl_s_variables_name_its_ca(
    where: str,
    git_http: GitHttpServer,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An https server is trusted when SSL_CERT_FILE or SSL_CERT_DIR names its CA.

    An https server whose certificate a CA of its own signed: git here
    trusts it when SSL_CERT_FILE or SSL_CERT_DIR names that CA, and not
    otherwise.
    """
    make_origin(git_http.root / "repo.git")
    ca, git_http.tls = _ca_signed_localhost(tmp_path)
    url = f"https://localhost:{git_http.server_address[1]}/repo.git"
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH"):
        monkeypatch.delenv(name, raising=False)
    env: dict[str, str] = {}
    if where == "SSL_CERT_FILE":
        env[where] = str(ca)
    elif where == "SSL_CERT_DIR":
        directory = tmp_path / "cas"
        directory.mkdir()
        shutil.copy(ca, directory / "ca.pem")
        openssl = shutil.which("openssl")
        hashed = (
            openssl is not None
            and (
                await asyncio.to_thread(
                    subprocess.run,
                    [openssl, "rehash", str(directory)],
                    capture_output=True,
                    check=False,
                )
            ).returncode
            == 0
        )
        if not hashed:
            pytest.skip("no openssl rehash to name a CA directory's files by hash")
        env[where] = str(directory)

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if where == "neither":
        with pytest.raises(GitCliError):
            await _clone(url, tmp_path / "cli")
    else:
        await _clone(url, tmp_path / "cli")
        assert "refs/remotes/origin/master" in _refs(tmp_path / "cli")


@pytest.mark.asyncio
async def test_git_gets_none_of_the_server_s_own_environment(
    git_origin: GitOrigin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_env: Callable[[], dict[str, str]],
) -> None:
    """Git gets only PATH of the server's environment, and what git_cli sets.

    Only PATH of it, and what git_cli sets (HOME is /dev/null): not the
    server's secrets, its HOME, an inherited GIT_DIR or GIT_WORK_TREE, nor git
    config passed in the environment.
    """
    for name, value in {
        "HOME": str(tmp_path / "home"),
        "OPAL_AUTH_MASTER_TOKEN": "server-secret",
        "GIT_DIR": str(tmp_path),
        "GIT_WORK_TREE": str(tmp_path),
        "GIT_CONFIG_PARAMETERS": "'core.hookspath'='/x'",
        "GIT_TEMPLATE_DIR": str(tmp_path),
        "GIT_CONFIG_SYSTEM": str(tmp_path / "x"),
        "GIT_SSH": "/bin/false",
        "XDG_CONFIG_HOME": str(tmp_path),
    }.items():
        monkeypatch.setenv(name, value)

    await _clone(git_origin.url, tmp_path / "cli")

    env = recorded_env()
    assert env["HOME"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_ALLOW_PROTOCOL"] == "http:https:ssh:git:file"
    for name in (
        "OPAL_AUTH_MASTER_TOKEN",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_CONFIG_PARAMETERS",
        "GIT_TEMPLATE_DIR",
        "GIT_CONFIG_SYSTEM",
        "GIT_SSH",
        "XDG_CONFIG_HOME",
    ):
        assert name not in env, name


@pytest.mark.asyncio
async def test_git_does_not_inherit_git_dir_from_the_server(
    git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path / "cli"
    await _clone(git_origin.url, clone)
    elsewhere = tmp_path / "elsewhere.git"
    pygit2.init_repository(str(elsewhere), bare=True).free()
    monkeypatch.setenv("GIT_DIR", str(elsewhere))
    new = git_origin.commit("master")

    await _fetch(clone, _source(git_origin.url))

    assert _refs(clone)["refs/remotes/origin/master"] == new
    assert _refs(elsewhere) == {}
