"""The remote check: what a repository's own list of its branches says about our clone.

No fetch notices a branch the remote deleted (SCOPES_GIT_FETCH_PRUNE is off by
default, and git names no branch it did not find), nor a commit nobody asked
for. A repository's list of its branches shows both.

``RemoteCheckTask`` asks for that list of every clone's source in turn, on each
server's scopes leader. ``compare`` says what a list means for the branches that
stored scopes name. Only a good list says anything about a branch: one git
finished, read to its end. A remote that does not answer or refuses us never
makes a branch look lost.
"""

import asyncio
import contextlib
import datetime as dt
import enum
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, cast

from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_server import source_trouble
from opal_server.config import opal_server_config
from opal_server.git_cli import (
    GitCliBusyError,
    GitCliError,
    GitCliLocalError,
    GitCliLookupError,
    GitCliRefusedSourceError,
    UnusableBranchListError,
)
from opal_server.git_fetcher import (
    DEFAULT_BRANCH,
    branch_list_key,
    git_op_in_flight,
    trouble_kind,
)
from opal_server.scopes.source_url import ScopeSourceRefusedError, source_host
from opal_server.source_trouble import TroubleKind

if TYPE_CHECKING:
    from opal_common.schemas.policy_source import GitPolicyScopeSource

# Seconds until a source whose last check failed is checked again. Not longer
# after a long outage: its end is noticed as soon as that of a short one.
_RETRY_PACE = 30.0
# The longest wait for a source that somebody has to repair. It starts at
# _RETRY_PACE and doubles.
_LONGEST_WAIT = 3600.0
# Seconds until a list that lacks more branches than is likely is asked for again.
_SECOND_LIST_WAIT = 60.0
# The most lists asked for at once.
_MOST_LANES = 4
# Seconds between two looks for clones that came or went.
_LOOK_PACE = 30.0
# The most branches one log line names.
_MOST_NAMED = 10


def remote_check_interval() -> float:
    """SCOPES_REMOTE_CHECK_INTERVAL, or 0 (off) unless positive and finite."""
    try:
        value = float(opal_server_config.SCOPES_REMOTE_CHECK_INTERVAL)
    except TypeError, ValueError:
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


@dataclass(frozen=True)
class RemoteList:
    """What one good list of a remote's branches says about one clone.

    Only of the branches that stored scopes name. A branch whose commit in the
    list is not the clone's is in none of the three: the clone is behind, and
    the check has it fetched.

    Attributes:
        source_id: The clone's source id.
        lost: The branches the remote no longer lists, each with the commit
            the clone still has.
        present: The branches of which the list and the clone have the same
            commit, each with that commit.
        missing: The branches neither the list nor the clone has.
    """

    source_id: str
    lost: Mapping[str, str]
    present: Mapping[str, str]
    missing: frozenset[str]


# Called with each good list, and never for a check that failed: an outage says
# nothing about a branch. It returns quickly: it only notes what there is to do.
OnList = Callable[[RemoteList], Awaitable[None]]


class RemoteCheck(Protocol):
    """What the rest of the server may ask of the check."""

    def hurry(self, source_id: str, *, noted_elsewhere: bool = False) -> None:
        """Make the source's next check due now.

        Args:
            source_id: The clone's source id.
            noted_elsewhere: Another server found the branches of this source
                missing too, so a list that lacks many of them is believed at
                once.
        """

    async def check_now(self, source_id: str) -> RemoteList | None:
        """Check the source now, and return what its list says; None without a good list."""

    def awaits_answer(self, source_id: str) -> bool:
        """Whether the check is finding out if the source's remote answers, and has no answer yet.

        A fetch tried meanwhile would only wait beside its list. False once the remote refused
        us, which is an answer, and when this server does not get to ask it. False too for the
        one source of a host that gives no list although the host answers others: its list may
        never come in time, and a fetch of it may still work.
        """

    def required_failing(self) -> Mapping[str, dt.datetime]:
        """The clones of SCOPES_READY_REQUIRED_REPOS that cannot be brought up to date now.

        One counts from its second failure in a row, whether a list or a fetch failed, and at
        once while its host does not answer: its own turn may be long in coming then. It no
        longer counts once the host answers or a fetch worked, unless its next list fails.

        Returns:
            Their source ids, each with when the first of the failures was.
        """

    def fetched(self, source_id: str) -> None:
        """Note that a fetch of the source worked, so its host answers.

        Its next check is due now if it had lost or missing branches, or gave no list.
        """


class CheckedClone(Protocol):
    """A clone and its source, as the record of a stored scope names it now.

    A GitPolicyFetcher is one. It holds the source's credentials, so the check
    keeps it no longer than one check takes.
    """

    @property
    def source(self) -> GitPolicyScopeSource:
        """The source the clone is fetched from."""

    async def commits_of(self, branches: Collection[str]) -> Mapping[str, str]:
        """The commit that each of ``branches`` has in the clone, without those it lacks."""

    async def list_remote_branches(self, lane: int) -> Mapping[str, str]:
        """The commit of each branch of the source's remote, asked in ``lane``."""

    def note_remote_answers(self) -> None:
        """Drop what is kept of the source's failed fetches."""

    def report_missing(self, branch: str) -> None:
        """Count and log a branch that stored scopes name, and neither the remote nor we have."""


class StoredClones(Protocol):
    """What the check asks of the server: which clones stored scopes use, and to fetch.

    ScopesService is it. Its reads of the store are bounded in time: a check waits for them.
    """

    def source_ids(self) -> Collection[str]:
        """The source id of every clone that a stored scope uses, as far as is known."""

    def branches_of(self, source_id: str) -> Collection[str]:
        """The branches of a clone that stored scopes name, as far as is known."""

    async def open_clone(self, source_id: str) -> CheckedClone | None:
        """Read the record of a scope that uses the clone; None when no stored one does."""

    async def still_named(self, source_id: str, branches: Collection[str]) -> Collection[str]:
        """Those of ``branches`` that a scope still names, whose record is read for it now."""

    def note_answer(
        self, source_id: str, clone: CheckedClone, behind: Collection[str], *, again: bool
    ) -> None:
        """Act on a good list.

        Args:
            source_id: The clone's source id.
            clone: The clone.
            behind: The branches one fetch is to bring: the clone has another commit, or none.
            again: The remote, or its whole host, did not answer or refused us before.
        """


@dataclass(frozen=True)
class Comparison:
    """What a list says about the branches that stored scopes name (``compare``)."""

    lost: Mapping[str, str]
    present: Mapping[str, str]
    missing: frozenset[str]
    # The remote has another commit, this one, than the clone, or the clone has none.
    behind: Mapping[str, str]


def compare(
    named: Collection[str],
    listed: Mapping[str, str],
    before: Mapping[str, str],
    after: Mapping[str, str],
) -> Comparison:
    """Say what a remote's list means for each branch that stored scopes name.

    A branch that moved in the clone while the list was asked for is in none of
    the four, unless both have the same commit now: the list may be older than
    the fetch that moved it.

    Args:
        named: The branches that stored scopes name.
        listed: The commit of each branch of the remote.
        before: The commit of each branch that the clone had before the list was
            asked for.
        after: The same, once the list was there.
    """
    lost: dict[str, str] = {}
    present: dict[str, str] = {}
    missing: set[str] = set()
    behind: dict[str, str] = {}
    for branch in named:
        ours, theirs = after.get(branch), listed.get(branch)
        if theirs is not None and theirs == ours:
            present[branch] = theirs
        elif ours != before.get(branch):
            continue
        elif theirs is not None:
            behind[branch] = theirs
        elif ours is not None:
            lost[branch] = ours
        else:
            missing.add(branch)
    return Comparison(lost, present, frozenset(missing), behind)


class _Failure(enum.Enum):
    """Why a check brought no list."""

    # The remote did not answer, or its name could not be looked up.
    NO_ANSWER = enum.auto()
    # Somebody has to repair it first: a refused key, a repository that is gone,
    # a source the settings refuse, or a list that cannot be used.
    REFUSED = enum.auto()
    # This server did not get to ask. It says nothing about the remote.
    NOT_ASKED = enum.auto()


def _failure_of(error: Exception) -> _Failure:
    if isinstance(error, (UnusableBranchListError, GitCliRefusedSourceError)):
        return _Failure.REFUSED
    if isinstance(error, GitCliLocalError) and not isinstance(error, GitCliLookupError):
        return _Failure.NOT_ASKED
    if isinstance(error, (GitCliError, TimeoutError, ScopeSourceRefusedError)):
        no_access = trouble_kind(error) is TroubleKind.NO_ACCESS
        return _Failure.REFUSED if no_access else _Failure.NO_ANSWER
    return _Failure.NOT_ASKED


@dataclass(slots=True, eq=False)
class _Host:
    """A git host, or a source that has none."""

    name: str
    sources: list[_Source] = field(default_factory=list)
    # The lane of its last list, until the git that asked for it is gone.
    lane: int | None = None
    # Whether it answers none of its sources: one is then tried at a time, and
    # the next at ``due``.
    silent: bool = False
    due: float = 0.0
    # The sources that got no answer since one of its sources last did; while it
    # is silent, those tried since all of them were.
    unanswered: set[str] = field(default_factory=set)
    # When the first of them got none.
    unanswered_since: dt.datetime | None = None


@dataclass(slots=True, eq=False)
class _Source:
    """The source of a clone that stored scopes use."""

    source_id: str
    host: _Host
    url: str  # without credentials
    required: bool  # one of SCOPES_READY_REQUIRED_REPOS
    # When its next check is due, and when its next regular one is: once an
    # interval, whatever other checks it had meanwhile.
    due: float = 0.0
    regular: float = 0.0
    # When its last check ended.
    checked: float = -math.inf
    running: bool = False
    # Asked for by ``hurry`` since its last check began, or since its host, which
    # was down, answers again; and whether another server found its branches
    # missing too.
    hurried: bool = False
    noted_elsewhere: bool = False
    # Asked next, before any other: another source of its host got no answer, and
    # this one tells whether the host is down.
    witness: bool = False
    # Asked for by ``hurry``, or given no answer the last time, and no answer since.
    awaited: bool = False
    # Why the remote gave no list the last time it was asked; None after a good one.
    failure: _Failure | None = None
    # Its reasons since the last good list: each is one WARNING, and none while the host
    # is silent, which has a WARNING of its own.
    warned: set[_Failure] = field(default_factory=set)
    # Checks in a row that the remote did not answer or refused, those of them
    # that it refused, in a row, and when the first of them ended.
    failures: int = 0
    refusals: int = 0
    failed_since: dt.datetime | None = None
    # It got no answer where another source of its host did.
    alone: bool = False
    # Its host, which was down, answers again, or a fetch worked after its checks had
    # failed; and it was not asked itself since.
    cut_off: bool = False
    # Trouble of this server's own kept its last check from its end.
    own_trouble: bool = False
    # When a list was first not believed, until one is.
    doubted: float | None = None
    # The branches that were lost or missing by the last list that was believed, and
    # those of them that were lost.
    gone: frozenset[str] = frozenset()
    lost: frozenset[str] = frozenset()
    # The commits a fetch was last asked to bring, by branch, and when.
    asked_for: Mapping[str, str] = field(default_factory=dict)
    asked_for_at: float = -math.inf


class RemoteCheckTask:
    """Asks the source of every clone for its branches, once an interval (a RemoteCheck).

    The checks are spread over the interval, and the source that waited longest
    goes first. At most four run at once, and never more than half of
    SCOPES_GIT_MAX_WORKERS. For one host at most one does, whose other sources
    wait for it. Where there is more than one lane, the checks that may hang
    (their source or its host did not answer the last time) never take them all.

    A source whose check failed is checked again after _RETRY_PACE, or, when
    somebody has to repair it, after twice as long each time. When a source got no
    answer, another one of its host is asked at once, to tell a host that is down
    from a repository that is broken. While a host is down, one of its sources
    is tried every _RETRY_PACE, and once one is answered they are all due: first
    those of SCOPES_READY_REQUIRED_REPOS.

    Used on one event loop.

    Args:
        stored: Which clones to check, and what has them fetched.
        readers: Who is told of each good list.
    """

    def __init__(self, stored: StoredClones, readers: Sequence[OnList] = ()) -> None:
        self._stored = stored
        self._readers = tuple(readers)
        self._interval = remote_check_interval()
        most = min(_MOST_LANES, opal_server_config.SCOPES_GIT_MAX_WORKERS // 2)
        self._lanes = range(1, max(1, most) + 1)
        # The lanes of the checks that run, and whether each check may hang.
        self._lanes_taken: dict[int, bool] = {}
        self._sources: dict[str, _Source] = {}
        self._hosts: dict[str, _Host] = {}
        # Who waits for a check that has yet to begin (check_now), by source id.
        self._waiting: dict[str, list[asyncio.Future[RemoteList | None]]] = {}
        # The sources ``hurry`` named before the check knew them, with noted_elsewhere.
        self._early: dict[str, bool] = {}
        # When to look for clones that came or went, and how often the record of
        # one the check does not know yet could not be read.
        self._look_due = -math.inf
        self._unread: Counter[str] = Counter()
        self._changed = asyncio.Event()
        self._running = False
        # Whether trouble of this server's own is logged, since a check last came to its end.
        self._own_trouble = False

    async def run(self) -> None:
        """Check the clones' sources, until cancelled; return at once when the check is off."""
        if not self._interval:
            return
        logger.info(
            "Remote check: asking each scope repository for its branches every {interval:.0f}s, "
            "at most {lanes} at once",
            interval=self._interval,
            lanes=len(self._lanes),
        )
        self._running = True
        try:
            async with asyncio.TaskGroup() as checks:
                while True:
                    self._changed.clear()
                    if self._look_due <= _now():
                        await self._look_for_clones()
                    self._answer_hopeless()
                    while (turn := self._next()) is not None:
                        checks.create_task(self._check(*turn))
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout_at(self._next_due()):
                            await self._changed.wait()
        finally:
            self._running = False
            for source_id in tuple(self._waiting):
                _answer(self._waiting.pop(source_id), None)

    def hurry(self, source_id: str, *, noted_elsewhere: bool = False) -> None:
        """See RemoteCheck. While the source's host is down, its turn comes as before."""
        source = self._sources.get(source_id)
        if source is None:
            self._early[source_id] = self._early.get(source_id, False) or noted_elsewhere
            self._look_due = -math.inf
        else:
            source.hurried = source.awaited = True
            source.noted_elsewhere = source.noted_elsewhere or noted_elsewhere
            source.due = min(source.due, _now())
        self._changed.set()

    async def check_now(self, source_id: str) -> RemoteList | None:
        """See RemoteCheck.

        None too while the source's host is down, for a list that is not
        believed yet, for a clone no stored scope uses, and when no check runs.
        """
        if not self._running:
            return None
        answer = cast(
            "asyncio.Future[RemoteList | None]", asyncio.get_running_loop().create_future()
        )
        self._waiting.setdefault(source_id, []).append(answer)
        self.hurry(source_id)
        return await answer

    def awaits_answer(self, source_id: str) -> bool:
        """See RemoteCheck. False when no check runs, too."""
        source = self._sources.get(source_id)
        if source is None:
            return self._running and source_id in self._early
        return self._running and source.awaited and not source.alone

    def required_failing(self) -> Mapping[str, dt.datetime]:
        """See RemoteCheck. By the failed fetches alone for a clone the check does not know."""
        failing = source_trouble.required_failing()
        if not self._running:
            return failing
        for source in self._sources.values():
            if not source.required:
                continue
            since = _failing_since(source)
            if since is None:
                failing.pop(source.source_id, None)
            else:
                failing[source.source_id] = since
        return failing

    def fetched(self, source_id: str) -> None:
        """See RemoteCheck."""
        source = self._sources.get(source_id)
        if source is None:
            return
        if source.host.silent:
            self._host_answered(source)
            self._changed.set()
        if source.failures:
            source.cut_off, source.own_trouble = True, False
        if source.gone or source.failures:
            self.hurry(source_id)

    # --- which source is checked next ---------------------------------------------

    async def _look_for_clones(self) -> None:
        """Take over the clones that stored scopes began to use, and forget those none does.

        The first checks of new ones are spread over the interval. One that
        came with others waits its share of it, one alone the whole: a clone is
        new when a sync has just fetched it.
        """
        self._look_due = _now() + _LOOK_PACE
        metrics.gauge(
            "opal_server.scopes.lost_branches",
            sum(len(source.lost) for source in self._sources.values()),
        )
        stored = frozenset(self._stored.source_ids())
        for source in tuple(self._sources.values()):
            if source.source_id not in stored and not source.running:
                self._forget(source)
        for source_id in self._unread.keys() - stored:
            del self._unread[source_id]
        new = await self._read(stored.difference(self._sources))
        now = _now()
        for i, source in enumerate(new, 1):
            source.due = source.regular = now + self._interval * i / len(new)
            source.host.sources.append(source)
            self._sources[source.source_id] = source
        for source_id, noted_elsewhere in tuple(self._early.items()):
            if source_id in self._sources:
                self.hurry(source_id, noted_elsewhere=noted_elsewhere)
            if source_id in self._sources or source_id not in stored:
                del self._early[source_id]

    async def _read(self, source_ids: Collection[str]) -> list[_Source]:
        """Read which source each clone has; leave out one no stored scope uses.

        One that cannot be read ends the look, since a store that does not
        answer is not to be asked for each clone. The next look reads it last.
        """
        found: list[_Source] = []
        for source_id in sorted(source_ids, key=lambda i: (self._unread[i], i)):
            try:
                clone = await self._stored.open_clone(source_id)
            except Exception as e:  # noqa: BLE001  # logged; the next look reads it again
                self._log_own_trouble(e, repeated=self._unread[source_id] > 0)
                self._unread[source_id] += 1
                break
            del self._unread[source_id]
            if clone is None:
                continue
            url = clone.source.url
            # A local source has no host, and waits for no other.
            name = source_host(url) or source_id
            found.append(
                _Source(
                    source_id,
                    host=self._hosts.setdefault(name, _Host(name)),
                    url=redact_url(url),
                    required=url in opal_server_config.SCOPES_READY_REQUIRED_REPOS,
                )
            )
        return found

    def _forget(self, source: _Source) -> None:
        host = source.host
        del self._sources[source.source_id]
        host.sources.remove(source)
        host.unanswered.discard(source.source_id)
        if not host.sources and not self._busy(host):
            del self._hosts[host.name]

    def _answer_hopeless(self) -> None:
        """Answer who waits for a check that will not come soon, or not at all."""
        for source_id in tuple(self._waiting):
            source = self._sources.get(source_id)
            unknown = source is None and self._look_due > _now()
            if unknown or (source is not None and source.host.silent):
                _answer(self._waiting.pop(source_id), None)

    def _busy(self, host: _Host) -> bool:
        """Whether a list is asked for at the host now.

        A git that outlived its SIGKILL still asks, and keeps its lane.
        """
        if host.lane is None:
            return False
        if host.lane in self._lanes_taken or git_op_in_flight(branch_list_key(host.lane)):
            return True
        host.lane = None
        return False

    def _next(self) -> tuple[_Source, int] | None:
        """Begin the next check that is due: its source, and the lane it is to run in."""
        now = _now()
        # Before a lane is taken: a host is busy for as long as its last lane is.
        free = [host for host in self._hosts.values() if not self._busy(host)]
        lane = next(
            (
                lane
                for lane in self._lanes
                if lane not in self._lanes_taken and not git_op_in_flight(branch_list_key(lane))
            ),
            None,
        )
        due = [source for host in free for source in _candidates(host) if _due(source) <= now]
        if sum(self._lanes_taken.values()) >= max(1, len(self._lanes) - 1):
            due = [source for source in due if not _may_hang(source)]
        if lane is None or not due:
            return None
        source = min(due, key=_turn)
        self._lanes_taken[lane] = _may_hang(source)
        source.host.lane = lane
        source.running, source.hurried, source.witness = True, False, False
        return source, lane

    def _next_due(self) -> float:
        """When to look for a check to begin, if nothing changes until then."""
        now = _now()
        free = [host for host in self._hosts.values() if not self._busy(host)]
        later = [due for host in free for s in _candidates(host) if (due := _due(s)) > now]
        return min([self._look_due, *later])

    # --- one check ----------------------------------------------------------------

    async def _check(self, source: _Source, lane: int) -> None:
        waiting = self._waiting.pop(source.source_id, [])
        seen: RemoteList | None = None
        try:
            seen = await self._list_and_compare(source, lane)
        except Exception as e:  # noqa: BLE001  # the store or the clone's disk: logged, tried again
            self._not_asked(source, e)
        finally:
            source.running, source.checked = False, _now()
            if source.host.silent:
                _note_tried(source)
            del self._lanes_taken[lane]
            _answer(waiting, seen)
            self._changed.set()

    async def _list_and_compare(self, source: _Source, lane: int) -> RemoteList | None:
        """Ask for the source's branches and act on them; None without a list that is believed."""
        source_id = source.source_id
        self._put_off(source, self._next_regular(source))
        clone = await self._stored.open_clone(source_id)
        if clone is None:
            return None
        # No remote lists DEFAULT_BRANCH, which is no loss.
        branches = frozenset(self._stored.branches_of(source_id)) - {DEFAULT_BRANCH}
        before = await clone.commits_of(branches)
        try:
            listed = await clone.list_remote_branches(lane)
        except Exception as e:  # noqa: BLE001  # logged, and tried again
            self._failed(source, e)
            return None
        after = await clone.commits_of(branches)
        # Only now is the list of use. Until one is, what failed before is still to be noted as
        # over (note_answer).
        again = source.failures > 0 or source.cut_off or source.host.silent
        self._listed(source)
        found = compare(branches, listed, before, after)
        if again or not _just_asked_for(source, found.behind):
            source.asked_for, source.asked_for_at = found.behind, _now()
            self._stored.note_answer(source_id, clone, found.behind, again=again)
        gone = found.missing.union(found.lost)
        if not self._believes(source, gone, among=len(branches), empty=not listed):
            return None
        # The branch of a scope that was deleted or moved meanwhile, or whose change this
        # server did not hear of, is nobody's loss.
        source.gone = gone.intersection(
            await self._stored.still_named(source_id, gone) if gone else ()
        )
        source.doubted, source.noted_elsewhere = None, False
        source.own_trouble = self._own_trouble = False
        seen = RemoteList(
            source_id,
            lost={branch: commit for branch, commit in found.lost.items() if branch in source.gone},
            present=found.present,
            missing=found.missing & source.gone,
        )
        self._report_lost(source, seen.lost, listed)
        for branch in sorted(seen.missing):
            clone.report_missing(branch)
        await self._tell(seen)
        return seen

    def _believes(self, source: _Source, gone: frozenset[str], *, among: int, empty: bool) -> bool:
        """Whether a list is believed that lacks ``gone``, some of the ``among`` branches named.

        One that is empty, or lacks more than half of them, is asked for once more
        first, unless another server got the same, or the last list lacked them too.
        """
        unlikely = not gone <= source.gone and (empty or 2 * len(gone) > among)
        if not unlikely or source.noted_elsewhere:
            return True
        now = _now()
        if source.doubted is None:
            source.doubted = now
        again = source.doubted + _SECOND_LIST_WAIT
        if now >= again:
            return True
        logger.info(
            "The remote of {url} lacks {gone} of the {among} branches that stored scopes name: "
            "asking again before that is believed",
            url=source.url,
            gone=len(gone),
            among=among,
        )
        self._put_off(source, again)
        return False

    def _report_lost(
        self, source: _Source, lost: Mapping[str, str], listed: Collection[str]
    ) -> None:
        """Log the branches the remote lost since the last list, and those that are back."""
        new = lost.keys() - source.lost
        back = [branch for branch in source.lost if branch in listed]
        source.lost = frozenset(lost)
        if new:
            logger.warning(
                "The remote of {url} no longer lists {count} of the branches that stored scopes "
                "name: {branches}. Until they are pushed again, their scopes get what this "
                "server's clone still has of them",
                url=source.url,
                count=len(lost),
                branches=_names([*sorted(new), *sorted(source.lost - new)]),
            )
        if back:
            logger.info(
                "The remote of {url} lists {count} of the branches again that it had lost: "
                "{branches}",
                url=source.url,
                count=len(back),
                branches=_names(sorted(back)),
            )

    async def _tell(self, seen: RemoteList) -> None:
        for on_list in self._readers:
            try:
                await on_list(seen)
            except Exception as e:
                logger.exception(
                    "Could not act on the list of branches of {source_id}: {err}",
                    source_id=seen.source_id,
                    err=describe_error(e),
                )

    def _next_regular(self, source: _Source) -> float:
        """When the source's next regular check is due: one each interval, counted from its first.

        Not from its last check, so the checks stay spread over the interval also after all
        of a host's were due at once.
        """
        late = _now() - source.regular
        if late >= 0:
            source.regular += self._interval * (1 + late // self._interval)
        return source.regular

    def _put_off(self, source: _Source, due: float) -> None:
        """Set when the source is checked next, unless that was asked for meanwhile."""
        if not source.hurried:
            source.due = due

    # --- a source and its host, by how a check went --------------------------------

    def _listed(self, source: _Source) -> None:
        """Note that the source's remote gave a good list."""
        if source.failures:
            logger.info(
                "The remote of {url} lists its branches again, after {failures} failed checks",
                url=source.url,
                failures=source.failures,
            )
        source.failure, source.failures, source.refusals = None, 0, 0
        source.warned.clear()
        source.failed_since = None
        source.cut_off = source.awaited = False
        self._host_answered(source)

    def _failed(self, source: _Source, error: Exception) -> None:
        """Note that the source's remote gave no good list."""
        failure = _failure_of(error)
        if failure is _Failure.NOT_ASKED:
            if isinstance(error, GitCliLocalError) and not isinstance(error, GitCliBusyError):
                # It fails the source's fetches too, so it counts as one that failed.
                source_trouble.note_failure(
                    source.source_id, TroubleKind.UNREACHABLE, required=source.required
                )
            self._not_asked(source, error)
            return
        source.cut_off = False
        if source.failed_since is None:
            source.failed_since = dt.datetime.now(dt.UTC)
        source.failures += 1
        source.refusals = source.refusals + 1 if failure is _Failure.REFUSED else 0
        source.awaited = failure is _Failure.NO_ANSWER
        wait = _RETRY_PACE
        if failure is _Failure.REFUSED:
            # The exponent stays one a float can hold.
            wait = min(_RETRY_PACE * 2 ** min(source.refusals - 1, 16), _LONGEST_WAIT)
        self._put_off(source, _now() + wait)
        logger.log(
            "DEBUG" if failure in source.warned or source.host.silent else "WARNING",
            "Could not list the branches of {url}, which says nothing about them: {err}. "
            "Trying again in {wait:.0f}s",
            url=source.url,
            err=describe_error(error),
            wait=wait,
        )
        source.failure = failure
        source.warned.add(failure)
        if failure is _Failure.NO_ANSWER:
            self._host_did_not_answer(source)
        elif not isinstance(error, (GitCliRefusedSourceError, ScopeSourceRefusedError)):
            self._host_answered(source)

    def _not_asked(self, source: _Source, error: Exception) -> None:
        """Note that this server did not get to ask the source's remote, or to use its list."""
        self._put_off(source, _now() + _RETRY_PACE)
        self._log_own_trouble(error, repeated=source.own_trouble)
        source.own_trouble, source.awaited = True, False

    def _log_own_trouble(self, error: Exception, *, repeated: bool) -> None:
        """Log what keeps this server from a check, as a WARNING unless one said so already."""
        logger.log(
            "DEBUG" if repeated or self._own_trouble else "WARNING",
            "Could not check the branches of a scope repository, for a reason on this server: "
            "{err}. Trying again in {wait:.0f}s",
            err=describe_error(error),
            wait=_RETRY_PACE,
        )
        self._own_trouble = True

    def _host_answered(self, source: _Source) -> None:
        """Note that the source's host answers, so what got no answer is broken on its own."""
        host, now = source.host, _now()
        source.alone = False
        others = [other for other in host.sources if other is not source]
        if host.silent:
            host.silent = False
            for other in others:
                # All are due now: one that was hurried while the host was down is not ahead.
                other.hurried = False
                other.due, other.cut_off = min(other.due, now), True
                other.awaited = other.own_trouble = False
            if others:
                logger.info(
                    "The git host {host} answers again: checking its {count} scope repositories",
                    host=host.name,
                    count=len(host.sources),
                )
        else:
            for other in others:
                other.alone = other.alone or other.source_id in host.unanswered
        host.unanswered.clear()

    def _host_did_not_answer(self, source: _Source) -> None:
        """Note that the source got no answer, and find out whether its host is down."""
        host = source.host
        if host.silent or source.alone:
            return
        if not host.unanswered:
            host.unanswered_since = dt.datetime.now(dt.UTC)
        host.unanswered.add(source.source_id)
        others = [other for other in host.sources if other is not source and not other.alone]
        if others and len(host.unanswered) == 1:
            other = min(others, key=_witness_order)
            other.witness, other.due = True, min(other.due, _now())
            return
        host.silent = True
        for each in host.sources:
            each.cut_off = False
        if others:
            logger.warning(
                "The git host {host} does not answer: until it does, one of its {count} scope "
                "repositories is tried every {pace:.0f}s",
                host=host.name,
                count=len(host.sources),
                pace=_RETRY_PACE,
            )


def _failing_since(source: _Source) -> dt.datetime | None:
    """When a source's failures in a row began, once they count (RemoteCheck.required_failing)."""
    if source.cut_off and not source.own_trouble:
        return None
    trouble, host = source_trouble.troubles.get(source.source_id), source.host
    fetches = 0 if trouble is None else trouble.failures
    if not host.silent and source.failures + fetches < source_trouble.FAILURES_THAT_COUNT:
        return None
    began = (
        source.failed_since,
        None if trouble is None else trouble.since,
        host.unanswered_since if host.silent else None,
    )
    return min(since for since in began if since is not None)


def _just_asked_for(source: _Source, behind: Mapping[str, str]) -> bool:
    """Whether a fetch was asked for these very commits a moment ago.

    It may still run. Or it worked and did not bring them, from a Git host that answers from a
    copy that is behind: asked for at once, they would be fetched over and over.
    """
    return (
        bool(behind)
        and behind.items() <= source.asked_for.items()
        and _now() < source.asked_for_at + _RETRY_PACE
    )


def _names(branches: Sequence[str]) -> str:
    """The first of some branches, for a log line, and how many more there are."""
    more = len(branches) - _MOST_NAMED
    return ", ".join(branches[:_MOST_NAMED]) + (f" and {more} more" if more > 0 else "")


def _candidates(host: _Host) -> list[_Source]:
    """The sources of a host that may be checked next: a single one while it is silent."""
    if host.silent and host.sources:
        return [min(host.sources, key=_probe_order)]
    return host.sources


def _due(source: _Source) -> float:
    return source.host.due if source.host.silent else source.due


def _turn(source: _Source) -> tuple[bool, bool, bool, float]:
    """Sort the sources that are due by which is checked first.

    One that was hurried goes before others, but not again within _RETRY_PACE: one that is
    fetched all the time would keep its host's others from their turn. A required one does only
    for its first check after its host was down, whose other sources may be many. At all other
    times it waits its turn.
    """
    hurried = source.hurried and _now() >= source.checked + _RETRY_PACE
    back_first = source.cut_off and source.required
    return not source.witness, not hurried, not back_first, source.checked


def _may_hang(source: _Source) -> bool:
    host = source.host
    return host.silent or bool(host.unanswered) or source.failure is _Failure.NO_ANSWER


def _witness_order(source: _Source) -> tuple[bool, bool, bool, float]:
    """Sort a host's sources by which is asked first when another one got no answer.

    One that got none the last time either may be broken on its own as well: two of those would
    have a host that answers all others taken for one that is down.
    """
    got_none = source.failure is _Failure.NO_ANSWER
    return got_none, source.failures > 0, not source.required, source.checked


def _probe_order(source: _Source) -> tuple[bool, bool, bool, float]:
    """Sort a silent host's sources by which is tried first: each has its turn (_note_tried)."""
    tried = source.source_id in source.host.unanswered
    return tried, source.alone, not source.required, source.checked


def _note_tried(source: _Source) -> None:
    """Have a silent host's next source tried, after _RETRY_PACE; all of them before one again."""
    host = source.host
    host.due = _now() + _RETRY_PACE
    host.unanswered.add(source.source_id)
    if len(host.unanswered) >= len(host.sources):
        host.unanswered.clear()


def _answer(
    waiting: Collection[asyncio.Future[RemoteList | None]], seen: RemoteList | None
) -> None:
    for answer in waiting:
        if not answer.done():
            answer.set_result(seen)


def _now() -> float:
    return asyncio.get_running_loop().time()
