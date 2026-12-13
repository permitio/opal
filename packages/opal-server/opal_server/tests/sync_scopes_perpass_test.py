"""sync_scopes runs its two passes, each bounded by SCOPES_GIT_MAX_WORKERS,
and a failed scope sync logs one error line, not a traceback.

Phase 1 (distinct repos, network clone/fetch) and phase 2 (scopes
reusing an already-handled repo, local change-check only) are both
capped at SCOPES_GIT_MAX_WORKERS. Phase 2 shares the loop's default
executor with policy-bundle serving, so it must honor the same knob
rather than a hard-coded floor (the earlier max(MAX_WORKERS, 32) made 32
a floor the knob could not lower and over-subscribed that pool).

With dozens of broken sources every pass logged ``Could not fetch policy
for scope ...`` with a ~40-line traceback per source, and the container log
rotated within minutes of a boot. The ERROR line names the scope, remote and
reason without a traceback; the traceback is logged at DEBUG only.
"""

import asyncio
from pathlib import Path

import pytest
from loguru import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import service as service_module
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService

BROKEN_URL = "http://broken.invalid/repo.git"


class FakeScopeRepository:
    def __init__(self, scopes):
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        await asyncio.sleep(0)
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self):
        await asyncio.sleep(0)
        return list(self._scopes.values())


def _scope(scope_id, url, branch="main"):
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch=branch,
            auth=NoAuthData(auth_type="none"),
        ),
        data={"entries": []},
    )


@pytest.fixture(autouse=True)
def clear_caches():
    GitPolicyFetcher.repos.clear()
    GitPolicyFetcher.repos_last_fetched.clear()
    GitPolicyFetcher.repo_locks.clear()
    yield
    GitPolicyFetcher.repos.clear()
    GitPolicyFetcher.repos_last_fetched.clear()
    GitPolicyFetcher.repo_locks.clear()


@pytest.mark.asyncio
async def test_both_passes_bounded_by_the_git_worker_knob(tmp_path, monkeypatch):
    # Phase 2 must honor SCOPES_GIT_MAX_WORKERS, not a hard floor: with the knob
    # at 2, phase 2 (6 duplicate scopes) must peak at <= 2, not 6. The old
    # max(MAX_WORKERS, 32) floor would let all 6 run at once (peak=6).
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 2)

    # 6 distinct repos, 2 scopes each -> 6 unique (phase 1), 6 duplicates (phase 2).
    scopes = []
    for r in range(6):
        scopes.append(_scope(f"s{r}a", f"https://git/r{r}.git"))
        scopes.append(_scope(f"s{r}b", f"https://git/r{r}.git"))

    svc = ScopesService(
        base_dir=tmp_path,
        scopes=FakeScopeRepository(scopes),
        pubsub_endpoint=None,
    )

    listed = {s.scope_id: s for s in scopes}
    in_flight = {True: 0, False: 0}
    peak = {True: 0, False: 0}

    # Keyword-only and exhaustive on purpose: this double is what pins the
    # call shape _sync_one uses, so a parameter silently dropped there (e.g.
    # honor_backoff, which decides whether the pass skips a failing source)
    # reddens here instead of shipping.
    async def fake_sync_scope(
        *, scope_id, force_fetch, notify_on_changes, honor_backoff, expected_source_id
    ):
        assert honor_backoff is True, "a periodic pass must honour the backoff"
        assert expected_source_id == GitPolicyFetcher.source_id(
            listed[scope_id].policy
        ), "a pass must name the clone it listed the scope under"
        in_flight[force_fetch] += 1
        peak[force_fetch] = max(peak[force_fetch], in_flight[force_fetch])
        await asyncio.sleep(0.02)
        in_flight[force_fetch] -= 1

    monkeypatch.setattr(svc, "sync_scope", fake_sync_scope)

    await svc.sync_scopes()

    # Phase 1 = force_fetch=True (network); phase 2 = force_fetch=False (local).
    assert peak[True] <= 2, f"phase 1 exceeded the git cap: peak={peak[True]}"
    assert peak[True] > 1, f"phase 1 ran serially, not concurrently: peak={peak[True]}"
    assert peak[False] <= 2, (
        f"phase 2 exceeded SCOPES_GIT_MAX_WORKERS (is the max(,32) floor back?): peak={peak[False]}"
    )
    assert peak[False] > 1, (
        f"phase 2 ran serially, not concurrently: peak={peak[False]}"
    )


class _ExplodingFetcher:
    """Stands in for GitPolicyFetcher: the sync raises the way a broken remote
    with a bad credential type does (an exception the clone path does not
    swallow itself)."""

    calls = 0

    def __init__(self, *a, **k):
        pass

    @staticmethod
    def source_id(source):
        return "src-1"

    async def fetch_and_notify_on_changes(self, **kwargs):
        _ExplodingFetcher.calls += 1
        raise ValueError("invalid credential type")


@pytest.fixture
def captured_logs():
    """Capture loguru RECORDS at DEBUG: each carries its level, message and
    whether an exception (traceback) is attached — which is exactly the
    property under test, and one that a text sink cannot attribute reliably."""
    records = []
    sink_id = logger.add(lambda m: records.append(m.record), level="DEBUG")
    yield records
    logger.remove(sink_id)


def _errors(records):
    return [r for r in records if r["level"].name == "ERROR"]


def _debug_tracebacks(records):
    return [
        r for r in records if r["level"].name == "DEBUG" and r["exception"] is not None
    ]


@pytest.mark.asyncio
async def test_failed_sync_logs_one_error_line_without_a_traceback(
    monkeypatch, tmp_path, captured_logs
):
    monkeypatch.setattr(service_module, "GitPolicyFetcher", _ExplodingFetcher)
    service = ScopesService(
        base_dir=Path(tmp_path),
        scopes=FakeScopeRepository([_scope("gitops-http401-0", BROKEN_URL)]),
        pubsub_endpoint=None,
    )

    await service.sync_scope(scope_id="gitops-http401-0", notify_on_changes=False)
    await service.sync_scope(scope_id="gitops-http401-0", notify_on_changes=False)

    errors = _errors(captured_logs)
    assert len(errors) == 2, [
        r["message"] for r in captured_logs
    ]  # one per failed sync, nothing extra
    for r in errors:
        msg = r["message"]
        assert "gitops-http401-0" in msg and "broken.invalid" in msg, msg
        assert "ValueError" in msg and "invalid credential type" in msg, msg
        # The traceback is NOT on the ERROR record...
        assert r["exception"] is None, (
            "ERROR record carries a traceback again — the log firehose is back"
        )
    # ...it is available at DEBUG for anyone chasing that source.
    tb = _debug_tracebacks(captured_logs)
    assert len(tb) == 2 and all("gitops-http401-0" in r["message"] for r in tb), [
        r["message"] for r in tb
    ]


@pytest.mark.asyncio
async def test_sync_scopes_pass_wrapper_also_stays_traceback_free(
    monkeypatch, tmp_path, captured_logs
):
    """The per-pass wrapper (_sync_one) catches anything sync_scope lets
    escape; make it explode there and check the same rule holds."""

    async def _boom(self, *a, **k):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(ScopesService, "sync_scope", _boom)
    service = ScopesService(
        base_dir=Path(tmp_path),
        scopes=FakeScopeRepository(
            [_scope("s1", BROKEN_URL), _scope("s2", BROKEN_URL)]
        ),
        pubsub_endpoint=None,
    )
    await service.sync_scopes(notify_on_changes=False)
    errors = _errors(captured_logs)
    assert len(errors) == 2 and all(
        "RuntimeError: store hiccup" in r["message"] for r in errors
    ), [r["message"] for r in captured_logs]
    assert all(r["exception"] is None for r in errors)
    assert len(_debug_tracebacks(captured_logs)) == 2, "one DEBUG traceback per failure"
