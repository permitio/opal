"""GET /scopes/:scope_id/policy holds a bounded wait while the clone is being
populated, instead of answering 503 the instant it finds an empty clone.

The 503 is honest but useless to the caller that matters: opal-client 0.9.6
ignores Retry-After. It makes five attempts with random-exponential backoff
capped at 10s (~20-40s of coverage) and then goes quiet until the next pub/sub
policy message or a reconnect. A clone that outlives those attempts leaves the
PDP with no policy and nothing scheduled to fix it — and the update-all
notification published when the clone finishes only names the scope that was
syncing, so siblings sharing that clone get nothing.

Holding the request turns that gap into latency the client already tolerates.
What makes it safe at fleet scale is the other half: the hold is capped per
process, clamped, released on disconnect, and every request that enters it is
accounted for exactly once. Every test below names the single-line mutation it
catches.

What a hold lets happen is tested on a clock of its own (IdleClock), which the
other tests of the scope routes' waits share: no test passes or fails by how
fast the machine is.
"""

import asyncio
import contextlib
import contextvars
import errno
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Never, TYPE_CHECKING
from unittest import mock

import anyio.to_thread
import httpx
import pygit2
import pytest
import pytest_asyncio
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from git import NoSuchPathError
from opal_common.logger import logger
from opal_common.monitoring import metrics
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import config as server_config_module
from opal_server.config import opal_server_config
from opal_server.git_cli import drop_clone_lock, take_clone_lock, write_clone_id_marker
from opal_server.git_fetcher import (
    BranchHeadNotFoundError,
    CloneNotPopulatedError,
    GitPolicyFetcher,
)
from opal_server.scopes import api as scopes_api
from opal_server.scopes.api import init_scope_router
from opal_server.scopes.service import ScopesService
from opal_server.tests.git_clone import git_clone
from opal_server.tests.scope_fakes import DisabledAuthenticator as FakeAuthenticator
from opal_server.tests.scope_fakes import ReadOnlyScopeStore as FakeScopeRepository
from opal_server.tests.scope_fakes import live_scope as _scope
from starlette.requests import Request

if TYPE_CHECKING:
    from opal_server.tests.conftest import GitOrigin

_WAIT_METRIC = "opal_server.scopes.policy_clone_wait"
_INFLIGHT_METRIC = "opal_server.scopes.policy_clone_wait_inflight"
_WAITED_METRIC = "opal_server.scopes.policy_clone_wait_seconds"
# What adding up sleeps measured on a clock that reads the machine's uptime may
# round to.
_ROUNDING = 1e-6


# --- the clock the waits are tested on -----------------------------------


async def _on_the_loops_executor(func, *args: Any, **kwargs: Any):
    """What FastAPI runs on anyio's threads (a dependency that is no coroutine),
    on the event loop's own executor, where IdleClock sees it.
    """
    run = contextvars.copy_context().run
    return await asyncio.get_running_loop().run_in_executor(None, run, func, *args)


class IdleClock:
    """The time of the event loops it drives, which passes only while a loop is
    idle: it stands still while a callback runs, or a thread for the loop, and
    once nothing is left but to wait for a timer, it is that timer's time.

    So a hold of WAIT seconds ends once everything that could end it earlier has
    come to rest, however slow the machine is and however long it stops the
    process, and takes no time of the test's. A guard (``asyncio.timeout``) on
    such a loop ends a wait for something that never comes.

    One clock for all its loops, as the machine's is (a TestClient runs each
    request on a loop of its own). Only for what waits for timers, tasks and
    executor jobs: a socket or a process is nothing it can see, and it would
    not wait for them.
    """

    def __init__(self) -> None:
        self.now = time.monotonic()
        self._jobs_since_it_moved = 0

    def client(self, app) -> TestClient:
        """A TestClient whose requests are served on this clock."""
        return TestClient(app, backend_options={"loop_factory": self._new_event_loop})

    @contextlib.contextmanager
    def driving(self):
        """The running loop is on this clock within the block."""
        loop = asyncio.get_running_loop()
        self.now = max(self.now, loop.time())
        self._drive(loop)
        try:
            with mock.patch.object(anyio.to_thread, "run_sync", _on_the_loops_executor):
                yield self
        finally:
            del loop.time, loop.run_in_executor, loop.shutdown_default_executor
            del loop._selector.select

    def _new_event_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.new_event_loop()
        self._drive(loop)
        return loop

    def _drive(self, loop) -> None:
        select = loop._selector.select
        run_in_executor = loop.run_in_executor
        shutdown_default_executor = loop.shutdown_default_executor
        jobs = set()
        self._jobs_since_it_moved = 0

        def wait_or_jump(timeout):
            if not timeout:  # something is ready, or there is no timer
                return select(timeout)
            if jobs:
                return select(None)  # until a thread is done
            events = select(0)
            if not events:
                self.now += timeout
                self._jobs_since_it_moved = 0
            return events

        def counted(executor, func, *args: Any):
            # A hold that polls without a sleep would never end: time stands
            # still for it.
            self._jobs_since_it_moved += 1
            assert self._jobs_since_it_moved < 10_000, "the loop never comes to rest"
            job = run_in_executor(executor, func, *args)
            jobs.add(job)
            job.add_done_callback(jobs.discard)
            return job

        async def without_a_timer(timeout=None) -> None:
            await shutdown_default_executor()

        loop.time = lambda: self.now
        loop.run_in_executor = counted
        loop.shutdown_default_executor = without_a_timer
        loop._selector.select = wait_or_jump


idle_clock = IdleClock()


@pytest_asyncio.fixture
async def on_idle_clock():
    """The test's event loop is on ``idle_clock``."""
    with idle_clock.driving():
        yield idle_clock


async def until(condition, timeout=30.0) -> None:
    """Wait for ``condition``; the timeout only turns a wait for something that
    never comes into a failure.
    """
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


class ClaimsAuthenticator:
    """Mimics a JWTAuthenticator with authentication on: the caller's claims
    are the JSON of its X-Test-Claims header.
    """

    enabled = True

    def __call__(self, x_test_claims: str = Header(...)):
        return json.loads(x_test_claims)


def _app(repo, base_dir, authenticator=None):
    service = ScopesService(base_dir=base_dir, scopes=repo, pubsub_endpoint=None)
    app = FastAPI()
    app.include_router(
        init_scope_router(repo, authenticator or FakeAuthenticator(), None, service),
        prefix="/scopes",
    )
    return app


def _fetcher(base_dir, scope_id="live"):
    return GitPolicyFetcher(Path(base_dir), scope_id, _scope(scope_id).policy)


# --- outcomes a scripted make_bundle can produce -------------------------


def _populating() -> Never:
    """The clone dir exists but has no refs/remotes/<remote>/* yet."""
    msg = "No refs/remotes/origin/* yet"
    raise CloneNotPopulatedError(msg)


def _ready():
    return PolicyBundle(manifest=[], hash="cloned-head", data_modules=[], policy_modules=[])


def _wrong_branch() -> Never:
    msg = "Could not find current branch head"
    raise BranchHeadNotFoundError(msg)


def _object_store_broken() -> Never:
    msg = "odb: object not found"
    raise pygit2.GitError(msg)


def _clone_dir_gone() -> Never:
    msg = "/var/lib/opal/clone"
    raise NoSuchPathError(msg)


def _scripted_make_bundle(*outcomes: Any):
    """Install a make_bundle that plays `outcomes` in order.

    The LAST outcome repeats for every further attempt, so a one-element
    script means "this never changes". Returns the list of recorded
    calls — one entry per attempt, holding the base_hash that attempt
    was given — so a test can assert both how many attempts the route
    made and what it passed.
    """
    calls = []

    def fake_make_bundle(self, base_hash=None):
        calls.append(base_hash)
        return outcomes[min(len(calls) - 1, len(outcomes) - 1)]()

    return fake_make_bundle, calls


def _gated_make_bundle(gate):
    """make_bundle that reports "still cloning" until `gate` flips to True.

    Unlike a scripted one, this is keyed on the CLONE's state rather
    than on an attempt count, so concurrent requests polling the same
    clone all see the same thing — which is what a shared clone actually
    looks like.
    """
    calls = []

    def fake_make_bundle(self, base_hash=None):
        calls.append(base_hash)
        if not gate["ready"]:
            _populating()
        return _ready()

    return fake_make_bundle, calls


async def _open_once_every_request_waits(gate, emitted, requests, timeout=20.0) -> bool | None:
    """Open ``gate`` once each of ``requests`` concurrent requests is in the
    wait: holding a slot, or shed by the cap. Whether all of them got there
    within ``timeout`` seconds; the gate opens then all the same, so that
    the requests end.

    Not on a timer: a request that makes its first attempt after the gate
    has opened finds the bundle ready and never waits, which a loaded
    machine makes happen.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        while scopes_api._clone_wait_inflight + _wait_outcomes(emitted).count("shed") < requests:
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.005)
        return True
    finally:
        gate["ready"] = True


@pytest.fixture(autouse=True)
def clean_module_state(monkeypatch: pytest.MonkeyPatch):
    """Per-process wait state, reset per test.

    The in-flight count is a module global by design (mutated only on
    the event loop, so it needs no lock). A test that leaked a non-zero
    count would silently shed in the next one.
    """
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight", 0)
    monkeypatch.setattr(scopes_api, "_clone_wait_inflight_by_holder", {})
    monkeypatch.setattr(scopes_api, "_clone_wait_clamp_logged", False)
    yield
    assert scopes_api._clone_wait_inflight == 0, (
        "a wait slot was never released — the try/finally around the loop leaks"
    )
    assert scopes_api._clone_wait_inflight_by_holder == {}, (
        "a token's or a scope's count of held requests was never released"
    )


@pytest.fixture
def bed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A route under test, with a short wait and poll.

    Its requests are served on ``idle_clock``: the deadline arithmetic under
    test is the arithmetic that runs in production, and how long a request
    was held is exact.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))

    class Bed:
        wait = 0.2
        poll = 0.02

        def __init__(self) -> None:
            self.set_wait(self.wait)
            self.set_poll(self.poll)

        def set_wait(self, seconds) -> None:
            self.wait = seconds
            monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", seconds)

        def set_poll(self, seconds) -> None:
            self.poll = seconds
            monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", seconds)

        def install(self, *outcomes: Any):
            fake, calls = _scripted_make_bundle(*outcomes)
            monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
            return calls

        def app(self, *scopes: Any):
            return _app(FakeScopeRepository(list(scopes) or [_scope()]), tmp_path)

        def client(self, *scopes: Any):
            return idle_clock.client(self.app(*scopes))

        def run(self, *outcomes: Any, scope_id="live", url="", scopes=None):
            """The response, the attempts, and how long the request was held."""
            calls = self.install(*outcomes)
            client = self.client(*(scopes or [_scope(scope_id)]))
            started = idle_clock.now
            resp = client.get(url or f"/scopes/{scope_id}/policy")
            return resp, calls, idle_clock.now - started

    return Bed()


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch):
    """Capture the metrics facade, patched on the module object: every emitter
    does `from opal_common.monitoring import metrics`, so they share it.
    """
    calls = {"increment": [], "event": [], "gauge": []}
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: calls["increment"].append((metric, tags)),
    )
    monkeypatch.setattr(
        metrics,
        "event",
        lambda title, message, tags=None: calls["event"].append((title, tags)),
    )
    monkeypatch.setattr(
        metrics,
        "gauge",
        lambda metric, value, tags=None: calls["gauge"].append((metric, value, tags)),
    )
    return calls


def _wait_outcomes(emitted):
    return [
        (tags or {}).get("outcome")
        for metric, tags in emitted["increment"]
        if metric == _WAIT_METRIC
    ]


def _gauged(emitted, name):
    return [(value, tags) for metric, value, tags in emitted["gauge"] if metric == name]


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch):
    """Record every awaited sleep duration, without shortening any of them.

    Recording rather than stubbing keeps the bound honest: the assertion
    "the sum of what we slept never exceeds the configured wait" is only
    worth making against the durations the route really asked for.
    """
    recorded = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay, *args: Any, **kwargs: Any):
        recorded.append(delay)
        return await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)
    return recorded


@pytest.fixture
def logs():
    records = []
    sink = logger.add(lambda m: records.append(str(m)), level="INFO")
    yield records
    logger.remove(sink)


def _waited_in(records, needle):
    """The `{waited:.1f}s` figure out of a log line, as a float."""
    lines = [r for r in records if needle in r]
    assert lines, f"no log line containing {needle!r}: {records}"
    found = re.search(r"([0-9]+\.[0-9]+)s", lines[-1])
    assert found, f"log line states no duration: {lines[-1]!r}"
    return float(found.group(1))


# --- the budget: disabled, invalid, clamped ------------------------------


def test_wait_disabled_answers_503_after_a_single_attempt(bed, emitted, sleeps) -> None:
    """0 must mean exactly the pre-wait behaviour, as an escape hatch that is
    worth having only if it is truly identical.

    Mutation: dropping the `if wait <= 0: raise` guard leaves the deadline
    already expired, so the route still makes ONE attempt and still 503s —
    what gives it away is the accounting, since a request that never waited
    would be counted as a timeout. That is the assertion that fires.
    """
    bed.set_wait(0)

    resp, calls, _ = bed.run(_populating)

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "30"
    assert len(calls) == 1, f"wait=0 still retried make_bundle: {len(calls)} attempts"
    assert not sleeps, f"wait=0 still slept: {sleeps}"
    assert not _wait_outcomes(emitted), (
        "a request that never waited was counted as one that did — the "
        f"wait dashboard would show traffic on a disabled feature: "
        f"{_wait_outcomes(emitted)}"
    )


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), -1.0, 0.0, None, "twenty"]
)
def test_a_budget_that_is_not_a_positive_finite_number_is_refused(bed, bad) -> None:
    """Asserted directly on the guard, because end-to-end cannot see it fast.

    `inf` is the detector for `math.isfinite`, not `nan`: since the deadline
    loop was made NaN-safe, a NaN budget breaks on the first iteration and
    looks exactly like a disabled wait from outside. `inf`, dropped through the
    same hole, sails past `wait <= 0`, gets clamped, and holds every
    clone-in-progress request for the full 55s ceiling — correct-looking, and
    only visible end-to-end by waiting 55 seconds for it.

    A non-numeric value never reaches this function in production (Confi parses
    the environment at import, so the process fails at startup); it is asserted
    here because the guard also covers a value assigned at runtime.

    Mutation: dropping `math.isfinite` returns 55.0 for inf and nan for nan,
    and both fail here in milliseconds.
    """
    bed.set_wait(bad)

    assert scopes_api._bounded_clone_wait() == 0.0


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_the_deadline_loop_cannot_spin_even_if_a_nan_budget_reaches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """Defence in depth for the one value that turns a bounded loop unbounded.

    `_bounded_clone_wait` refuses a NaN budget, so in the shipped code this
    cannot happen — which is exactly why it is worth pinning separately. NaN
    compares False against BOTH `<= 0` and `> 0`, so a loop written
    `if remaining <= 0: break` does not terminate on a NaN deadline: it polls
    for the life of the process while holding one of the capped slots. That is
    a worse failure than the one the budget guard prevents, and it depends on a
    check three frames away staying correct.

    Hands the loop a NaN budget directly, past that guard.

    Driven through an ASGI client under `asyncio.wait_for` rather than the
    TestClient, so that a regression here fails this test instead of hanging
    it.

    Mutation: `if remaining <= 0:` in place of `if not (remaining > 0):` never
    returns, and the wait_for fails this test.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr("opal_server.scopes.api._bounded_clone_wait", lambda: float("nan"))
    fake, calls = _scripted_make_bundle(_populating)
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)

    transport = httpx.ASGITransport(app=_app(FakeScopeRepository([_scope()]), tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        try:
            resp = await asyncio.wait_for(client.get("/scopes/live/policy"), 30.0)
        except TimeoutError:
            pytest.fail(
                "the deadline loop never terminated on a NaN budget: the "
                "request polls forever, holding a capped slot for the life of "
                "the process"
            )

    assert resp.status_code == 503
    assert len(calls) == 1, f"a NaN deadline was polled against: {len(calls)}"
    assert _wait_outcomes(emitted) == ["timeout"], _wait_outcomes(emitted)


def test_an_oversized_wait_is_clamped_below_the_load_balancer_timeout(
    logs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold longer than the ALB idle timeout produces the 504 the hold exists
    to prevent, so the ceiling is enforced in code, not just in prose.

    Also pins that the WARNING latches: a per-request warning on a
    misconfigured fleet is thousands of identical lines a minute.

    Mutation: dropping the `min(wait, _CLONE_WAIT_MAX_SECONDS)` clamp returns
    the raw 3600 and fails the first assertion.
    """
    assert scopes_api._CLONE_WAIT_MAX_SECONDS < 60.0, (
        "the clamp is at or above the 60s ALB idle timeout, so a clamped hold "
        "can still be cut off as a 504"
    )

    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 3600.0)
    assert scopes_api._bounded_clone_wait() == scopes_api._CLONE_WAIT_MAX_SECONDS
    assert scopes_api._bounded_clone_wait() == scopes_api._CLONE_WAIT_MAX_SECONDS

    clamps = [r for r in logs if "clamp" in r.lower()]
    assert len(clamps) == 1, (
        f"expected exactly one clamp warning per process, got {len(clamps)} — "
        "a misconfigured fleet would emit one per request"
    )


def test_an_ordinary_wait_is_returned_unchanged(bed) -> None:
    """The clamp must not quietly reshape a normal budget."""
    bed.set_wait(7.5)
    assert scopes_api._bounded_clone_wait() == 7.5


def _MDX_TEXT():
    return (
        Path(server_config_module.__file__).parents[3]
        / "documentation"
        / "docs"
        / "getting-started"
        / "configuration.mdx"
    ).read_text()


def test_the_poll_interval_matches_what_the_docs_promise() -> None:
    """The published description tells operators the route re-checks "once a second".

    Nothing but this test couples that sentence to the constant, and the constant is not a config
    key precisely so the docs are its contract.

    Takes no `bed`: that fixture tunes the poll down to test timescales, which
    is exactly the value this test must not see.

    Mutation: changing _CLONE_WAIT_POLL_SECONDS without touching the docs
    fails here.
    """
    assert scopes_api._CLONE_WAIT_POLL_SECONDS == 1.0

    # Adjacent string literals wrapped across source lines are joined first:
    # the formatter splits the description mid-sentence, so the phrase exists in the
    # value but not in the raw bytes.
    config_py = re.sub(r'"\s*\n\s*"', "", Path(server_config_module.__file__).read_text())
    for name, text in (("config.py", config_py), ("configuration.mdx", _MDX_TEXT())):
        assert "once a second" in text, (
            f"{name} no longer states the poll cadence, so the only "
            "description of _CLONE_WAIT_POLL_SECONDS an operator can read is gone"
        )


# --- the happy path ------------------------------------------------------


def test_the_clamp_ceiling_matches_what_the_docs_promise() -> None:
    """`_CLONE_WAIT_MAX_SECONDS` is not a config key, so the published
    description IS its contract: it tells operators values above 55s are
    clamped. Nothing but this test couples that sentence to the constant.

    Takes no `bed` — nothing here may be tuned to test timescales.

    Mutation: changing the constant without touching the docs fails here.
    """
    assert scopes_api._CLONE_WAIT_MAX_SECONDS == 55.0

    config_py = re.sub(r'"\s*\n\s*"', "", Path(server_config_module.__file__).read_text())
    for name, text in (("config.py", config_py), ("configuration.mdx", _MDX_TEXT())):
        assert "55s" in text, (
            f"{name} no longer states the clamp ceiling, so the only "
            "description of _CLONE_WAIT_MAX_SECONDS an operator can read is gone"
        )


def test_clone_that_finishes_mid_wait_is_served_instead_of_503(bed, emitted, sleeps, logs) -> None:
    """The whole point: a clone that completes inside the budget produces a
    200, not a 503 the client will not act on.

    Mutation: returning the first CloneNotPopulatedError instead of looping
    (deleting the retry's `return bundle`) turns this back into a 503.
    Deleting the "became available" INFO line fails the log assertion — that
    line is how an operator sees the wait working at all, since a served wait
    is otherwise indistinguishable from a request that never waited.
    """
    bed.set_wait(5.0)

    resp, calls, elapsed = bed.run(_populating, _populating, _ready)

    assert resp.status_code == 200, resp.text
    assert resp.json()["hash"] == "cloned-head"
    assert calls == [None, None, None], (
        f"expected 2 failed polls then a hit, none inventing a base hash: {calls}"
    )
    assert sleeps, "the route returned 200 without ever waiting"
    assert elapsed == pytest.approx(2 * bed.poll), (
        "the route did not answer at the poll that found the clone ready"
    )
    assert _wait_outcomes(emitted) == ["served"], (
        "a served wait must be counted exactly once, so a dashboard can "
        f"separate rescued requests from stranded ones: {_wait_outcomes(emitted)}"
    )
    assert not [t for t, _ in emitted["event"] if t == "ScopePolicyUnavailable"], (
        "a request that was served emitted the unavailable event anyway — the "
        "503 rate would read as if nothing had been rescued"
    )
    assert _waited_in(logs, "became available") >= 0.0
    served = [
        value
        for value, tags in _gauged(emitted, _WAITED_METRIC)
        if (tags or {}).get("outcome") == "served"
    ]
    assert len(served) == 1 and served[0] > 0, (
        "the hold duration is not published for served requests, so the knob "
        f"cannot be tuned against what it actually saved: {served}"
    )


def test_every_poll_re_sends_the_clients_base_hash(bed) -> None:
    """A diff bundle is built against the hash the client already has.

    Dropping it on a retry silently upgrades that client to a FULL bundle — correct output, many
    times the payload, on every request the wait rescues.

    Mutation: `run_sync(fetcher.make_bundle)` (or passing None) in the retry
    fails here.
    """
    bed.set_wait(5.0)

    resp, calls, _ = bed.run(
        _populating,
        _populating,
        _ready,
        url="/scopes/live/policy?base_hash=abc123",
    )

    assert resp.status_code == 200
    assert calls == [
        "abc123",
        "abc123",
        "abc123",
    ], f"the client's base_hash was not preserved across polls: {calls}"


# --- expiry --------------------------------------------------------------


def test_wait_expiry_falls_through_to_the_unchanged_503_contract(
    bed, emitted, sleeps, logs
) -> None:
    """When the clone outlives the budget the answer must be exactly what it
    was before this change — same status, same Retry-After, same event.

    Mutation: raising a bare HTTPException at the deadline instead of
    re-raising CloneNotPopulatedError into the existing handler drops the
    Retry-After header and the event, and fails here. Dropping the sleep (a
    spin loop) fails too: the clock never moves, which IdleClock refuses.
    """
    resp, calls, elapsed = bed.run(_populating)

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "30"
    assert len(calls) > 2, f"the route barely polled before giving up: {len(calls)}"
    assert len(calls) <= bed.wait / bed.poll + 2, (
        f"{len(calls)} attempts for a {bed.wait}s budget at a {bed.poll}s poll: "
        "the route is spinning, not sleeping, between checks"
    )

    assert elapsed == pytest.approx(bed.wait), (
        f"held the request {elapsed:.3f}s against a {bed.wait}s budget — an "
        "unbounded hold is a 504 at the load balancer, not a 503"
    )
    assert sum(sleeps) <= bed.wait + _ROUNDING, (
        f"slept {sum(sleeps):.3f}s in total against a {bed.wait}s budget"
    )

    assert _wait_outcomes(emitted) == ["timeout"], _wait_outcomes(emitted)
    assert (
        "ScopePolicyUnavailable",
        {"scope_id": "live", "status": "503", "retryable": "true"},
    ) in emitted["event"], emitted["event"]

    # The number itself, not merely the presence of a number: a hardcoded 0.0
    # (or a `getattr(exc, ..., 0.0)` that silently defaults) reads as "we did
    # not wait" on exactly the requests that waited longest.
    waited = _waited_in(logs, "after waiting")
    assert waited >= bed.wait * 0.9, (
        f"the 503 log reports {waited}s for a request held {elapsed:.3f}s"
    )
    timed_out = [
        value
        for value, tags in _gauged(emitted, _WAITED_METRIC)
        if (tags or {}).get("outcome") == "timeout"
    ]
    assert len(timed_out) == 1 and timed_out[0] >= bed.wait * 0.9, timed_out


def test_the_final_poll_is_clamped_to_what_is_left_of_the_budget(bed, sleeps) -> None:
    """The hold ends at the deadline, not at the next poll boundary.

    Unclamped, the last sleep runs a full interval past the deadline — up to a
    second in production. Small, but it means the effective bound is the poll
    interval rather than the number the operator set, and the number they set
    is chosen against a load-balancer timeout.

    Configured with a wait that is NOT a whole number of polls, which is the
    only shape that can tell the two apart (the expiry test above uses an
    exact multiple, so it cannot).

    Mutation: `asyncio.sleep(_CLONE_WAIT_POLL_SECONDS)` in place of
    `asyncio.sleep(min(_CLONE_WAIT_POLL_SECONDS, remaining))` fails here.
    """
    bed.set_poll(0.1)
    bed.set_wait(0.15)

    resp, _, elapsed = bed.run(_populating)

    assert resp.status_code == 503
    assert len(sleeps) >= 2, f"only {len(sleeps)} polls — the clamp never applied"
    assert sum(sleeps) <= bed.wait + _ROUNDING, (
        f"slept {sum(sleeps):.3f}s against a {bed.wait}s budget: the last poll "
        "runs to its own boundary, so the poll interval sets the real bound"
    )
    assert elapsed == pytest.approx(bed.wait), (
        f"the request was held {elapsed:.3f}s against a {bed.wait}s budget: "
        "what the operator set is not what they get"
    )


# --- what must NOT be waited on ------------------------------------------


@pytest.mark.parametrize(
    ("first_failure", "retry_after"),
    [
        (_clone_dir_gone, "5"),
        # BranchHeadNotFoundError subclasses ValueError, as does
        # CloneNotPopulatedError. Widening the caught type by one level
        # therefore swallows a PERMANENT misconfiguration into the wait.
        (_wrong_branch, None),
        (_object_store_broken, "5"),
    ],
)
def test_no_wait_when_the_first_attempt_is_not_a_clone_in_progress(
    bed, emitted, sleeps, first_failure, retry_after
) -> None:
    """Only an unpopulated clone is worth waiting for.

    Holding a request open for a fault that will not resolve on its own burns a held slot (there are
    only so many) and delays the client's own recovery.

    Mutation: widening the caught type to ValueError or Exception around the
    first attempt makes these requests wait, and both assertions below fail.
    """
    resp, calls, elapsed = bed.run(first_failure)

    assert resp.status_code == (409 if retry_after is None else 503)
    if retry_after is None:
        assert "retry-after" not in {k.lower() for k in resp.headers}
    else:
        assert resp.headers["retry-after"] == retry_after
    assert len(calls) == 1, f"a fault that waiting cannot fix was polled: {calls}"
    assert not sleeps, f"the route waited for a fault waiting cannot fix: {sleeps}"
    assert not _wait_outcomes(emitted), "counted a wait that never happened"
    assert elapsed == 0, "the route held the request anyway"


# --- a git command-line clone --------------------------------------------


class _CliClone:
    """A scope on ``origin``, and its clone as a git command-line clone leaves
    it just before it is put in place: complete, in the directory beside the
    clone's path, with the clone's lock held.
    """

    def __init__(self, origin, base_dir) -> None:
        source = GitPolicyScopeSource(
            source_type="git",
            url=origin.url,
            branch="master",
            auth=NoAuthData(auth_type="none"),
        )
        self.scope = Scope(scope_id="live", policy=source, data={"entries": []})
        self.fetcher = GitPolicyFetcher(Path(base_dir), "live", source)
        self.repo_path = GitPolicyFetcher.repo_clone_path(Path(base_dir), source)
        self.repo_path.parent.mkdir(parents=True)
        self.beside = self.repo_path.parent / f".{self.repo_path.name}.clone-{'0' * 16}"
        git_clone(origin.url, self.beside)
        write_clone_id_marker(self.beside / ".git", self.repo_path.name)
        self.head = str(origin.repo.references["refs/heads/master"].target)
        self._lock = take_clone_lock(self.repo_path)
        assert self._lock is not None

    def put_in_place(self) -> None:
        """What git_cli does once the clone is complete: rename it into place,
        then release the clone's lock.
        """
        os.rename(self.beside, self.repo_path)
        self.release()

    def release(self) -> None:
        """What a clone whose process died leaves: its directory, with the clone's lock free."""
        if self._lock is not None:
            drop_clone_lock(self._lock)
            self._lock = None


@pytest.fixture
def cli_clone(git_origin: GitOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The clone of a scope ``live`` that a git command-line clone is making,
    under the BASE_DIR the route reads.
    """
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))
    clone = _CliClone(git_origin, tmp_path)
    yield clone
    clone.release()


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize("after_scan", [False, True], ids=["before-the-scan", "after-the-scan"])
@pytest.mark.parametrize("lands_at", [1, 2], ids=["first-attempt", "first-poll"])
async def test_a_cli_clone_put_in_place_mid_check_is_served(
    cli_clone, monkeypatch: pytest.MonkeyPatch, emitted, lands_at, after_scan
) -> None:
    """git_cli puts a clone in place with one rename, then releases the clone's lock.

    The rename can land after make_bundle found no clone and before clone_under_way lists the
    directory beside it, or after that and before the lock is tried: then no check sees a clone
    under way. The request is served the clone now in place, on the first attempt or at a poll of a
    held request, rather than answered 503 the moment its clone becomes servable.

    Mutation: dropping the second look at the clone's path in _make_bundle
    re-raises NoSuchPathError and fails every case; taking that look only
    when no directory was seen beside the path fails the after-the-scan
    ones.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)
    real_clone_under_way = scopes_api.clone_under_way
    looked = []

    def lands_while_looking(repo_path):
        looked.append(repo_path)
        lands = len(looked) == lands_at
        if lands and not after_scan:
            cli_clone.put_in_place()
        under_way = real_clone_under_way(repo_path)
        if lands and after_scan:
            cli_clone.put_in_place()
        return under_way

    monkeypatch.setattr(scopes_api, "clone_under_way", lands_while_looking)

    bundle = await scopes_api._make_bundle_waiting_for_clone(cli_clone.fetcher, None, "live")

    assert bundle.hash == cli_clone.head
    assert len(looked) == lands_at
    assert _wait_outcomes(emitted) == ([] if lands_at == 1 else ["served"])


def test_a_dead_cli_clones_directory_holds_no_request(bed, cli_clone, emitted, sleeps) -> None:
    """A directory beside the clone's path whose lock nobody holds was left by
    a git command-line clone whose process died: nothing will put it in
    place. A request for that clone gets what it gets with no clone at all,
    at once (503 + Retry-After 5), rather than a hold for a clone nobody is
    making that ends in a 503 + Retry-After 30.

    Mutation: taking the directory alone for a clone under way, without
    trying the clone's lock, holds the request and fails here.
    """
    cli_clone.release()

    resp = bed.client(cli_clone.scope).get("/scopes/live/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert not sleeps, f"the request was held for a dead clone: {sleeps}"
    assert not _wait_outcomes(emitted), "counted a wait for a dead clone"


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_held_request_ends_once_its_cli_clone_dies(bed, cli_clone, emitted) -> None:
    """A request held for a git command-line clone whose process then dies is
    answered at its next poll, with the 503 + Retry-After 5 of a clone that is
    not there, rather than held to the end of its budget.

    Mutation: taking the directory alone for a clone under way holds the
    request for its whole 30s budget, and answers Retry-After 30.
    """
    bed.set_wait(30.0)
    transport = httpx.ASGITransport(app=bed.app(cli_clone.scope))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        asked = asyncio.ensure_future(client.get("/scopes/live/policy"))
        await until(lambda: scopes_api._clone_wait_inflight == 1)
        cli_clone.release()
        resp = await asked

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert _wait_outcomes(emitted) == ["error"]


def test_a_clone_lock_that_cannot_be_tried_keeps_the_hold(
    bed, cli_clone, emitted, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where flock fails (a network filesystem without local locks, say),
    nothing tells a running clone's directory from a dead one's, and the
    request is held as for a clone under way.

    Mutation: answering "no clone under way" when the lock cannot be tried
    answers 503 + Retry-After 5 at once and fails here.
    """
    cli_clone.release()

    def refused(repo_path) -> Never:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(scopes_api, "take_clone_lock", refused)

    resp = bed.client(cli_clone.scope).get("/scopes/live/policy")

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "30"
    assert _wait_outcomes(emitted) == ["timeout"]


# --- what a retried attempt is allowed to do -----------------------------


def test_a_retried_attempt_reaches_the_same_handler_as_the_first(bed, emitted) -> None:
    """A clone can finish and still fail to build a bundle.

    Whatever the retried attempt raises must be classified by the handlers the first attempt would
    have hit — not collapsed into the 503 the wait was about.

    Mutation: wrapping the retry in `except Exception: raise
    CloneNotPopulatedError` (or catching the retry inside the wait loop)
    turns the 409 into a 503 and fails here.
    """
    bed.set_wait(5.0)

    resp, calls, _ = bed.run(_populating, _wrong_branch)

    assert resp.status_code == 409, (
        "a branch that does not exist stayed retryable because it surfaced "
        "during the wait — the PDP would retry a permanent misconfiguration"
    )
    assert "retry-after" not in {k.lower() for k in resp.headers}
    assert len(calls) == 2
    assert _wait_outcomes(emitted) == ["error"], (
        "a wait that ended in an unexpected exception was not accounted for; "
        f"held slots would appear to vanish from the dashboard: "
        f"{_wait_outcomes(emitted)}"
    )


def test_a_transient_fault_during_the_wait_keeps_its_own_retry_after(bed) -> None:
    """Same seam, the other direction: the broad transient tuple must still
    answer 503 + Retry-After 5, not the clone-in-progress hint of 30.

    Mutation: re-raising the retry's exception as the original
    CloneNotPopulatedError answers Retry-After 30 and fails here.
    """
    bed.set_wait(5.0)

    resp, calls, _ = bed.run(_populating, _object_store_broken)

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5", (
        "a gutted object store was reported with the clone-in-progress hint"
    )
    assert len(calls) == 2


# --- the cost of holding -------------------------------------------------


def test_the_wait_never_stalls_the_event_loop_for_a_poll(
    bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold must be an awaited sleep, not a blocking one: a worker holds
    many of these at once, and gunicorn kills a worker whose heartbeat stops.

    The loop's clock moves only while the loop is idle, so an attempt that comes
    a poll later on it is one the loop was free for the whole poll before.

    Mutation: swapping `await asyncio.sleep(...)` for `time.sleep(...)` blocks
    the loop instead, its clock stands still from attempt to attempt, and this
    fails.
    """
    bed.set_wait(5.0)
    attempts = []

    def ready_at_the_third(self, base_hash=None):
        attempts.append(idle_clock.now)
        return _populating() if len(attempts) < 3 else _ready()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", ready_at_the_third)

    resp = bed.client().get("/scopes/live/policy")

    assert resp.status_code == 200
    assert [at - attempts[0] for at in attempts] == pytest.approx([0, bed.poll, 2 * bed.poll])


@pytest.mark.asyncio
async def test_the_cap_sheds_the_excess_instead_of_holding_every_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """Polling is cheap; RELEASING is not.

    When the clone lands, every held request builds a full bundle on the same ~min(32, cpu+4)-thread
    executor, whose measured throughput falls from ~52 bundles/s at 32 concurrent to ~18/s at 1000.
    Unbounded, a pod holding thousands of PDPs turns the hold into a queue that outlives the 60s ALB
    idle timeout — the 504 this feature exists to prevent — and a rolling restart SIGKILLs the
    worker at 30s with those connections still open.

    So the hold is capped per process, and the excess gets exactly what it
    would have got before the wait existed: an immediate 503 + Retry-After 30.

    Mutation: dropping the cap check serves all 5 (no shed count) and fails.
    Dropping the try/finally decrement leaves the gauge above 0 at the end.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    # Longer than _open_once_every_request_waits gives the requests to get
    # there, so that no held request times out first.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 30.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 3)

    gate = {"ready": False}
    fake, _calls = _gated_make_bundle(gate)
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
    # One request per scope, so that only the process-wide cap applies.
    scope_ids = [f"live-{n}" for n in range(5)]
    app = _app(FakeScopeRepository([_scope(s) for s in scope_ids]), tmp_path)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        *responses, all_in_the_wait = await asyncio.gather(
            *(client.get(f"/scopes/{s}/policy") for s in scope_ids),
            _open_once_every_request_waits(gate, emitted, 5),
        )

    assert all_in_the_wait, "the 5 requests did not all reach the wait within 20s"
    codes = sorted(r.status_code for r in responses)
    assert codes == [
        200,
        200,
        200,
        503,
        503,
    ], f"a cap of 3 did not shed the other 2: {codes}"
    for shed in [r for r in responses if r.status_code == 503]:
        assert shed.headers["retry-after"] == "30", (
            "a shed request got something other than the pre-wait answer"
        )

    outcomes = sorted(_wait_outcomes(emitted))
    assert outcomes == [
        "served",
        "served",
        "served",
        "shed",
        "shed",
    ], f"every request that reached the wait is counted exactly once: {outcomes}"

    readings = _gauged(emitted, _INFLIGHT_METRIC)
    assert readings, "the held-request count is not published at all"
    assert max(value for value, _ in readings) == 3, (
        f"the gauge never reflected a full cap: {[v for v, _ in readings]}"
    )
    assert readings[-1][0] == 0, (
        f"the gauge ended at {readings[-1][0]} — a leaked slot permanently "
        "lowers the cap for this worker"
    )
    assert "pid" in (readings[-1][1] or {}), (
        "the gauge is untagged, so a pod's workers collapse into one "
        "last-write-wins series and the cap looks unreached"
    )
    # Deliberately NOT tagged by scope_id/source_id: this is a per-process
    # resource, and a per-scope tag would be unbounded cardinality.
    assert set(readings[-1][1]) == {"pid"}, readings[-1][1]


@pytest.mark.parametrize(
    ("cap", "share"),
    [(1, 1), (3, 1), (4, 1), (5, 2), (8, 2), (64, 16), (65, 17)],
)
def test_a_share_of_the_cap_is_a_quarter_rounded_up(cap, share) -> None:
    assert scopes_api._share_of_wait_cap(cap) == share


@pytest.mark.asyncio
async def test_one_scope_holds_at_most_its_share_of_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """A client of one scope can send requests that each hold a slot for the whole wait.

    Were the cap one count for every scope, they would take every slot of the worker, and every
    other scope's requests would get the immediate answer while they are held. So one scope holds at
    most a quarter of the cap (rounded up); its requests beyond that get the immediate answer, as
    requests beyond the cap do, and other scopes' requests are still held.

    Mutation: dropping the per-scope check holds all 4 of scope a's
    requests, and one of scope b's is shed by the cap of 8 instead.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 30.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)
    # A share of 2 per scope.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 8)

    gate = {"ready": False}
    fake, _calls = _gated_make_bundle(gate)
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
    app = _app(FakeScopeRepository([_scope("a"), _scope("b")]), tmp_path)
    paths = ["/scopes/a/policy"] * 4 + ["/scopes/b/policy"] * 2

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        *responses, all_in_the_wait = await asyncio.gather(
            *(client.get(path) for path in paths),
            _open_once_every_request_waits(gate, emitted, len(paths)),
        )

    assert all_in_the_wait, "the requests did not all reach the wait within 20s"
    codes = {
        "a": sorted(r.status_code for r in responses[:4]),
        "b": sorted(r.status_code for r in responses[4:]),
    }
    assert codes == {"a": [200, 200, 503, 503], "b": [200, 200]}, codes
    for shed in [r for r in responses if r.status_code == 503]:
        assert shed.headers["retry-after"] == "30"
    assert sorted(_wait_outcomes(emitted)) == ["served"] * 4 + ["shed"] * 2
    readings = _gauged(emitted, _INFLIGHT_METRIC)
    assert max(value for value, _ in readings) == 4
    assert readings[-1][0] == 0


async def _held_and_shed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted, requests):
    """Send ``requests`` ((scope id, claims) pairs) at once to a server with
    authentication on, a cap of 8 and so a share of 2, while every clone is
    still being populated; the status codes they got, in order.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 30.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 8)

    gate = {"ready": False}
    fake, _calls = _gated_make_bundle(gate)
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
    scope_ids = sorted({scope_id for scope_id, _ in requests})
    app = _app(
        FakeScopeRepository([_scope(s) for s in scope_ids]),
        tmp_path,
        ClaimsAuthenticator(),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        *responses, all_in_the_wait = await asyncio.gather(
            *(
                client.get(
                    f"/scopes/{scope_id}/policy",
                    headers={"X-Test-Claims": json.dumps(claims)},
                )
                for scope_id, claims in requests
            ),
            _open_once_every_request_waits(gate, emitted, len(requests)),
        )

    assert all_in_the_wait, "the requests did not all reach the wait within 20s"
    for shed in [r for r in responses if r.status_code == 503]:
        assert shed.headers["retry-after"] == "30"
    return [r.status_code for r in responses]


@pytest.mark.asyncio
async def test_one_token_holds_at_most_its_share_of_the_cap_across_its_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """With authentication on, the share is a token's (its sub), not a scope's:
    a token whose allowed_scopes lists four scopes, one request for each, holds
    two slots, as a token of one scope does, and leaves the rest of the cap to
    other tokens.

    Mutation: counting the share per scope holds all four of the first
    token's requests.
    """
    many = {"sub": "token-of-many", "allowed_scopes": ["a", "b", "c", "d"]}
    other = {"sub": "token-of-e", "allowed_scopes": ["e"]}
    requests = [(s, many) for s in "abcd"] + [("e", other)] * 2

    codes = await _held_and_shed(tmp_path, monkeypatch, emitted, requests)

    assert sorted(codes[:4]) == [200, 200, 503, 503], codes
    assert codes[4:] == [200, 200], codes
    assert sorted(_wait_outcomes(emitted)) == ["served"] * 4 + ["shed"] * 2


@pytest.mark.asyncio
async def test_two_tokens_of_one_scope_each_hold_their_own_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    first = {"sub": "first", "allowed_scopes": ["a"]}
    second = {"sub": "second", "allowed_scopes": ["a"]}
    requests = [("a", first)] * 3 + [("a", second)] * 3

    codes = await _held_and_shed(tmp_path, monkeypatch, emitted, requests)

    assert sorted(codes[:3]) == [200, 200, 503], codes
    assert sorted(codes[3:]) == [200, 200, 503], codes


@pytest.mark.asyncio
async def test_tokens_without_a_sub_share_by_the_scopes_they_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """A token with no sub claim (not one POST /token makes) is counted by
    the scopes its allowed_scopes lists: two such tokens that list the same
    scopes share one share, whichever of them they name.
    """
    first = {"allowed_scopes": ["a", "b"]}
    same_scopes = {"allowed_scopes": ["b", "a"]}
    other = {"allowed_scopes": ["a"]}
    requests = [("a", first), ("b", same_scopes), ("b", first)] + [("a", other)] * 2

    codes = await _held_and_shed(tmp_path, monkeypatch, emitted, requests)

    assert sorted(codes[:3]) == [200, 200, 503], codes
    assert codes[3:] == [200, 200], codes


@pytest.mark.asyncio
async def test_a_cap_of_zero_means_no_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """The documented escape hatch, which is only worth documenting if it
    works: an operator who has measured their own executor and wants the old
    unbounded behaviour sets 0.

    Mutation: `if cap <= _clone_wait_inflight` in place of
    `if 0 < cap <= _clone_wait_inflight` sheds EVERY request at cap=0 (0 <= 0),
    turning the escape hatch into "never wait at all" — the exact inversion of
    what the description promises. Fails here.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    # Longer than _open_once_every_request_waits gives the requests to get
    # there, so that no held request times out first.
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 30.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_MAX_INFLIGHT", 0)

    gate = {"ready": False}
    fake, _calls = _gated_make_bundle(gate)
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)
    app = _app(FakeScopeRepository([_scope()]), tmp_path)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        *responses, all_in_the_wait = await asyncio.gather(
            *(client.get("/scopes/live/policy") for _ in range(4)),
            _open_once_every_request_waits(gate, emitted, 4),
        )

    assert all_in_the_wait, "the 4 requests did not all reach the wait within 20s"
    assert [r.status_code for r in responses] == [200] * 4, (
        f"cap=0 shed requests: {[r.status_code for r in responses]}"
    )
    assert _wait_outcomes(emitted) == ["served"] * 4
    assert max(value for value, _ in _gauged(emitted, _INFLIGHT_METRIC)) == 4, (
        "cap=0 did not actually hold them concurrently"
    )


def test_a_metrics_sink_that_raises_cannot_leak_a_held_slot(
    bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-flight count is the cap.

    A slot lost to a telemetry failure is never returned, so the worker's effective cap drops by one
    per occurrence until it stops waiting for anything.

    The request itself fails loudly here (the raising gauge propagates, and
    nothing in the route catches RuntimeError) — that is the pre-existing
    contract for a broken sink and not what this test is about. What it pins
    is that the SLOT comes back regardless.

    Mutation: publishing the gauge before the `try` (its previous position)
    leaks the slot and fails here.
    """

    def exploding_gauge(metric, value, tags=None) -> Never:
        msg = "statsd is on fire"
        raise RuntimeError(msg)

    monkeypatch.setattr(metrics, "gauge", exploding_gauge)

    with pytest.raises(RuntimeError):
        bed.run(_populating)

    assert scopes_api._clone_wait_inflight == 0, (
        "the wait slot was lost to a metrics failure: this worker now holds "
        "one fewer request forever"
    )


@pytest.mark.usefixtures("on_idle_clock")
@pytest.mark.asyncio
async def test_a_disconnected_client_stops_being_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """A PDP that has already given up (or a load balancer that cut the
    connection) is still holding a capped slot and will still trigger a full
    bundle build on release — for a response nobody will read.

    The check runs against the REAL Starlette Request, so this also pins that
    the route hands one to the wait: with no request threaded through, the
    fake below is never consulted, the wait runs to expiry, and the outcome is
    `timeout` rather than `disconnected`.

    Mutation: removing the `is_disconnected` check runs to the deadline and
    fails on both the outcome and the poll count.
    """
    monkeypatch.setattr("opal_server.scopes.api.opal_server_config.BASE_DIR", str(tmp_path))
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.02)

    polls = {"n": 0}

    async def hung_up_after_two_polls(self):
        polls["n"] += 1
        return polls["n"] > 2

    monkeypatch.setattr(Request, "is_disconnected", hung_up_after_two_polls)
    calls = []

    def never_populated(self, base_hash=None) -> None:
        calls.append(base_hash)
        _populating()

    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", never_populated)

    transport = httpx.ASGITransport(app=_app(FakeScopeRepository([_scope()]), tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://bed") as client:
        started = idle_clock.now
        resp = await client.get("/scopes/live/policy")
        held = idle_clock.now - started

    assert resp.status_code == 503
    assert _wait_outcomes(emitted) == ["disconnected"], _wait_outcomes(emitted)
    assert held == pytest.approx(3 * 0.02), (
        f"held {held:.3f}s for a client seen to have hung up at the third poll"
    )
    assert len(calls) <= 4, (
        f"{len(calls)} bundle attempts after the client disconnected: the "
        "check does not stop the loop"
    )
    # The 503 is shaped for a socket nobody is reading. Emitting the
    # unavailable event for it inflates the rate an operator watches to decide
    # whether CLIENTS are being served, with responses no client will see.
    #
    # Mutation: dropping the `if not exc.client_disconnected` guard around the
    # log and the event in the route fails here.
    assert not [t for t, _ in emitted["event"] if t == "ScopePolicyUnavailable"], (
        f"a client that had hung up still produced a 503 event: {emitted['event']}"
    )


@pytest.mark.asyncio
async def test_a_cancelled_request_releases_its_slot_and_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted
) -> None:
    """Cancellation is the normal way a server-side wait ends when the ASGI
    server tears a connection down. It must not leak the capped slot, and it
    must be visible: a fleet whose waits are all being cancelled looks
    identical to one where nothing is waiting.

    Mutation: dropping the `except asyncio.CancelledError` arm leaves the
    outcome as `error` (cancellation is a BaseException, so no `except
    Exception` sees it) and fails here. Dropping the finally leaks the slot,
    which the autouse fixture catches.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_POLICY_CLONE_WAIT_SECONDS", 5.0)
    monkeypatch.setattr("opal_server.scopes.api._CLONE_WAIT_POLL_SECONDS", 0.01)
    fake, _calls = _scripted_make_bundle(_populating)
    monkeypatch.setattr(GitPolicyFetcher, "make_bundle", fake)

    task = asyncio.create_task(
        scopes_api._make_bundle_waiting_for_clone(_fetcher(tmp_path), None, "live", None)
    )
    await until(lambda: scopes_api._clone_wait_inflight == 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _wait_outcomes(emitted) == ["cancelled"], _wait_outcomes(emitted)
    assert _gauged(emitted, _INFLIGHT_METRIC)[-1][0] == 0


# --- the default-scope path ----------------------------------------------


def test_the_default_scope_bundle_waits_for_its_own_clone(bed, emitted) -> None:
    """An unknown scope is served from the `default` scope's clone, and that
    clone is populated by the same recovery as any other. Before this, the
    default path was the one place a mid-clone request still got an immediate
    503 — and it is the path every PDP with a stale scope id takes.

    The 200 for a scope that is not stored pins today's default answer
    (SCOPES_MISSING_SCOPE=default) as characterization, not endorsement: the
    caller's token was checked for the requested scope only, yet it is served
    the `default` scope's policy, while get_scope and refresh_scope answer the
    same condition with a 404. SCOPES_MISSING_SCOPE=not_found answers 404
    instead. A change to the default must be deliberate.

    Mutation: reverting `_generate_default_scope_bundle` to a bare
    `run_sync(fetcher.make_bundle, None)` answers 503 and fails here.
    """
    bed.set_wait(5.0)

    resp, calls, _ = bed.run(
        _populating,
        _populating,
        _ready,
        scope_id="ghost",
        scopes=[_scope("default")],
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["hash"] == "cloned-head"
    assert len(calls) == 3
    assert _wait_outcomes(emitted) == ["served"]


def test_the_default_scope_keeps_its_own_503_contract_on_expiry(bed, emitted, logs) -> None:
    """Falling through must land in the default path's OWN handler, which
    answers Retry-After 5 — not the primary path's 30. Same wait, two
    contracts, because the two paths make different promises about what the
    caller should do next.

    That handler must also report the hold. Without an arm of its own this
    exception is swallowed by the broad transient tuple below it
    (CloneNotPopulatedError subclasses ValueError), which produces the
    identical status and header and a log line indistinguishable from a 503
    nothing ever waited for — on the branch every PDP with a stale scope id
    takes.

    Mutation: raising an HTTPException with the clone-in-progress Retry-After
    from inside the wait (instead of re-raising into each caller's handler)
    answers 30 here; deleting the dedicated `except CloneNotPopulatedError`
    arm from `_generate_default_scope_bundle` drops the hold from the log.
    Both fail here.
    """
    resp, _calls, _ = bed.run(_populating, scope_id="ghost", scopes=[_scope("default")])

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
    assert _wait_outcomes(emitted) == ["timeout"]
    assert _waited_in(logs, "Default-scope bundle") >= bed.wait * 0.9, (
        "the default path's 503 does not say how long it held the request"
    )
