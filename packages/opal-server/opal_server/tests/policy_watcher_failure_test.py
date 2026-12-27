"""A policy watcher (outside scopes mode) that cannot get the policy repository fails out loud.

It logs an ERROR that says why, and takes the watcher's failure path (_fail:
the worker stops, and a new one starts), never a task that ends with nobody
looking.

A GIT_SSH_KNOWN_HOSTS (or a record path beside GIT_SSH_KEY_FILE) ssh cannot
use stops the server at start, and ``opal-server run`` before it starts an
engine; one that goes bad later fails the clone as any other git failure
does. So does a tracked branch that cannot be checked out, and anything else
the watcher's run raises.

A server with no policy repository to watch is no failure: it has no watcher.
"""

import asyncio
from pathlib import Path
from typing import Never, override

import opal_server.server as server_module
import pytest
import uvicorn
from opal_common.config import opal_common_config
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.git_utils.repo_cloner import RepoCloner
from opal_common.sources.base_policy_source import BasePolicySource
from opal_common.sources.git_policy_source import GitPolicySource
from opal_common.tests.keyless_start import free_port, keyless_env, run
from opal_common.tests.log_capture import CapturedRecords, capture_records
from opal_server import cli
from opal_server.config import PolicySourceTypes, opal_server_config
from opal_server.policy.watcher import task as watcher_task_module
from opal_server.policy.watcher.task import PolicyWatcherTask
from opal_server.tests.git_clone import run_git as _git
from opal_server.tests.webhook_secret_required_test import key_files
from tenacity import stop_after_attempt
from typer.testing import CliRunner

_SSH_URL = "git@git.example.test:org/policy.git"
_KEY = "-----BEGIN KEY-----_abc_-----END KEY-----"


@pytest.fixture(autouse=True)
def _keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KEY_FILE", str(tmp_path / "keys" / "key"))
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", None)


async def _run_watcher(
    source: BasePolicySource, monkeypatch: pytest.MonkeyPatch
) -> list[Exception]:
    """Start a watcher on ``source``; what its failure path got, once the run task ended."""
    watcher = PolicyWatcherTask(source, pubsub_endpoint=None)
    failed: list[Exception] = []
    real_fail = watcher._fail

    async def _fail(exc: Exception) -> None:
        failed.append(exc)
        await real_fail(exc)

    monkeypatch.setattr(watcher, "_fail", _fail)
    # The failure path's SIGTERM, which would stop the test run.
    monkeypatch.setattr(watcher_task_module.os, "kill", lambda _pid, _sig: None)

    async def _no_webhooks() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(watcher, "_listen_to_webhook_notifications", _no_webhooks)
    await watcher.start()
    run_task = watcher._tasks[-1]
    await asyncio.wait({run_task}, timeout=30)
    for _ in range(20):
        await asyncio.sleep(0)
    await watcher.stop()
    return failed


def _errors(logs: CapturedRecords) -> list[str]:
    return [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ssh_key", [_KEY, None], ids=["key", "no key"])
async def test_a_known_hosts_setting_ssh_cannot_use_fails_the_watcher(
    ssh_key: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting applies to every SSH policy repository, with POLICY_REPO_SSH_KEY or without it.

    Without it, the key is one in ~/.ssh, or an agent's.
    """
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))
    source = GitPolicySource(
        remote_source_url=_SSH_URL,
        local_clone_path=str(tmp_path / "clone"),
        branch_name="main",
        ssh_key=ssh_key,
    )

    with capture_records() as logs:
        failed = await _run_watcher(source, monkeypatch)

    assert len(failed) == 1, failed
    assert isinstance(failed[0], GitFailedError), failed
    assert any("GIT_SSH_KNOWN_HOSTS" in e for e in _errors(logs)), _errors(logs)


@pytest.mark.asyncio
async def test_a_tracked_branch_that_cannot_be_checked_out_fails_the_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone is there (a restart with POLICY_REPO_REUSE_CLONE_PATH); the branch is not in it."""
    origin = tmp_path / "origin"
    _git("init", "-q", "-b", "main", str(origin))
    (origin / "p.rego").write_text("package p\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-q", "-m", "c", cwd=origin)
    clone = tmp_path / "clone"
    _git("clone", "-q", str(origin), str(clone))
    source = GitPolicySource(
        remote_source_url=str(origin),
        local_clone_path=str(clone),
        branch_name="no-such-branch",
    )

    with capture_records() as logs:
        failed = await _run_watcher(source, monkeypatch)

    assert len(failed) == 1, failed
    assert isinstance(failed[0], GitFailedError), failed
    assert any("no-such-branch" in e for e in _errors(logs)), _errors(logs)


@pytest.mark.asyncio
async def test_a_clone_of_another_repository_fails_the_watcher_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ERROR names the clone's remote, without the password in its URL.

    The clone is there (a restart with POLICY_REPO_REUSE_CLONE_PATH), and its
    remote is another repository's.
    """
    origin = tmp_path / "origin"
    _git("init", "-q", "-b", "main", str(origin))
    (origin / "p.rego").write_text("package p\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-q", "-m", "c", cwd=origin)
    clone = tmp_path / "clone"
    _git("clone", "-q", str(origin), str(clone))
    _git("remote", "set-url", "origin", "https://u:s3cret@other.test/x.git", cwd=clone)
    source = GitPolicySource(
        remote_source_url=str(origin),
        local_clone_path=str(clone),
        branch_name="main",
    )

    with capture_records() as logs:
        failed = await _run_watcher(source, monkeypatch)

    assert len(failed) == 1, failed
    assert isinstance(failed[0], GitFailedError), failed
    errors = _errors(logs)
    refusals = [e for e in errors if "wrong remote url" in e]
    assert len(refusals) == 1, errors
    assert "other.test/x.git" in refusals[0], errors
    assert not any("s3cret" in e for e in errors), errors


@pytest.mark.asyncio
async def test_a_clone_that_gives_up_fails_the_watcher_with_git_s_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last ERROR is git's, not the retry library's, with no password of the URL.

    No ERROR has a traceback, which would show git's error as it is.
    """
    # One try, and no time limit: however slowly git starts, the error is its own.
    monkeypatch.setattr(RepoCloner, "DEFAULT_RETRY_CONFIG", {"stop": stop_after_attempt(1)})
    source = GitPolicySource(
        remote_source_url=f"http://u:s3cret@127.0.0.1:{free_port()}/org/policy.git",
        local_clone_path=str(tmp_path / "clone"),
        branch_name="main",
    )

    with capture_records() as logs:
        failed = await _run_watcher(source, monkeypatch)

    assert len(failed) == 1, failed
    assert isinstance(failed[0], GitFailedError), failed
    errors = _errors(logs)
    assert "unable to access" in errors[-1], errors
    assert not any("RetryError" in e or "Future" in e for e in errors), errors
    assert not any("s3cret" in e for e in errors), errors
    assert all(r["exception"] is None for r in logs.emitted)


@pytest.mark.parametrize("unset", [None, ""])
@pytest.mark.parametrize(
    ("source_type", "setting"),
    [(PolicySourceTypes.Git, "POLICY_REPO_URL"), (PolicySourceTypes.Api, "POLICY_BUNDLE_URL")],
)
@pytest.mark.asyncio
async def test_a_server_without_a_policy_repository_keeps_its_leader(
    source_type: str,
    setting: str,
    unset: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One WARNING, and the leader holds its lock on the keepalive, as with the watcher off.

    Another worker that led after it would send a keepalive of its own.
    """

    class _Keepalive:
        def __init__(self) -> None:
            self.waited_for, self.done = asyncio.Event(), asyncio.Event()

        def start(self) -> None:
            pass

        async def wait_until_done(self) -> None:
            self.waited_for.set()
            await self.done.wait()

    monkeypatch.setattr(server_module, "configure_logs", lambda: None)
    for name, value in {
        "SCOPES": False,
        "POLICY_SOURCE_TYPE": source_type,
        setting: unset,
        "POLICY_REPO_CLONE_PATH": str(tmp_path / "regoclone"),
        "LEADER_LOCK_FILE_PATH": str(tmp_path / "leader.lock"),
    }.items():
        monkeypatch.setattr(opal_server_config, name, value)
    server = server_module.OpalServer(
        init_policy_watcher=True, broadcaster_uri=None, enable_jwks_endpoint=False
    )
    keepalive = _Keepalive()
    monkeypatch.setattr(server, "broadcast_keepalive", keepalive)
    stopped: list[str] = []
    monkeypatch.setattr(server, "_graceful_shutdown", lambda: stopped.append("the worker"))

    with capture_records() as logs:
        leading = asyncio.create_task(server.start_server_background_tasks())
        waiting = asyncio.create_task(keepalive.waited_for.wait())
        async with asyncio.timeout(30):
            await asyncio.wait({leading, waiting}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        led = not leading.done()
        keepalive.done.set()
        await asyncio.wait_for(leading, timeout=30)

    assert led
    assert stopped == []
    warnings = [r["message"] for r in logs.deployed if r["level"].name == "WARNING"]
    assert [f"{setting} is unset" in line for line in warnings].count(True) == 1, warnings


class _Broken(BasePolicySource):
    @override
    async def get_initial_policy_state_from_remote(self) -> Never:
        msg = "something nobody expected"
        raise RuntimeError(msg)

    @override
    async def _check_for_changes(self) -> None:
        pass


@pytest.mark.asyncio
async def test_anything_else_the_watcher_s_run_raises_fails_the_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _Broken(remote_source_url="x", local_clone_path=str(tmp_path))

    with capture_records() as logs:
        failed = await _run_watcher(source, monkeypatch)

    assert len(failed) == 1, failed
    assert isinstance(failed[0], RuntimeError), failed
    assert any("something nobody expected" in e for e in _errors(logs)), _errors(logs)


@pytest.mark.parametrize("ssh_key", [_KEY, None], ids=["key", "no key"])
@pytest.mark.parametrize(
    ("known_hosts", "url", "starts"),
    [
        ("missing", _SSH_URL, False),
        ("with space", _SSH_URL, False),
        ("readable", _SSH_URL, True),
        ("missing", "https://git.example.test/org/policy.git", True),
    ],
)
def test_a_server_whose_policy_repo_ssh_cannot_use_the_known_hosts_does_not_start(
    *,
    known_hosts: str,
    url: str,
    starts: bool,
    ssh_key: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_module, "configure_logs", lambda: None)
    path = tmp_path / ("known hosts" if known_hosts == "with space" else "known_hosts")
    if known_hosts != "missing":
        path.write_text("")
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(path))
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_SSH_KEY", ssh_key)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)

    def _start() -> None:
        server_module.OpalServer(
            init_policy_watcher=True, broadcaster_uri=None, enable_jwks_endpoint=False
        )

    if starts:
        _start()
        return
    with (
        capture_records() as logs,
        pytest.raises(ValueError, match="GIT_SSH_KNOWN_HOSTS"),
    ):
        _start()
    assert any("GIT_SSH_KNOWN_HOSTS" in e for e in _errors(logs)), _errors(logs)


_POLICY_REPO_REFUSAL = "Cannot start with this policy repository: GIT_SSH_KNOWN_HOSTS="


@pytest.mark.parametrize("engine_type", ["uvicorn", "gunicorn"])
def test_opal_server_run_refuses_a_known_hosts_setting_ssh_cannot_use(
    engine_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``opal-server run`` refuses before it starts either engine.

    It writes the server's own line on stderr and exits with code 1.

    Mutation: without the check in ``run``, the engine starts.
    """
    started: list[str] = []
    monkeypatch.setenv("UVICORN_NUM_WORKERS", "1")  # run sets it: put back after the test
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_k: started.append("uvicorn"))
    monkeypatch.setattr(cli, "run_gunicorn", lambda *_a, **_k: started.append("gunicorn"))
    monkeypatch.setattr("opal_server.server.configure_logs", lambda: None)
    missing = tmp_path / "known_hosts"
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(missing))
    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    monkeypatch.setattr(opal_server_config, "REPO_WATCHER_ENABLED", True)
    monkeypatch.setattr(opal_server_config, "POLICY_SOURCE_TYPE", PolicySourceTypes.Git)
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", _SSH_URL)

    result = CliRunner().invoke(cli.app, ["run", "--engine-type", engine_type])

    assert result.exit_code == 1, result.output
    assert result.stderr == (f"{_POLICY_REPO_REFUSAL}{str(missing)!r}: no readable file there\n")
    assert started == []


def test_opal_server_run_with_a_known_hosts_setting_ssh_cannot_use_exits(tmp_path: Path) -> None:
    """With two uvicorn workers, the command ends at once with the server's line.

    It runs in a new interpreter with two uvicorn workers, as a deployment runs it.

    Mutation: without the check in ``run``, each worker stops on the setting
    and uvicorn starts it again without end.
    """
    env = keyless_env(
        **key_files(tmp_path),
        OPAL_POLICY_REPO_URL=_SSH_URL,
        OPAL_POLICY_REPO_WEBHOOK_SECRET="w" * 16,
        OPAL_GIT_SSH_KNOWN_HOSTS=str(tmp_path / "known_hosts"),
        OPAL_SERVER_WORKER_COUNT="2",
        OPAL_SERVER_HOST="127.0.0.1",
        OPAL_SERVER_BIND_PORT=str(free_port()),
    )
    for name in ("OPAL_SCOPES", "OPAL_POLICY_SOURCE_TYPE", "OPAL_REPO_WATCHER_ENABLED"):
        env.pop(name, None)
    command = ["-c", "from opal_server.cli import cli; cli()", "run"]

    result = run(command, env, tmp_path)

    assert result.returncode == 1, result.stderr
    assert _POLICY_REPO_REFUSAL in result.stderr
    assert "Traceback" not in result.stderr
    assert "Starting OPAL Server" not in result.stdout
