"""What a client holds while its scope is not stored.

That is before its first PUT /scopes, and after DELETE /scopes removes it. Once the scope is
stored, the client loads its policy with no restart, and /ready answers 200.

A real OpalServer in scopes mode and a real OpalClient run each in a process
of their own, as in data_updater_test. The server's scope
store is the Redis on 127.0.0.1:6379, the unit job's service; the tests skip
where no Redis answers there. Both policy sources (the default scope's,
POLICY_REPO_URL, and the client's scope's) are git repositories on local disk,
which a scope may use with OPAL_SCOPES_GIT_ALLOW_LOCAL_SOURCES.

The client's scope is not stored when it connects, so what it loads first is
what OPAL_SCOPES_MISSING_SCOPE says: with not_found its policy request gets a
404 and it holds no policy; with default it gets the default scope's policy.
Once PUT /scopes stores the scope, the server's sync tells the scope's clients
on the scope's policy topics, and the client loads the scope's own policy.
A client whose scope is deleted under not_found keeps the policy it holds.

The client runs without its data updater, so /ready answers for the policy
alone. Its policy store keeps the bundles it is given and counts its
transactions as the OPA store does (OpaTransactionLogState), so /ready
answers as it would with OPA.

A wait fails as soon as the server or the client process ends, with its exit
code, rather than when it runs out. Both processes end with the test's own
process, so a run that ends before the teardown, as pytest-timeout ends one,
leaves neither running.
"""

import multiprocessing
import os
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast, override

import pytest
import redis
import requests
import uvicorn
from opal_client import OpalClient
from opal_client.config import opal_client_config
from opal_client.policy.options import ConnRetryOptions
from opal_client.policy_store.mock_policy_store_client import MockPolicyStoreClient
from opal_client.policy_store.opa_client import OpaTransactionLogState
from opal_client.policy_store.schemas import PolicyStoreTypes
from opal_common import retry_waits
from opal_common.schemas.policy import PolicyBundle  # read at runtime, see set_policies
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.keyless_start import free_port
from opal_server.config import opal_server_config
from opal_server.server import OpalServer

REDIS_HOST = "127.0.0.1"
REDIS_PORT = 6379
#: The prefix of the keys the server stores its scopes under (ScopeRepository).
SCOPE_KEYS = "permit.io/Scope:"
#: The client's route that answers what its policy store holds.
HELD_POLICY_ROUTE = "/test/held_policy"
#: How long a process may take to start, and the client to load a policy: guards
#: that only turn a hang into a failure.
START_SECONDS = 30
LOAD_SECONDS = 30
#: How often a wait checks again, and how long one request, to the server, the
#: client or Redis, may take. A wait's request that times out is tried again.
POLL_SECONDS = 0.2
REQUEST_SECONDS = 30
#: How long a process killed at teardown may take to end: a guard as well.
JOIN_SECONDS = 30
#: More than the suite's timeout (pyproject.toml): a test's waits take up to 2 x START_SECONDS +
#: 4 x LOAD_SECONDS together, each one request more, and it makes up to ten more
#: requests, its teardown's included, and the teardown joins two processes. A wait that runs
#: out then fails the test with its own message, and the teardown kills the processes, before
#: pytest-timeout ends the whole run.
TEST_SECONDS = 2 * START_SECONDS + 4 * LOAD_SECONDS + 16 * REQUEST_SECONDS + 2 * JOIN_SECONDS

DEFAULT_REGO = "package default_scope\n\nallow := true\n"
SCOPE_REGO = "package own_scope\n\nallow := true\n"
CHANGED_SCOPE_REGO = "package own_scope\n\nallow := false\n"


def _redis_answers() -> bool:
    try:
        with socket.create_connection((REDIS_HOST, REDIS_PORT), timeout=1) as sock:
            sock.sendall(b"PING\r\n")
            return sock.recv(7) == b"+PONG\r\n"
    except OSError:
        return False


pytestmark = [
    # With TESTS_REQUIRE_REDIS=1, as in CI, the tests run and fail without one.
    pytest.mark.skipif(
        os.environ.get("TESTS_REQUIRE_REDIS") != "1" and not _redis_answers(),
        reason=(
            f"no Redis answers PING on {REDIS_HOST}:{REDIS_PORT} without a password: "
            "the scopes server stores its scopes there. Skipped rather than passed."
        ),
    ),
    pytest.mark.timeout(TEST_SECONDS),
]


class _Held(TypedDict):
    """What the client's policy store holds, as the client's test route answers it."""

    hash: str | None
    modules: dict[str, str]
    policy_errors: list[str]


class _PolicyKeepingStore(MockPolicyStoreClient):
    """A policy store that keeps the policy modules of the bundles it is given.

    It counts its transactions as the OPA store does, with the data updater off: it is
    ready once a policy transaction succeeded.
    """

    def __init__(self) -> None:
        super().__init__()
        self._state = OpaTransactionLogState(data_updater_enabled=False)
        self._hash: str | None = None
        self._modules: dict[str, str] = {}
        self._policy_errors: list[str] = []

    # the store's transaction proxy reads this signature, annotations included, at runtime
    @override
    async def set_policies(self, bundle: PolicyBundle, transaction_id: str | None = None) -> None:
        if bundle.old_hash is None:
            self._modules = {}
        elif bundle.deleted_files is not None:
            for path in bundle.deleted_files.policy_modules:
                self._modules.pop(str(path), None)
        for module in bundle.policy_modules:
            self._modules[module.path] = module.rego
        self._hash = bundle.hash

    @override
    async def get_policy_version(self) -> str | None:
        return self._hash

    @override
    async def log_transaction(self, transaction: StoreTransaction) -> None:
        self._state.process_transaction(transaction)
        if transaction.transaction_type == TransactionType.policy and not transaction.success:
            self._policy_errors.append(transaction.error)

    @override
    async def is_ready(self) -> bool:
        return self._state.ready

    def held(self) -> _Held:
        return {
            "hash": self._hash,
            "modules": self._modules,
            "policy_errors": self._policy_errors,
        }


def _end_with_the_test() -> None:
    """Ends this process once the test's process is gone.

    The teardown kills it, but a run can end before its teardown: pytest-timeout ends one
    with os._exit.
    """
    test_process = multiprocessing.parent_process()
    if test_process is None:
        msg = "run in a process the test started, not in the test's own"
        raise RuntimeError(msg)

    def end() -> None:
        test_process.join()
        os._exit(1)

    threading.Thread(target=end, name="end-with-the-test", daemon=True).start()


def _run_server(settings: dict[str, object], port: int) -> None:
    """A scopes server on ``port``.

    Its leader stores the default scope from POLICY_REPO_URL and syncs every stored scope.
    One process, so no broadcaster.
    """
    _end_with_the_test()
    for name, value in settings.items():
        setattr(opal_server_config, name, value)
    server = OpalServer(init_policy_watcher=True, enable_jwks_endpoint=False)
    uvicorn.run(server.app, host="127.0.0.1", port=port)


def _run_client(scope_id: str, server_port: int, port: int) -> None:
    """A client of ``scope_id`` on ``port``, without a data updater."""
    _end_with_the_test()
    opal_client_config.SCOPE_ID = scope_id
    opal_client_config.SERVER_URL = f"http://127.0.0.1:{server_port}"
    opal_client_config.SERVER_PUBSUB_URL = f"ws://127.0.0.1:{server_port}/ws"
    opal_client_config.DATA_UPDATER_ENABLED = False
    # One attempt per policy fetch, and none later: a retry of the first fetch
    # could run after the PUT and load the scope's policy without the message
    # the PUT's sync publishes, which is what is tested.
    opal_client_config.POLICY_UPDATER_CONN_RETRY = ConnRetryOptions(attempts=1, wait_time=0)
    for wait in ("FIRST_RETRY_WAIT_SECONDS", "MAX_RETRY_WAIT_SECONDS"):
        setattr(retry_waits, wait, 3600)
    store = _PolicyKeepingStore()
    client = OpalClient(policy_store_type=PolicyStoreTypes.MOCK, policy_store=store)

    @client.app.get(HELD_POLICY_ROUTE, response_model=None)
    async def held_policy() -> _Held:
        return store.held()

    uvicorn.run(client.app, host="127.0.0.1", port=port)


class _Processes:
    """The processes a test started, by name."""

    def __init__(self) -> None:
        self._started: dict[str, multiprocessing.Process] = {}

    def start(self, name: str, target: Callable[..., None], *args: object) -> None:
        process = multiprocessing.Process(target=target, args=args, name=name, daemon=True)
        process.start()
        self._started[name] = process

    def wait_for(self, what: str, check: Callable[[], bool], seconds: float) -> None:
        """Waits until ``check`` holds.

        Fails as soon as a process ended, and after ``seconds``. A check whose request is
        refused or times out has not held yet.
        """
        deadline = time.monotonic() + seconds
        while True:
            for name, process in self._started.items():
                if process.exitcode is not None:
                    pytest.fail(
                        f"the {name} process ended with exit code {process.exitcode} "
                        f"while waiting until {what}; its output is in the captured "
                        "stderr"
                    )
            failed = ""
            try:
                if check():
                    return
            except (requests.ConnectionError, requests.Timeout) as error:
                failed = f"; its last request failed: {error!r}"
            if time.monotonic() > deadline:
                pytest.fail(f"not within {seconds}s: {what}{failed}")
            time.sleep(POLL_SECONDS)

    def kill(self) -> list[str]:
        """Kills every process; returns those still running JOIN_SECONDS later."""
        for process in self._started.values():
            process.kill()
        running = []
        for name, process in self._started.items():
            process.join(JOIN_SECONDS)
            if process.exitcode is None:
                running.append(f"{name} (pid {process.pid})")
        return running


def _git(*args: str) -> str:
    result = subprocess.run(  # git, with the test's own arguments
        [  # noqa: S607  # the git on PATH, as a developer's shell runs it
            "git",
            "-c",
            "user.name=opal-test",
            "-c",
            "user.email=opal-test@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@dataclass
class _Repo:
    path: Path
    url: str
    head: str
    module: str
    rego: str


def _policy_repo(path: Path, module: str, rego: str) -> _Repo:
    """A repository at ``path`` whose master holds one policy module."""
    _git("init", "-q", "-b", "master", str(path))
    return _commit_module(path, module, rego)


def _commit_module(path: Path, module: str, rego: str) -> _Repo:
    """Commits ``rego`` as ``module`` on the checked out branch."""
    (path / module).write_text(rego)
    _git("-C", str(path), "add", module)
    _git("-C", str(path), "commit", "-q", "-m", f"set {module}")
    head = _git("-C", str(path), "rev-parse", "HEAD")
    return _Repo(path=path, url=f"file://{path}", head=head, module=module, rego=rego)


def _redis(db: int) -> redis.Redis:
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=db,
        socket_connect_timeout=REQUEST_SECONDS,
        socket_timeout=REQUEST_SECONDS,
    )


def _db_without_scopes() -> int:
    """A database of the Redis that holds no scope.

    The server stores its default scope there and syncs every scope it finds.
    """
    for db in range(15, 0, -1):
        with _redis(db) as client:
            try:
                if next(client.scan_iter(f"{SCOPE_KEYS}*"), None) is None:
                    return db
            except redis.ResponseError:
                continue  # the Redis has fewer databases
    message = f"every database of the Redis on {REDIS_HOST}:{REDIS_PORT} holds scopes"
    if os.environ.get("TESTS_REQUIRE_REDIS") == "1":
        pytest.fail(message)
    pytest.skip(message)


def _answers(url: str, status: int) -> Callable[[], bool]:
    return lambda: requests.get(url, timeout=REQUEST_SECONDS).status_code == status


@dataclass
class _Stack:
    processes: _Processes
    server_url: str
    client_url: str
    scope_id: str
    default: _Repo
    scope: _Repo

    def wait_for(self, what: str, check: Callable[[], bool]) -> None:
        self.processes.wait_for(what, check, LOAD_SECONDS)

    def held(self) -> _Held:
        response = requests.get(f"{self.client_url}{HELD_POLICY_ROUTE}", timeout=REQUEST_SECONDS)
        response.raise_for_status()
        return cast(_Held, response.json())

    def ready_status(self) -> int:
        return requests.get(f"{self.client_url}/ready", timeout=REQUEST_SECONDS).status_code

    def holds(self, repo: _Repo) -> Callable[[], bool]:
        return lambda: self.held()["hash"] == repo.head

    def policy_request_ended(self) -> bool:
        held = self.held()
        return held["hash"] is not None or bool(held["policy_errors"])

    def ready_answers(self, status: int) -> Callable[[], bool]:
        return lambda: self.ready_status() == status

    def store_scope(self) -> None:
        response = requests.put(
            f"{self.server_url}/scopes",
            json={
                "scope_id": self.scope_id,
                "policy": {
                    "source_type": "git",
                    "url": self.scope.url,
                    "branch": "master",
                    "auth": {"auth_type": "none"},
                },
            },
            timeout=REQUEST_SECONDS,
        )
        assert response.status_code == 201, response.text

    def delete_scope(self) -> None:
        response = requests.delete(
            f"{self.server_url}/scopes/{self.scope_id}", timeout=REQUEST_SECONDS
        )
        assert response.status_code == 204, response.text

    def refetch_policy(self) -> None:
        """Has the client fetch its whole policy again."""
        response = requests.post(
            f"{self.client_url}/policy-updater/trigger", timeout=REQUEST_SECONDS
        )
        assert response.status_code == 200, response.text


@pytest.fixture
def start_stack(tmp_path: Path) -> Iterator[Callable[[str], _Stack]]:
    """Starts a scopes server with OPAL_SCOPES_MISSING_SCOPE set as asked.

    Once it serves the default scope's policy, it starts a client of a scope that is not
    stored.
    """
    processes = _Processes()
    stored: list[tuple[int, list[str]]] = []

    def start(missing_scope: str) -> _Stack:
        default = _policy_repo(tmp_path / "default-repo", "default.rego", DEFAULT_REGO)
        scope = _policy_repo(tmp_path / "scope-repo", "scope.rego", SCOPE_REGO)
        scope_id = f"late-{uuid.uuid4().hex[:12]}"
        db = _db_without_scopes()
        stored.append((db, [f"{SCOPE_KEYS}default", f"{SCOPE_KEYS}{scope_id}"]))
        server_port, client_port = free_port(), free_port()
        settings = {
            "SCOPES": True,
            "REDIS_URL": f"redis://{REDIS_HOST}:{REDIS_PORT}/{db}",
            "BASE_DIR": str(tmp_path / "server"),
            "LEADER_LOCK_FILE_PATH": str(tmp_path / "leader.lock"),
            "POLICY_REPO_URL": default.url,
            "POLICY_REPO_MAIN_BRANCH": "master",
            "SCOPES_GIT_ALLOW_LOCAL_SOURCES": True,
            "SCOPES_MISSING_SCOPE": missing_scope,
        }
        processes.start("server", _run_server, settings, server_port)
        server_url = f"http://127.0.0.1:{server_port}"
        processes.wait_for(
            "the server serves the default scope's policy",
            _answers(f"{server_url}/scopes/default/policy", 200),
            START_SECONDS,
        )

        processes.start("client", _run_client, scope_id, server_port, client_port)
        client_url = f"http://127.0.0.1:{client_port}"
        processes.wait_for(
            "the client answers",
            _answers(f"{client_url}{HELD_POLICY_ROUTE}", 200),
            START_SECONDS,
        )
        return _Stack(processes, server_url, client_url, scope_id, default, scope)

    yield start

    running = processes.kill()
    for db, keys in stored:
        with _redis(db) as client:
            client.delete(*keys)
    assert not running, f"still running {JOIN_SECONDS}s after SIGKILL: {running}"


def test_not_found_client_holds_no_policy_until_its_scope_is_stored(
    start_stack: Callable[[str], _Stack],
) -> None:
    stack = start_stack("not_found")

    stack.wait_for("the client's first policy request ends", stack.policy_request_ended)
    held = stack.held()
    assert held["hash"] is None, held
    assert held["modules"] == {}, held
    assert "404" in held["policy_errors"][0], held
    assert stack.ready_status() == 503

    stack.store_scope()

    stack.wait_for("the client loads its scope's policy", stack.holds(stack.scope))
    loaded = stack.held()
    assert loaded["modules"] == {stack.scope.module: stack.scope.rego}
    # The store that recorded the 404 holds the policy: the client did not restart.
    assert loaded["policy_errors"] == held["policy_errors"], loaded
    stack.wait_for("/ready answers 200", stack.ready_answers(200))


def test_default_client_moves_to_its_scope_once_stored(
    start_stack: Callable[[str], _Stack],
) -> None:
    stack = start_stack("default")

    stack.wait_for("the client loads the default scope's policy", stack.holds(stack.default))
    assert stack.held()["modules"] == {stack.default.module: stack.default.rego}
    stack.wait_for("/ready answers 200", stack.ready_answers(200))

    stack.store_scope()

    stack.wait_for("the client loads its scope's policy", stack.holds(stack.scope))
    assert stack.held()["modules"] == {stack.scope.module: stack.scope.rego}
    assert stack.ready_status() == 200


def test_not_found_client_keeps_its_policy_once_its_scope_is_deleted(
    start_stack: Callable[[str], _Stack],
) -> None:
    stack = start_stack("not_found")
    stack.wait_for("the client's first policy request ends", stack.policy_request_ended)
    stack.store_scope()
    stack.wait_for("the client loads its scope's policy", stack.holds(stack.scope))
    before = stack.held()

    stack.delete_scope()
    stack.refetch_policy()

    stack.wait_for(
        "the client's policy request for the deleted scope ends",
        lambda: stack.held() != before,
    )
    after = stack.held()
    assert after["hash"] == stack.scope.head, after
    assert after["modules"] == {stack.scope.module: stack.scope.rego}, after
    assert "404" in after["policy_errors"][-1], after
    assert stack.ready_status() == 200

    changed = _commit_module(stack.scope.path, stack.scope.module, CHANGED_SCOPE_REGO)
    stack.store_scope()

    stack.wait_for("the client loads its scope's new commit", stack.holds(changed))
    assert stack.held()["modules"] == {changed.module: changed.rego}
