"""Fixtures shared by the opal-server tests."""

import asyncio
import datetime as dt
import functools
import gzip
import io
import ipaddress
import os
import selectors
import shutil
import socket
import ssl
import subprocess
import threading
import time
from dataclasses import dataclass
from http.server import (
    BaseHTTPRequestHandler,
    SimpleHTTPRequestHandler,
    ThreadingHTTPServer,
)
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn, cast, override

import opal_server
import opal_server.scopes.task as task_module
import pygit2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from opal_common.monitoring import metrics
from opal_server import git_cli, git_fetcher, pubsub, source_trouble
from opal_server.config import opal_server_config
from opal_server.policy.bundles import api as bundles_api
from opal_server.scopes import api as scopes_api
from opal_server.scopes import missing_scope, scope_repository
from opal_server.scopes import service as scopes_service
from opal_server.shared_builds import SharedBuilds
from opal_server.tests.git_clone import on_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from _typeshed import SupportsRead, SupportsWrite
    from opal_common.schemas.scopes import Scope

_REPO_ROOT = Path(opal_server.__file__).parents[3]
CONFIGURATION_MDX = _REPO_ROOT / "documentation" / "docs" / "getting-started" / "configuration.mdx"


def require_in_checkout(*paths: Path) -> None:
    """Fail the test when one of ``paths`` is missing, or skip it outside a source checkout.

    In a source checkout a missing path moved or was renamed; any other tree,
    such as an installed package, ships no docs.

    Whether this is a checkout is asked of files that do not move with the
    docs: asking the docs tree itself would skip, not fail, when
    ``documentation/`` moves as a whole.
    """
    missing = [str(path) for path in paths if not path.exists()]
    if not missing:
        return
    in_checkout = (_REPO_ROOT / ".git").exists() or (
        _REPO_ROOT / "packages" / "opal-server" / "pyproject.toml"
    ).exists()
    if in_checkout:
        pytest.fail(
            f"missing from this source checkout: {', '.join(missing)}. A file the "
            "test reads moved or was renamed, so the test checks nothing: point it "
            "at the file's new place."
        )
    pytest.skip("not a source checkout (installed package)")


class NoScopes:
    """A ScopeRepository with no scopes."""

    def __init__(self, db: object) -> None:
        pass

    async def all(self) -> list[Scope]:
        return []


@pytest.fixture
def preload_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No scopes, and a BASE_DIR under tmp_path, for tests that run the scopes preload.

    For tests that run ScopesPolicyWatcherTask.preload_scopes. The preload
    runs the hung-clone sweep on BASE_DIR before its sync, so without this
    the sweep would remove markers, or with
    SCOPES_GIT_RECLONE_HUNG_ON_START set in the environment delete
    clones, in the default BASE_DIR of whoever runs the tests.
    """
    monkeypatch.setattr(task_module, "ScopeRepository", NoScopes)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))


class NoRedis:
    """A RedisDB that connects to nothing."""

    def __init__(self, url: str) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.fixture
def no_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real Redis client in preload_scopes, for tests that stub its scope store out.

    The preload makes no real Redis client, and closes the one it has.
    """
    monkeypatch.setattr(task_module, "RedisDB", NoRedis)


@pytest.fixture
def keep_log_sinks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps the server's log setup from removing the capturing sinks."""
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    """Each metrics.increment by one, as (metric, tags); gauges are dropped.

    A module that checks gauges or events too has an ``emitted`` of its own.
    """
    calls: list[tuple[str, dict[str, str] | None]] = []

    def _increment(metric: str, tags: dict[str, str] | None = None, value: int = 1) -> None:
        calls.extend([(metric, tags)] * value)

    monkeypatch.setattr(metrics, "increment", _increment)
    monkeypatch.setattr(metrics, "gauge", _drop_gauge)
    return calls


def _drop_gauge(metric: str, value: float, tags: dict[str, str] | None = None) -> None:
    """Take a metrics.gauge and keep nothing of it."""


@pytest.fixture
def failures(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str] | None]:
    """The opal_server.scopes.git_op_failures counted, by their tags."""
    counted: list[dict[str, str] | None] = []
    increment = metrics.increment

    def _increment(metric: str, tags: dict[str, str] | None = None) -> None:
        if metric == "opal_server.scopes.git_op_failures":
            counted.append(tags)
        increment(metric, tags=tags)

    monkeypatch.setattr(metrics, "increment", _increment)
    return counted


@pytest.fixture(autouse=True)
def no_trusted_known_hosts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Host keys trusted on first use only, whatever the known_hosts of the tests' user lists.

    Whatever the known_hosts of whoever runs the tests lists, the server user's
    known_hosts is one that is not there (git_host_keys_test's tests of that
    file write one).
    """
    missing = str(tmp_path / "no-home" / ".ssh" / "known_hosts")
    monkeypatch.setattr(git_cli, "_user_known_hosts_path", lambda: missing)


@pytest.fixture(autouse=True)
def start_lines_not_logged_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process that has logged none of the lines the start checks log once per process.

    A test's check then logs them whatever an earlier test's check logged, and
    its first full sync pass is the one that counts the sources on private
    addresses.
    """
    monkeypatch.setattr(git_cli, "_start_lines_logged", set())
    monkeypatch.setattr(missing_scope, "_cleartext_webhook_warned_pids", set())
    monkeypatch.setattr(scopes_service, "_private_sources_counted", False)


@pytest.fixture(autouse=True)
def refusals_answered_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused ``/ws`` handshake has its answer at once; ws_refusal_hold_test sets the wait."""
    monkeypatch.setattr(pubsub, "_REFUSAL_HOLD_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def no_source_failure_logged_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No source has failed or lacked a branch in this process, whatever an earlier test's did.

    A source's first failed clone or fetch, and a branch's first absence from
    its remote, are then logged at ERROR, as in a new process, even for a URL
    an earlier test used.
    """
    monkeypatch.setattr(git_fetcher.GitPolicyFetcher, "fetch_failures", {})
    monkeypatch.setattr(git_fetcher.GitPolicyFetcher, "failures_logged", {})
    monkeypatch.setattr(git_fetcher.GitPolicyFetcher, "missing_branches", {})
    monkeypatch.setattr(source_trouble, "troubles", {})
    monkeypatch.setattr(source_trouble, "logged", {})


@pytest.fixture(autouse=True)
def allow_local_scope_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scope sources allowed wherever the tests' git remotes are, or a test says they are.

    The tests' git remotes are repositories on local disk (GitOrigin, plain
    paths) and servers on 127.0.0.1, which a scope's source may be only with
    SCOPES_GIT_ALLOW_LOCAL_SOURCES and SCOPES_GIT_ALLOW_LOCAL_ADDRESSES on, and
    some tests name hosts on private addresses, which need
    SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES. The tests of the refusals
    (scope_source_url_test, scope_source_local_address_test,
    scope_source_private_address_test) turn them off again.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_SOURCES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_PRIVATE_ADDRESSES", True)


@pytest.fixture
def client_publishes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server where a scoped client token may publish updates on its own scopes' topics."""
    monkeypatch.setattr(opal_server_config, "WS_CLIENT_PUBLISH_IN_OWN_SCOPE", True)


@pytest.fixture
def client_publishes_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server where only a datasource token may publish updates over ``/ws``."""
    monkeypatch.setattr(opal_server_config, "WS_CLIENT_PUBLISH_IN_OWN_SCOPE", False)


@pytest.fixture(autouse=True)
def records_resealed_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored scope records already rewritten at start, as a preload leaves them.

    A preload leaves them so for the workers it forks: neither the preload nor
    load_scopes reads the store for it then. Without this the start's
    rewrite would read the scope store of a test's fake, or the Redis of
    whoever runs the tests; scope_record_encryption_test's tests of it set
    it back.
    """
    monkeypatch.setattr(scope_repository, "_resealed_at_start", True)


@pytest.fixture(autouse=True)
def one_git_per_op(monkeypatch: pytest.MonkeyPatch) -> None:
    """A git op runs git once, for its whole timeout: no first try.

    A test that lets a timeout go by then sees the op end. git_first_try_test,
    the module of the first try, turns it on.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FIRST_TRY_SHARE", 0.0)


@pytest.fixture(autouse=True)
def fresh_host_shares(monkeypatch: pytest.MonkeyPatch) -> None:
    """No host's git ops counted for SCOPES_GIT_HOST_SHARE, and no scope's op alive.

    No host's git ops counted (the timeouts of another test's ops on
    127.0.0.1, say), no scope's op alive, and the ops an earlier test left
    running counting no more.
    """
    monkeypatch.setattr(git_fetcher, "_host_ops", {})
    monkeypatch.setattr(git_fetcher, "_scope_ops", {})
    monkeypatch.setattr(git_fetcher, "_scope_op_bounds", {})
    monkeypatch.setattr(git_fetcher, "_scope_op_gone_waiters", {})
    # Never set back: an op of an earlier generation never counts again.
    git_fetcher._host_ops_generation += 1


@pytest.fixture(autouse=True)
def fresh_bundle_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No bundle build under way, and the turns of the clone and of the builds all free.

    An earlier test's build is not shared, and a semaphore that the test waits
    for belongs to its own event loop: one belongs to the loop of the first
    test that waits for it.
    """
    monkeypatch.setattr(bundles_api, "_policy_builds", SharedBuilds("policy bundle"))
    monkeypatch.setattr(
        bundles_api, "_clone_readers", asyncio.Semaphore(bundles_api._MAX_CLONE_READERS)
    )
    monkeypatch.setattr(scopes_api, "_bundle_builds", SharedBuilds("scope policy bundle"))
    monkeypatch.setattr(
        scopes_api, "_bundle_build_slots", asyncio.Semaphore(scopes_api._MAX_BUNDLE_BUILDS)
    )


# --- local git remotes, for the git command-line fetch tests -------------------

_SIG = pygit2.Signature("opal-test", "opal-test@example.com")


class GitOrigin:
    """A bare repository on local disk, written with pygit2.

    Written with pygit2, so no git config of whoever runs the tests is involved.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.repo = pygit2.init_repository(str(path), bare=True)

    @property
    def url(self) -> str:
        return f"file://{self.path}"

    def commit(self, branch: str = "master", files: Mapping[str, str | bytes] | None = None) -> str:
        """Commit ``files`` (name -> str or bytes) on top of ``branch``."""
        ref = f"refs/heads/{branch}"
        parent = self.repo.references.get(ref)
        parents = [parent.target] if parent is not None else []
        if parent is not None:
            head = self.repo[parent.target]
            assert isinstance(head, pygit2.Commit), head
            builder = self.repo.TreeBuilder(head.tree)
        else:
            builder = self.repo.TreeBuilder()
        files = files or {"policy.rego": f"package p\n# {time.time_ns()}\n"}
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            builder.insert(name, self.repo.create_blob(data), pygit2.enums.FileMode.BLOB)
        oid = self.repo.create_commit(
            ref, _SIG, _SIG, f"commit on {branch}", builder.write(), parents
        )
        return str(oid)

    def branch(self, name: str, from_branch: str = "master") -> None:
        target = self.repo.references[f"refs/heads/{from_branch}"].target
        self.repo.references.create(f"refs/heads/{name}", target)

    def delete(self, branch: str) -> None:
        self.repo.references.delete(f"refs/heads/{branch}")


@pytest.fixture
def make_origin() -> Iterator[Callable[[Path], GitOrigin]]:
    """A factory of GitOrigin: an origin at a path, with branches master, dev and feature/x.

    The origin has ``master`` and the branches ``dev`` and ``feature/x``.
    """
    made: list[GitOrigin] = []

    def _make(path: Path) -> GitOrigin:
        origin = GitOrigin(path)
        origin.commit("master", {"policy.rego": "package p\n", "data.json": "{}"})
        origin.branch("dev")
        origin.commit("dev", {"dev.rego": "package dev\n"})
        origin.branch("feature/x")
        made.append(origin)
        return origin

    yield _make
    for origin in made:
        origin.repo.free()


@pytest.fixture
def git_origin(tmp_path: Path, make_origin: Callable[[Path], GitOrigin]) -> GitOrigin:
    """An origin in ``tmp_path / "origin.git"`` (see make_origin)."""
    return make_origin(tmp_path / "origin.git")


class _Holder:
    """A TCP listener on localhost that takes connections and never answers: a black-holed remote.

    A connection is closed once its client has closed it, so that this side holds no descriptor for
    a client that is gone.
    """

    def __init__(self) -> None:
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self._sock.settimeout(0.0)
        self.port: int = self._sock.getsockname()[1]
        self._selector = selectors.DefaultSelector()
        self._selector.register(self._sock, selectors.EVENT_READ)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            for key, _ in self._selector.select(timeout=0.1):
                if key.fileobj is self._sock:
                    try:
                        conn, _ = self._sock.accept()
                    except OSError:
                        continue
                    conn.settimeout(0.0)
                    self._selector.register(conn, selectors.EVENT_READ)
                    continue
                conn = cast(socket.socket, key.fileobj)
                try:
                    data = conn.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    self._selector.unregister(conn)
                    conn.close()
        for key in list(self._selector.get_map().values()):
            cast(socket.socket, key.fileobj).close()
        self._selector.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)


@pytest.fixture
def blackhole() -> Iterator[int]:
    """The port of a local TCP endpoint that accepts and never answers."""
    holder = _Holder()
    yield holder.port
    holder.close()


class Dripper:
    """A local HTTP endpoint that answers every request with a 200 whose body never ends.

    The body grows by one more line every 50 ms. The transfer keeps making
    progress, so nothing short of a hard timeout stops a client.
    """

    def __init__(self) -> None:
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port: int = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self.bytes_sent = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._drip, args=(conn,), daemon=True).start()

    def _drip(self, conn: socket.socket) -> None:
        try:
            conn.recv(65536)
            conn.sendall(
                b"HTTP/1.0 200 OK\r\n"
                b"Content-Type: application/x-git-upload-pack-advertisement\r\n"
                b"\r\n001e# service=git-upload-pack\n0000"
            )
            i = 0
            while not self._stop.wait(0.05):
                line = f"{i:040x} refs/heads/drip-{i}\n".encode()
                conn.sendall(f"{len(line) + 4:04x}".encode() + line)
                self.bytes_sent += len(line) + 4
                i += 1
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self._stop.set()
        self._sock.close()


@pytest.fixture
def dripper() -> Iterator[Dripper]:
    """A local HTTP endpoint whose answer drips in forever."""
    server = Dripper()
    yield server
    server.close()


class GitHttpServer(ThreadingHTTPServer):
    """``git http-backend`` over HTTP on localhost, for the repositories under ``root``.

    ``redirect_to``: a base URL every plain-HTTP request is redirected to
    (302), path and query kept, before anything else. ``renames``: path
    prefixes a request is redirected from (301) to another on this server,
    the rest of its path and query kept, as a git host does for a renamed
    repository. ``tls``: when set, a
    connection that opens with a TLS handshake is served over TLS with this
    context, on the same port. ``authorization``: the exact Authorization
    header every request must carry, else 401. ``stall_after``: send only
    this many bytes of a pack (the answer to a fetch request), then hold
    the connection open until the server closes. The answer's
    Content-Length is the whole pack's, so the client waits for the rest.
    ``hold``: hold the answer
    to a fetch request until this event is set, then send it whole;
    ``held`` counts the answers held so far. ``error``: answer every
    request (once authorized) with a git ``ERR`` packet carrying this
    message, which git prints as a remote error. Every request's headers
    are kept in ``requests``, and its scheme (http or https) at the same
    index in ``schemes``; every POST's body, decompressed, in ``bodies``
    (a protocol-v2 fetch's ``ref-prefix`` lines are in its ls-refs body).
    """

    daemon_threads = True

    def __init__(self, root: Path) -> None:
        super().__init__(("127.0.0.1", 0), _GitHttpHandler)
        self.root = root
        self.redirect_to: str | None = None
        self.renames: dict[str, str] = {}
        self.tls: ssl.SSLContext | None = None
        self.authorization: str | None = None
        self.stall_after: int | None = None
        self.hold: threading.Event | None = None
        self.held = 0
        self.error: str | None = None
        self.stalled = threading.Event()
        self.release = threading.Event()
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.schemes: list[str] = []
        self.bodies: list[bytes] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def url(self, name: str, userinfo: str = "", scheme: str = "http") -> str:
        prefix = f"{userinfo}@" if userinfo else ""
        return f"{scheme}://{prefix}127.0.0.1:{self.server_address[1]}/{name}"

    @override
    def finish_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        # A TCP server's request is the connection's socket.
        assert isinstance(request, socket.socket)
        if self.tls is None or request.recv(1, socket.MSG_PEEK) != b"\x16":
            super().finish_request(request, client_address)
            return
        with self.tls.wrap_socket(request, server_side=True) as tls:
            super().finish_request(tls, client_address)

    def close(self) -> None:
        self.release.set()
        if self.hold is not None:
            self.hold.set()
        self.shutdown()
        self.server_close()


def _pkt_line(data: bytes) -> bytes:
    """``data`` as a git pkt-line: its length, header included, in 4 hex digits, then the data."""
    return b"%04x" % (len(data) + 4) + data


class _GitHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def _serve(self) -> None:
        server = cast(GitHttpServer, self.server)
        over_tls = isinstance(self.connection, ssl.SSLSocket)
        server.requests.append((self.command, self.path, dict(self.headers)))
        server.schemes.append("https" if over_tls else "http")
        if self._answered_without_git(server, over_tls=over_tls):
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        plain = body
        content_encoding = self.headers.get("Content-Encoding")
        if content_encoding is not None and content_encoding != "":
            plain = gzip.decompress(body)
        if self.command == "POST":
            server.bodies.append(plain)
        status, headers, payload = self._http_backend(server, body)
        asks_for_a_pack = self.command == "POST" and (
            b"command=fetch" in plain or b"want " in plain
        )
        stall = server.stall_after if asks_for_a_pack else None
        if asks_for_a_pack and server.hold is not None:
            server.held += 1
            server.hold.wait()
            if server.release.is_set():
                return
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        # The whole answer's length, a stalled one's too: a stall must hold the
        # client, which waits for the rest.
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if stall is None:
            self.wfile.write(payload)
            return
        self.wfile.write(payload[:stall])
        self.wfile.flush()
        server.stalled.set()
        server.release.wait()

    def _answered_without_git(self, server: GitHttpServer, *, over_tls: bool) -> bool:
        """Answer a redirect, a rename, a 401 or ``server.error``; whether it answered."""
        if server.redirect_to is not None and not over_tls:
            # The Location header carries the request's path: without CR and
            # LF, no request can add a header of its own to the answer.
            path = self.path.replace("\r", "").replace("\n", "")
            self.send_response(302)
            self.send_header("Location", server.redirect_to.rstrip("/") + path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        for old, new in server.renames.items():
            if self.path.startswith(old):
                self.send_response(301)
                self.send_header("Location", new + self.path[len(old) :])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True
        if (
            server.authorization is not None
            and self.headers.get("Authorization") != server.authorization
        ):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if server.error is not None:
            body = (
                _pkt_line(b"# service=git-upload-pack\n")
                + b"0000"
                + _pkt_line(f"ERR {server.error}".encode())
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return True
        return False

    def _http_backend(
        self, server: GitHttpServer, body: bytes
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        """Run git http-backend on the request with ``body``: its status, headers and payload."""
        path, _, query = self.path.partition("?")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", "/"),
            # As the root conftest gives every git of the test process.
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_PROJECT_ROOT": str(server.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": "127.0.0.1",
        }
        git_protocol = self.headers.get("Git-Protocol")
        if git_protocol is not None and git_protocol != "":
            env["GIT_PROTOCOL"] = git_protocol
        content_encoding = self.headers.get("Content-Encoding")
        if content_encoding is not None and content_encoding != "":
            env["HTTP_CONTENT_ENCODING"] = content_encoding
        out = subprocess.run(
            [on_path("git"), "http-backend"],
            input=body,
            env=env,
            capture_output=True,
            check=False,
        ).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status = 200
        headers: list[tuple[str, str]] = []
        for line in head.decode("latin-1").split("\r\n"):
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            elif key:
                headers.append((key, value.strip()))
        return status, headers, payload


@pytest.fixture
def make_git_http() -> Iterator[Callable[[Path], GitHttpServer]]:
    """A factory of GitHttpServer: a git HTTP server on a port of its own.

    Each serves the repositories in a directory (created).
    """
    servers: list[GitHttpServer] = []

    def _make(root: Path) -> GitHttpServer:
        root.mkdir(parents=True, exist_ok=True)
        servers.append(GitHttpServer(root))
        return servers[-1]

    yield _make
    for server in servers:
        server.close()


@pytest.fixture
def git_http(tmp_path: Path, make_git_http: Callable[[Path], GitHttpServer]) -> GitHttpServer:
    """A git HTTP server for the repositories in ``tmp_path / "served"``."""
    return make_git_http(tmp_path / "served")


class DumbHttpServer(ThreadingHTTPServer):
    """The files under ``root`` over HTTP on localhost, as a static web server serves them.

    No smart answer at info/refs. A repository's info/refs is
    written again (git update-server-info) each time it is asked for, as
    the post-update hook of such a server's repositories does.
    ``stall_after``: of a file larger than this, send this many bytes, then
    hold the connection until the server closes (its Content-Length is the
    whole file's, so the client waits for the rest).
    """

    daemon_threads = True

    def __init__(self, root: Path) -> None:
        handler = functools.partial(_DumbHttpHandler, directory=str(root))
        super().__init__(("127.0.0.1", 0), handler)
        self.root = root
        self.stall_after: int | None = None
        self.stalled = threading.Event()
        self.release = threading.Event()
        self.paths: list[str] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/{name}"

    def close(self) -> None:
        self.release.set()
        self.shutdown()
        self.server_close()


class _DumbHttpHandler(SimpleHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass

    @override
    def send_head(self) -> BinaryIO | None:
        server = cast(DumbHttpServer, self.server)
        server.paths.append(self.path)
        path = self.path.partition("?")[0]
        if path.endswith("/info/refs"):
            repo = server.root / path.removeprefix("/").removesuffix("/info/refs")
            subprocess.run(
                [shutil.which("git") or "git", "-C", str(repo), "update-server-info"],
                check=True,
                capture_output=True,
            )
        return super().send_head()

    @override
    def copyfile[S: (str, bytes)](
        self, source: SupportsRead[S], outputfile: SupportsWrite[S]
    ) -> None:
        server = cast(DumbHttpServer, self.server)
        # ``source`` is the file send_head opened, ``outputfile`` the connection's wfile.
        assert isinstance(source, io.BufferedIOBase)
        assert isinstance(outputfile, io.BufferedIOBase)
        size = os.fstat(source.fileno()).st_size
        if server.stall_after is None or size <= server.stall_after:
            shutil.copyfileobj(source, outputfile)
            return
        outputfile.write(source.read(server.stall_after))
        outputfile.flush()
        server.stalled.set()
        server.release.wait()


@pytest.fixture
def dumb_http(tmp_path: Path) -> Iterator[DumbHttpServer]:
    """A static HTTP server for the repositories in ``tmp_path / "served"``."""
    root = tmp_path / "served"
    root.mkdir()
    server = DumbHttpServer(root)
    yield server
    server.close()


@dataclass
class TlsCert:
    """A self-signed certificate for 127.0.0.1.

    ``path``, its PEM file, for a client to trust; ``context``, a server
    context that presents it.
    """

    path: Path
    context: ssl.SSLContext


@pytest.fixture
def tls_cert(tmp_path: Path) -> TlsCert:
    """A TlsCert, made for the test, valid for a day."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "tls-cert.pem"
    key_path = tmp_path / "tls-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return TlsCert(cert_path, context)


def all_processes() -> list[tuple[int, int, int, str]]:
    """(pid, parent pid, process group, command line) of every process.

    Read from /proc where there is one, else from ps.
    """
    if Path("/proc/self").is_dir():
        return _proc_processes()
    out = subprocess.run(
        [on_path("ps"), "-A", "-o", "pid=,ppid=,pgid=,args="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found: list[tuple[int, int, int, str]] = []
    for line in out.splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4:
            found.append((int(fields[0]), int(fields[1]), int(fields[2]), fields[3]))
    return found


def _proc_processes() -> list[tuple[int, int, int, str]]:
    found: list[tuple[int, int, int, str]] = []
    for entry in Path("/proc").iterdir():
        name = entry.name
        if not name.isdigit():
            continue
        try:
            with (entry / "stat").open(encoding="utf-8", errors="replace") as f:
                stat_fields = f.read().rpartition(")")[2].split()
            with (entry / "cmdline").open("rb") as f:
                args = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue  # gone meanwhile
        found.append((int(name), int(stat_fields[1]), int(stat_fields[2]), args))
    return found


def _processes_with(marker: str) -> list[tuple[int, int, str]]:
    return [(p, g, a) for p, _, g, a in all_processes() if marker in a]


@pytest.fixture
def processes_with() -> Callable[[str], list[tuple[int, int, str]]]:
    """A function giving (pid, process group, command line) of processes with a marker.

    Of every process whose command line holds ``marker``.
    """
    return _processes_with


@pytest.fixture
def git_groups(monkeypatch: pytest.MonkeyPatch) -> list[git_cli._Group]:
    """Every group git_cli makes, as it makes it.

    A group is there once its op's start is over: a test that stops an
    op with a cancel waits for one, so that the cancel stops git
    (SIGTERM, then the grace) rather than an op that has not started it
    yet.
    """
    made: list[git_cli._Group] = []

    class _Recorded(git_cli._Group):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(git_cli, "_Group", _Recorded)
    return made


@pytest.fixture
def process_table() -> Callable[[], list[tuple[int, int, int, str]]]:
    """all_processes, as a fixture."""
    return all_processes


def _without_sshd(reason: str) -> NoReturn:
    """Skip a test that needs sshd, or fail it with TESTS_REQUIRE_SSHD=1 in the environment.

    With TESTS_REQUIRE_SSHD=1 a skip would let it pass without running.
    """
    if os.environ.get("TESTS_REQUIRE_SSHD") == "1":
        pytest.fail(f"TESTS_REQUIRE_SSHD=1 and {reason}")
    pytest.skip(reason)


class Sshd:
    """An OpenSSH server on localhost, run as this user, that serves git through git-shell.

    It serves git to a client with a key. It has a host key of its own, of
    ``host_key_type``, which no known_hosts file names. ``config`` is added
    to its sshd_config.
    """

    def __init__(self, base: Path, host_key_type: str = "ed25519", config: str = "") -> None:
        sshd = shutil.which("sshd") or "/usr/sbin/sshd"
        if not Path(sshd).exists():
            _without_sshd("no sshd on this machine")
        git = on_path("git")
        exec_path = subprocess.run(
            [git, "--exec-path"], capture_output=True, text=True, check=True
        ).stdout.strip()
        base.mkdir(parents=True, exist_ok=True)
        self.base = base
        for name, key_type in (
            ("host_key", host_key_type),
            ("other_host_key", "ed25519"),
            ("client_key", "ed25519"),
        ):
            subprocess.run(
                [on_path("ssh-keygen"), "-q", "-t", key_type, "-N", "", "-f", str(base / name)],
                check=True,
                capture_output=True,
            )
        authorized = base / "authorized_keys"
        authorized.write_text((base / "client_key.pub").read_text())
        authorized.chmod(0o600)
        shell = base / "git-shell.sh"
        # sshd builds the session's env afresh: git-shell and upload-pack get
        # the root conftest's git config isolation only from here.
        shell.write_text(
            "#!/bin/sh\n"
            f"PATH={Path(git).parent}:/usr/bin:/bin; export PATH\n"
            "GIT_CONFIG_NOSYSTEM=1; export GIT_CONFIG_NOSYSTEM\n"
            f"GIT_CONFIG_GLOBAL={os.devnull}; export GIT_CONFIG_GLOBAL\n"
            f'exec {exec_path}/git-shell -c "$SSH_ORIGINAL_COMMAND"\n'
        )
        shell.chmod(0o755)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port: int = s.getsockname()[1]
        config_file = base / "sshd_config"
        config_file.write_text(
            f"Port {self.port}\nListenAddress 127.0.0.1\n"
            f"HostKey {base / 'host_key'}\nPidFile {base / 'sshd.pid'}\n"
            f"AuthorizedKeysFile {authorized}\nUsePAM no\nStrictModes no\n"
            "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
            f"PubkeyAuthentication yes\nForceCommand {shell}\n{config}"
        )
        self._proc = subprocess.Popen(
            [sshd, "-D", "-e", "-f", str(config_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 30
        while True:
            if self._proc.poll() is not None:
                assert self._proc.stderr is not None
                with self._proc.stderr as stderr:
                    err = stderr.read().decode(errors="replace")
                _without_sshd(f"sshd did not start: {err.strip()[-300:]}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    self.close()
                    _without_sshd("sshd did not start listening")
                time.sleep(0.05)

    def url(self, repo: Path) -> str:
        user = subprocess.run(
            [on_path("id"), "-un"], capture_output=True, text=True, check=True
        ).stdout.strip()
        return f"ssh://{user}@127.0.0.1:{self.port}{repo}"

    @property
    def client_key(self) -> str:
        return (self.base / "client_key").read_text()

    def public_key(self, name: str) -> str:
        return " ".join((self.base / f"{name}.pub").read_text().split()[:2])

    def close(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        if self._proc.stderr is not None:
            self._proc.stderr.close()


@pytest.fixture
def make_sshd(tmp_path: Path) -> Iterator[Callable[..., Sshd]]:
    """Makes local sshds serving git, given Sshd's arguments after its base directory.

    A skip where none can be started.
    """
    servers: list[Sshd] = []

    def make(**kwargs: Any) -> Sshd:
        server = Sshd(tmp_path / f"sshd-{len(servers)}", **kwargs)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture
def sshd(make_sshd: Callable[..., Sshd]) -> Sshd:
    """A local sshd serving git, or a skip where none can be started."""
    return make_sshd()


@pytest.fixture(params=["Etc/GMT-5", "Etc/GMT+5"], ids=["utc+5", "utc-5"])
def local_time_off_utc(request: pytest.FixtureRequest) -> Iterator[None]:
    """The process's local time zone five hours east, then west, of UTC.

    A local clock read as UTC is five hours off there.
    """
    before = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()
