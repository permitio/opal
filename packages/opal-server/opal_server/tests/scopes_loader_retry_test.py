"""The leader stores the default scope in Redis, retrying until Redis answers.

The leader stores the default scope (OPAL_POLICY_REPO_URL) in Redis within a
time limit per try, and tries again until Redis answers: a Redis that is down
or hangs when a worker becomes leader delays its first sync, and never ends or
wedges its leadership.
"""

import asyncio
from collections.abc import Iterable
from typing import cast

import pytest
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.scopes import loader as loader_module
from opal_server.scopes.loader import DEFAULT_SCOPE_ID, load_scopes
from opal_server.scopes.scope_repository import ScopeRepository
from redis.exceptions import ConnectionError as RedisConnectionError

type _Logged = list[tuple[str, str, dict[str, object]]]

_URL = "https://git.example.com/org/policy.git"


class _Store:
    """A scope store whose put fails, hangs, or stores, as told."""

    def __init__(self, outcomes: Iterable[str]) -> None:
        self._outcomes = list(outcomes)
        self.stored: list[Scope] = []
        self.attempts = 0
        self.hanging = asyncio.Event()
        self.release = asyncio.Event()

    async def put(self, scope: Scope) -> None:
        self.attempts += 1
        outcome = self._outcomes.pop(0) if self._outcomes else "ok"
        if outcome == "refuse":
            msg = "Error 111 connecting to localhost:6379."
            raise RedisConnectionError(msg)
        if outcome == "hang":
            self.hanging.set()
            await self.release.wait()
        if outcome == "broken":
            msg = "not a Redis failure"
            raise ValueError(msg)
        self.stored.append(scope)

    def repository(self) -> ScopeRepository:
        return cast(ScopeRepository, self)


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 0.05 s limit per try, and retries from 1 ms doubling to 4 ms."""
    monkeypatch.setattr(loader_module, "_STORE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(loader_module, "_RETRY_MIN_SECONDS", 0.001)
    monkeypatch.setattr(loader_module, "_RETRY_MAX_SECONDS", 0.004)


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> _Logged:
    seen: _Logged = []
    for level in ("error", "info"):
        monkeypatch.setattr(
            loader_module.logger,
            level,
            lambda message, *_a, _level=level, **k: seen.append((_level, message, k)),
        )
    return seen


@pytest.fixture
def default_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", _URL)


def _errors(logs: _Logged) -> list[tuple[str, dict[str, object]]]:
    return [(m, k) for level, m, k in logs if level == "error"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_scope", "quick")
async def test_a_refusing_redis_is_retried_until_the_scope_is_stored(logs: _Logged) -> None:
    store = _Store(["refuse", "refuse"])
    await load_scopes(store.repository())
    assert store.attempts == 3
    assert [scope.scope_id for scope in store.stored] == [DEFAULT_SCOPE_ID]
    errors = _errors(logs)
    assert [k["attempt"] for _, k in errors] == [1, 2]
    assert all("ConnectionError" in str(k["err"]) for _, k in errors)
    assert any(level == "info" and "after" in m for level, m, _ in logs), logs


@pytest.mark.parametrize(
    ("outcomes", "said"), [([], []), (["refuse"], [2])], ids=["first-try", "second-try"]
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("default_scope", "quick")
async def test_a_store_after_a_retry_says_how_many_tries_it_took(
    logs: _Logged, outcomes: list[str], said: list[int]
) -> None:
    await load_scopes(_Store(outcomes).repository())

    assert [k["attempt"] for level, m, k in logs if level == "info" and "tries" in m] == said


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_scope", "quick")
async def test_a_hanging_redis_is_given_up_on_after_the_limit_and_retried(logs: _Logged) -> None:
    store = _Store(["hang", "hang"])
    await asyncio.wait_for(load_scopes(store.repository()), timeout=30)
    assert store.attempts == 3
    assert len(store.stored) == 1
    assert all("TimeoutError" in str(k["err"]) for _, k in _errors(logs))


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_scope", "quick")
async def test_the_retry_doubles_to_its_cap_with_jitter(logs: _Logged) -> None:
    store = _Store(["refuse"] * 6)
    await load_scopes(store.repository())
    delays = [k["delay"] for _, k in _errors(logs)]
    bases = [0.001, 0.002, 0.004, 0.004, 0.004, 0.004]
    assert len(delays) == len(bases)
    for delay, base in zip(delays, bases, strict=False):
        assert isinstance(delay, float)
        assert base / 2 <= delay <= base


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_scope", "quick")
async def test_an_error_that_is_not_redis_s_is_raised_at_once(logs: _Logged) -> None:
    store = _Store(["broken"])
    with pytest.raises(ValueError, match="not a Redis failure"):
        await load_scopes(store.repository())
    assert store.attempts == 1
    assert _errors(logs) == []


@pytest.mark.parametrize("url", [None, ""], ids=["unset", "empty"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("quick")
async def test_no_default_scope_touches_no_redis(
    url: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", url)
    store = _Store([])
    await asyncio.wait_for(load_scopes(store.repository()), timeout=30)
    assert store.attempts == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_scope")
async def test_a_cancelled_load_stops_retrying(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loader_module, "_STORE_TIMEOUT_SECONDS", 3600.0)
    store = _Store(["hang"])
    loading = asyncio.create_task(load_scopes(store.repository()))
    async with asyncio.timeout(30):
        await store.hanging.wait()
    loading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loading
    assert store.attempts == 1
