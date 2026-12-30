"""sync_scopes bounds its two passes, and a failed scope sync logs one error line.

sync_scopes runs its two passes, each bounded by SCOPES_GIT_MAX_WORKERS,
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
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never, cast

import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from loguru import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.schemas.scopes import Scope
from opal_common.tests.loop_clock import loop_turns
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes import service as service_module
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.git_clone import cleared_fetcher_caches
from opal_server.tests.scope_fakes import YieldingScopeStore as FakeScopeRepository
from opal_server.tests.scope_fakes import git_scope as _scope

if TYPE_CHECKING:
    from loguru import Record


BROKEN_URL = "http://broken.invalid/repo.git"


@pytest.fixture(autouse=True)
def clear_caches() -> Iterator[None]:
    yield from cleared_fetcher_caches()


@pytest.mark.asyncio
async def test_both_passes_bounded_by_the_git_worker_knob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Phase 2 must honor SCOPES_GIT_MAX_WORKERS, not a hard floor: with the knob
    # at 2, phase 2 (6 duplicate scopes) must peak at <= 2, not 6. The old
    # max(MAX_WORKERS, 32) floor would let all 6 run at once (peak=6).
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 2)

    # 6 distinct repos, 2 scopes each -> 6 unique (phase 1), 6 duplicates (phase 2).
    scopes: list[Scope] = []
    for r in range(6):
        scopes.append(_scope(f"s{r}a", f"https://git/r{r}.git"))
        scopes.append(_scope(f"s{r}b", f"https://git/r{r}.git"))

    svc = ScopesService(
        base_dir=tmp_path,
        scopes=cast(ScopeRepository, FakeScopeRepository(scopes)),
        pubsub_endpoint=PubSubEndpoint(),
    )

    listed = {s.scope_id: s for s in scopes}
    in_flight = {True: 0, False: 0}
    peak = {True: 0, False: 0}

    # Keyword-only and exhaustive on purpose: this double is what pins the
    # call shape _sync_one uses, so a parameter silently dropped there (e.g.
    # honor_backoff, which decides whether the pass skips a failing source)
    # reddens here instead of shipping.
    async def fake_sync_scope(
        *,
        scope_id: str,
        force_fetch: bool,
        notify_on_changes: bool,
        honor_backoff: bool,
        expected_source_id: str,
        reads: asyncio.Semaphore,
    ) -> None:
        del notify_on_changes, reads  # as _sync_one passes them; the bounds are what count
        assert honor_backoff is True, "a periodic pass must honour the backoff"
        assert expected_source_id == GitPolicyFetcher.source_id(listed[scope_id].policy), (
            "a pass must name the clone it listed the scope under"
        )
        in_flight[force_fetch] += 1
        peak[force_fetch] = max(peak[force_fetch], in_flight[force_fetch])
        await loop_turns()  # every sync that may run beside this one starts
        in_flight[force_fetch] -= 1

    monkeypatch.setattr(svc, "sync_scope", fake_sync_scope)

    await svc.sync_scopes()

    # Phase 1 = force_fetch=True (network); phase 2 = force_fetch=False (local).
    assert peak[True] <= 2, f"phase 1 exceeded the git cap: peak={peak[True]}"
    assert peak[True] > 1, f"phase 1 ran serially, not concurrently: peak={peak[True]}"
    assert peak[False] <= 2, (
        f"phase 2 exceeded SCOPES_GIT_MAX_WORKERS (is the max(,32) floor back?): peak={peak[False]}"
    )
    assert peak[False] > 1, f"phase 2 ran serially, not concurrently: peak={peak[False]}"


class _ExplodingFetcher:
    """Stands in for GitPolicyFetcher: the sync raises the way a broken remote does.

    Stands in for GitPolicyFetcher: the sync raises the way a broken remote
    with a bad credential type does (an exception the clone path does not
    swallow itself).
    """

    branch_missing = False
    fetched: frozenset[str] = frozenset()
    trouble = None
    hint_unmet = False
    calls = 0

    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    @staticmethod
    def source_id(_source: GitPolicyScopeSource) -> str:
        return "src-1"

    async def fetch_and_notify_on_changes(self, **_kwargs: Any) -> Never:
        _ExplodingFetcher.calls += 1
        msg = "invalid credential type"
        raise ValueError(msg)

    def repeats_logged_failure(self, _error: BaseException) -> bool:
        # Only a failed git fetch repeats a logged failure: this one is logged
        # at ERROR on every sync.
        return False

    def failures_note(self) -> str:
        return "(repo:src-1)"


@pytest.fixture
def captured_logs() -> Iterator[list[Record]]:
    """Capture loguru RECORDS at DEBUG, each with its level, message and traceback.

    Capture loguru RECORDS at DEBUG: each carries its level, message and
    whether an exception (traceback) is attached — which is exactly the
    property under test, and one that a text sink cannot attribute reliably.
    """
    records: list[Record] = []
    sink_id = logger.add(lambda m: records.append(m.record), level="DEBUG")
    yield records
    logger.remove(sink_id)


def _errors(records: list[Record]) -> list[Record]:
    return [r for r in records if r["level"].name == "ERROR"]


def _debug_tracebacks(records: list[Record]) -> list[Record]:
    return [r for r in records if r["level"].name == "DEBUG" and r["exception"] is not None]


@pytest.mark.asyncio
async def test_failed_sync_logs_one_error_line_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, captured_logs: list[Record]
) -> None:
    monkeypatch.setattr(service_module, "GitPolicyFetcher", _ExplodingFetcher)
    service = ScopesService(
        base_dir=Path(tmp_path),
        scopes=cast(ScopeRepository, FakeScopeRepository([_scope("gitops-http401-0", BROKEN_URL)])),
        pubsub_endpoint=PubSubEndpoint(),
    )

    await service.sync_scope(scope_id="gitops-http401-0", notify_on_changes=False)
    await service.sync_scope(scope_id="gitops-http401-0", notify_on_changes=False)

    errors = _errors(captured_logs)
    assert len(errors) == 2, [
        r["message"] for r in captured_logs
    ]  # one per failed sync, nothing extra
    for r in errors:
        msg = r["message"]
        assert "gitops-http401-0" in msg, msg
        assert "broken.invalid" in msg, msg
        assert "ValueError" in msg, msg
        assert "invalid credential type" in msg, msg
        # The traceback is NOT on the ERROR record...
        assert r["exception"] is None, (
            "ERROR record carries a traceback again — the log firehose is back"
        )
    # ...it is available at DEBUG for anyone chasing that source.
    tb = _debug_tracebacks(captured_logs)
    assert len(tb) == 2, [r["message"] for r in tb]
    assert all("gitops-http401-0" in r["message"] for r in tb), [r["message"] for r in tb]


@pytest.mark.asyncio
async def test_sync_scopes_pass_wrapper_also_stays_traceback_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, captured_logs: list[Record]
) -> None:
    """The per-pass wrapper (_sync_one) keeps an escaping failure traceback-free too.

    The per-pass wrapper (_sync_one) catches anything sync_scope lets
    escape; make it explode there and check the same rule holds.
    """

    async def _boom(_self: ScopesService, *_args: object, **_kwargs: object) -> Never:
        msg = "store hiccup"
        raise RuntimeError(msg)

    monkeypatch.setattr(ScopesService, "sync_scope", _boom)
    service = ScopesService(
        base_dir=Path(tmp_path),
        scopes=cast(
            ScopeRepository,
            FakeScopeRepository([_scope("s1", BROKEN_URL), _scope("s2", BROKEN_URL)]),
        ),
        pubsub_endpoint=PubSubEndpoint(),
    )
    await service.sync_scopes(notify_on_changes=False)
    errors = _errors(captured_logs)
    assert len(errors) == 2, [r["message"] for r in captured_logs]
    assert all("RuntimeError: store hiccup" in r["message"] for r in errors), [
        r["message"] for r in captured_logs
    ]
    assert all(r["exception"] is None for r in errors)
    assert len(_debug_tracebacks(captured_logs)) == 2, "one DEBUG traceback per failure"
