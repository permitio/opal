"""The scopes whose clients were refused their policy, until they can be told to ask again.

A client that holds no policy asks for it a few times, for some seconds, and then waits for a
notice. The sync that brings what was missing does not always send one: the scope's clients may
have been told of the same commit before.

So a worker that refuses a scope its policy for a reason a fetch can heal says so to the leader of
its own server (``RefusalNotes``), on a topic of the servers' own. The leader keeps those scopes
(``RefusedScopes``) and has the clients of each told to fetch the whole policy as soon as it can
be served (ScopesService.tell_refused_scopes): from its clone, or, for a branch that the
repository lost, from the copy that another server stored in Redis (policy_copies).

Only the leader of the server that refused does: the client may ask that server again, and be
refused again for as long as another one tells it. An older server is not on the topic. A leader
that stops forgets the scopes it kept.

The same notes name the scopes whose clients were answered before the fetch they asked for was
over. When it brings a commit, the leader tells them of it before the other scopes on the branch
(ScopesService.note_answered_early). So does the leader of each other server: told by the one
whose fetch was over first, a client may ask another one next, and get the older policy again.
"""

import asyncio
import hashlib
import socket
import time
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from opal_common.async_utils import run_sync
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_server.backbone import POSTGRES_NOTIFY_MAX_BYTES, broadcast_bytes
from opal_server.config import opal_server_config
from opal_server.git_fetcher import clone_has_branch, fetch_mark_after
from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Container, Iterable
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint

# Seconds between two of a worker's notes on one branch of a clone.
NOTE_PACE = 1.0

# A note names no more scopes than this. More refused ones mean every scope on the branch. Of
# those answered early the others are not named.
MOST_NAMED = 100

# How many of a worker's notes may be on their way at once. Past it they are collected on.
_MOST_PUBLISHES = 100

# For how long after a scope was refused the leader looks for a copy that another server stores.
_COPY_LOOKED_FOR_SECONDS = 3600.0

# How long after a scope was told of a copy it may be told of the same one again, when its worker
# then could not read it. By then the client is done with the tries that the first notice made.
_COPY_TOLD_AGAIN_SECONDS = 60.0

# A clone's source id and one of its branches.
type _Place = tuple[str, str]


async def can_be_served(clone: Path, branch: str, *, fetched_since: float | None = None) -> bool:
    """Whether this server's clone can serve the scopes on one of its branches their policy now.

    The one place that says so: the policy route asks it before it refuses a scope, and the leader
    before it has the clients of a refused one told to ask again. When it says no, both look for a
    copy of the policy (PolicyCopies.read). Scopes on one branch can have different ones.

    Args:
        clone: The clone's directory.
        branch: The branch.
        fetched_since: For a client that holds a commit the clone has not reached, when it held it
            (epoch seconds). Only a fetch of the branch that started since, and worked, tells
            whether the branch still has that commit.
    """
    if (
        fetched_since is not None
        and await run_sync(fetch_mark_after, clone, branch, fetched_since) is not True
    ):
        return False
    return await run_sync(clone_has_branch, clone, branch)


def this_server() -> str:
    """What names this server in a note: the same for its workers and its leader, for no other."""
    names = f"{socket.gethostname()}\n{opal_server_config.BASE_DIR}"
    return hashlib.sha256(names.encode()).hexdigest()[:16]


class RefusedScopesNote(BaseModel):
    """What a worker tells its server's leader: scopes on one branch it refused their policy.

    Or gave one that a fetch of the branch may replace. The other fields are of the refused ones.
    """

    source_id: str
    branch: str
    # None for every scope on the branch: there were too many to name.
    scope_ids: list[str] | None
    # Those whose clients were answered before the fetch they asked for was over.
    answered_early: list[str] = []
    # The worker's server (this_server). Only its leader acts on the refused ones.
    refused_by: str
    # When the last of them was refused. This and the next one are epoch seconds.
    refused_at: float
    # Only a fetch that started since then can change the answer.
    since: float
    # Whether a client held a commit the clone had not reached. Such a fetch must then have
    # worked, and not only the branch be there.
    ahead: bool = False
    # Whether Redis did not give the worker the copy of a scope's policy, if there is one.
    copy_failed: bool = False


def read_note(data: object) -> RefusedScopesNote | None:
    """Read a message of SCOPES_REFUSED_TOPIC; None for one that this version cannot read."""
    try:
        return RefusedScopesNote.model_validate(data)
    except ValidationError as e:
        logger.warning(
            "Ignored a note of refused scopes that this version cannot read: {err}",
            err=describe_error(e),
        )
        return None


@dataclass(slots=True)
class _Collected:
    """What a worker refused on one branch since its last note of it."""

    # A dict as an ordered set; None once there are more than MOST_NAMED.
    scope_ids: dict[str, None] | None = field(default_factory=dict)
    refused_at: float = 0.0
    since: float = 0.0
    ahead: bool = False
    copy_failed: bool = False
    # An ordered set too, of MOST_NAMED at most.
    answered_early: dict[str, None] = field(default_factory=dict)

    def add(self, scope_id: str, *, since: float, ahead: bool, copy_failed: bool) -> None:
        if self.scope_ids is not None:
            self.scope_ids[scope_id] = None
            if len(self.scope_ids) > MOST_NAMED:
                self.scope_ids = None
        self.refused_at = time.time()
        self.since = max(self.since, since)
        self.ahead = self.ahead or ahead
        self.copy_failed = self.copy_failed or copy_failed

    def add_answered_early(self, scope_id: str) -> None:
        if len(self.answered_early) < MOST_NAMED:
            self.answered_early[scope_id] = None

    def note(self, place: _Place) -> tuple[dict[str, Any], _Collected | None]:
        """The note of it, and what is left for the next one: names that did not fit."""
        source_id, branch = place
        note = RefusedScopesNote(
            source_id=source_id,
            branch=branch,
            scope_ids=None if self.scope_ids is None else list(self.scope_ids),
            refused_by=this_server(),
            refused_at=self.refused_at,
            since=self.since,
            ahead=self.ahead,
            copy_failed=self.copy_failed,
        ).model_dump()
        if _is_too_long(note):
            note["scope_ids"] = None
        early = list(self.answered_early)
        fits = len(early)
        while fits and _is_too_long({**note, "answered_early": early[:fits]}):
            fits //= 2
        note["answered_early"] = early[:fits]
        # One that doesn't fit in a note by itself never will.
        left = early[fits:] if fits or note["scope_ids"] else []
        return note, _Collected(answered_early=dict.fromkeys(left)) if left else None


def _is_too_long(note: dict[str, Any]) -> bool:
    size = broadcast_bytes(opal_server_config.SCOPES_REFUSED_TOPIC, note)
    return size >= POSTGRES_NOTIFY_MAX_BYTES


class RefusalNotes:
    """A worker's notes to its server's leader of the scopes it refused their policy.

    And of those it answered early. The first one on a branch of a clone goes out at once. From
    then on there is at most one note every NOTE_PACE seconds, of what came since the one before:
    when the clone of a branch with thousands of scopes is gone, all of them are refused within
    seconds.

    Used on one event loop.
    """

    def __init__(self, pubsub_endpoint: PubSubEndpoint) -> None:
        self._pubsub_endpoint = pubsub_endpoint
        # What is to be noted of a branch since its last note, None for nothing. A branch leaves
        # it NOTE_PACE seconds after a note with nothing to note since.
        self._collected: dict[_Place, _Collected | None] = {}
        self._publishes: set[asyncio.Future[None]] = set()
        # Whether the last note did not go out, which is logged once.
        self._failing = False

    def refused(
        self,
        source_id: str,
        branch: str,
        scope_id: str,
        *,
        since: float,
        ahead: bool = False,
        copy_failed: bool = False,
    ) -> None:
        """Note that a scope was refused its policy.

        Args:
            source_id: The scope's clone.
            branch: Its branch.
            scope_id: The scope, which is a stored one.
            since: Only a fetch that started since then can change the answer (epoch seconds).
            ahead: The client held a commit the clone had not reached.
            copy_failed: Redis did not give the copy of its policy, if there is one.
        """
        self._collect(
            (source_id, branch),
            partial(
                _Collected.add, scope_id=scope_id, since=since, ahead=ahead, copy_failed=copy_failed
            ),
        )

    def answered_early(self, source_id: str, branch: str, scope_id: str) -> None:
        """Note that a scope's client got its policy before the fetch it asked for was over.

        The arguments are ``refused``'s.
        """
        self._collect(
            (source_id, branch), partial(_Collected.add_answered_early, scope_id=scope_id)
        )

    def _collect(self, place: _Place, add: Callable[[_Collected], None]) -> None:
        noted_a_moment_ago = place in self._collected
        collected = self._collected.get(place) or _Collected()
        add(collected)
        self._collected[place] = collected
        if not noted_a_moment_ago:
            self._send(place)

    def _send(self, place: _Place) -> None:
        """Send what was collected on a branch, and look again NOTE_PACE seconds later."""
        collected = self._collected.pop(place)
        if collected is None:
            return
        if len(self._publishes) < _MOST_PUBLISHES:
            note, collected = collected.note(place)
            publish = asyncio.ensure_future(self._publish(note))
            self._publishes.add(publish)
            publish.add_done_callback(self._published)
        self._collected[place] = collected
        asyncio.get_running_loop().call_later(NOTE_PACE, self._send, place)

    async def _publish(self, note: dict[str, Any]) -> None:
        await self._pubsub_endpoint.publish(opal_server_config.SCOPES_REFUSED_TOPIC, note)

    def _published(self, publish: asyncio.Future[None]) -> None:
        self._publishes.discard(publish)
        error = asyncio.CancelledError() if publish.cancelled() else publish.exception()
        if error is not None:
            logger.log(
                "DEBUG" if self._failing else "WARNING",
                "Could not tell this server's leader which scopes were refused their policy, or "
                "got one from before a fetch: {err}. A refused client that does not ask again "
                "gets it with its branch's next commit (logged at DEBUG until a note goes out)",
                err=describe_error(error),
            )
        self._failing = error is not None


class _Refusal(NamedTuple):
    """Why one scope was refused, or every scope on a branch."""

    refused_at: float
    # The first and the last time since which a fetch must have started. Two, so that clients
    # that hold newer and newer commits do not keep the first one from being told.
    since: float
    last_since: float
    ahead: bool
    # When a worker last refused it because Redis did not give the copy; 0 for never.
    copy_failed_at: float

    def needs(self) -> tuple[float | None, float | None]:
        """What can_be_served is to be given for the first client, and for the last."""
        return (self.since, self.last_since) if self.ahead else (None, None)


class RefusedScopes:
    """The leader's list of scopes whose clients were refused their policy.

    A worker's note puts scopes on it (``note``). A branch is looked at when a note names it, and
    after each fetch that asked for it (``fetched``). One reader takes these branches
    (``next_branch``), finds out what can be served now (``needs``), and takes the scopes off the
    list that this is enough for (``take``).

    Used on one event loop, by one reader; no method but ``next_branch`` waits.
    """

    def __init__(self) -> None:
        # By branch and scope; None stands for every scope on the branch.
        self._refused: dict[_Place, dict[str | None, _Refusal]] = {}
        # The branch each named scope is listed under.
        self._places: dict[str, _Place] = {}
        # When a scope's clients were last told to fetch the whole policy (epoch seconds).
        self._told_at: dict[str, float] = {}
        # The copy that a scope's clients were last told of (ReadCopy.mark).
        self._told_copy: dict[str, bytes] = {}
        # The branches to look at, a dict as an ordered set.
        self._due: dict[_Place, None] = {}
        self._changed = asyncio.Event()

    def __len__(self) -> int:
        return sum(len(refusals) for refusals in self._refused.values())

    def note(self, note: RefusedScopesNote) -> None:
        """Put the scopes of a worker's note on the list, but those told since they were refused."""
        place = (note.source_id, note.branch)
        for scope_id in (None,) if note.scope_ids is None else note.scope_ids:
            if scope_id is not None:
                if self._told_since(scope_id, note.refused_at):
                    continue
                if self._places.get(scope_id, place) != place:
                    self._take_off(scope_id)
                self._places[scope_id] = place
            refusals = self._refused.setdefault(place, {})
            held = refusals.get(scope_id)
            both_ahead = held is not None and held.ahead and note.ahead
            refusals[scope_id] = _Refusal(
                refused_at=note.refused_at,
                since=min(held.since, note.since) if both_ahead else note.since,
                last_since=max(held.last_since, note.since) if both_ahead else note.since,
                ahead=note.ahead,
                copy_failed_at=max(
                    0.0 if held is None else held.copy_failed_at,
                    note.refused_at if note.copy_failed else 0.0,
                ),
            )
        self.look_at(*place)

    def fetched(self, source_id: str, asked: Collection[str] | None) -> None:
        """Have the refused branches of a clone looked at that a fetch, which worked, asked for.

        Args:
            source_id: The clone's.
            asked: The branches it asked for, which brings every branch whose name starts with
                one of them too; None for all.
        """
        starts = ("",) if asked is None else tuple(asked)
        self._look_at(
            place
            for place in self._refused
            if place[0] == source_id and place[1].startswith(starts)
        )

    def look_at(self, source_id: str, branch: str) -> None:
        """Have a branch looked at, if a scope on it was refused."""
        if (source_id, branch) in self._refused:
            self._look_at([(source_id, branch)])

    async def next_branch(self) -> tuple[str, str]:
        """Wait for a branch to look at; its clone's source id and its name."""
        while not self._due:
            self._changed.clear()
            await self._changed.wait()
        place = next(iter(self._due))
        del self._due[place]
        return place

    def needs(self, source_id: str, branch: str) -> set[float | None]:
        """What the scopes on a branch wait for, each to be given to can_be_served."""
        refusals = self._refused.get((source_id, branch), {})
        return {need for refusal in refusals.values() for need in refusal.needs()}

    def take(
        self,
        source_id: str,
        branch: str,
        *,
        met: Container[float | None],
        on_branch: Iterable[str],
    ) -> list[str]:
        """Take the scopes off the list whose clients can be served, and return them.

        Args:
            source_id: The clone's.
            branch: The branch.
            met: Which of ``needs`` are met.
            on_branch: Every scope on the branch, for a note that named none.
        """
        place = (source_id, branch)
        served: dict[str, None] = {}
        for scope_id, refusal in tuple(self._refused.get(place, {}).items()):
            first, last = refusal.needs()
            if first not in met:
                continue
            if scope_id is not None:
                served[scope_id] = None
            else:
                served |= dict.fromkeys(
                    other for other in on_branch if not self._told_since(other, refusal.refused_at)
                )
            if last in met:
                self._remove(place, scope_id)
            else:
                self._refused[place][scope_id] = refusal._replace(since=refusal.last_since)
        return list(served)

    def look_for_copies_of(self) -> list[tuple[str, str]]:
        """The branches to look for copies of: those a scope was refused within the last hour."""
        since = time.time() - _COPY_LOOKED_FOR_SECONDS
        return [
            place
            for place, refusals in self._refused.items()
            if any(refusal.refused_at > since for refusal in refusals.values())
        ]

    def wait_for_copy(
        self, source_id: str, branch: str, scope_ids: Iterable[str], *, copy: bytes | None = None
    ) -> list[str]:
        """The scopes whose clients are to be told of a copy of their policy.

        Args:
            source_id: The clone's.
            branch: The branch.
            scope_ids: The scopes on it whose policy the copy is of.
            copy: The copy's mark. A scope that was told of it once is left out: its clients asked
                since, and were refused again, as they would be after another notice. Not one
                whose worker could not read the copy then, once _COPY_TOLD_AGAIN_SECONDS are over.
        """
        refusals = self._refused.get((source_id, branch), {})
        of_every_scope = refusals.get(None)
        told_by = time.time() - _COPY_TOLD_AGAIN_SECONDS
        waiting = []
        for scope_id in scope_ids:
            refusal = refusals.get(scope_id)
            if refusal is None:
                refusal = of_every_scope
                if refusal is None or self._told_since(scope_id, refusal.refused_at):
                    continue
            if (
                copy is None
                or self._told_copy.get(scope_id) != copy
                or self._told_at[scope_id] <= min(told_by, refusal.copy_failed_at)
            ):
                waiting.append(scope_id)
        return waiting

    def told_of_copy(self, scope_id: str, at: float, copy: bytes) -> None:
        """Note that a scope's clients were told of a copy (its mark), as ``told`` does."""
        self._told_copy[scope_id] = copy
        self.told(scope_id, at)

    def named_but_not_in(self, source_id: str, branch: str, known: Container[str]) -> list[str]:
        """The scopes named on a branch that are not among those ``known`` to be on it."""
        refusals = self._refused.get((source_id, branch), {})
        return [s for s in refusals if s is not None and s not in known]

    def waits_since(self, source_id: str, branch: str) -> float | None:
        """Since when a fetch must have started for all that is left on a branch; None for none."""
        refusals = self._refused.get((source_id, branch), {})
        return max((refusal.last_since for refusal in refusals.values()), default=None)

    def named_on(self, source_id: str, branch: str) -> str | None:
        """One of the scopes that are named on a branch."""
        refusals = self._refused.get((source_id, branch), {})
        return next((scope_id for scope_id in refusals if scope_id is not None), None)

    def drop(self, source_id: str, branch: str) -> None:
        """Take a branch off the list that no stored scope is on."""
        for scope_id in self._refused.pop((source_id, branch), {}):
            if scope_id is not None:
                del self._places[scope_id]

    def told(self, scope_id: str, at: float) -> None:
        """Note that a scope's clients were told to fetch the whole policy, as of ``at``.

        A client refused since then may have asked because of that notice: its scope stays listed.
        """
        self._told_at[scope_id] = at
        place = self._places.get(scope_id)
        if place is not None and self._refused[place][scope_id].refused_at <= at:
            self._remove(place, scope_id)

    def forget(self, scope_id: str) -> None:
        """Forget a scope that is no longer stored, or not on the branch it was refused."""
        self._told_at.pop(scope_id, None)
        self._told_copy.pop(scope_id, None)
        self._take_off(scope_id)

    def scope_ids(self) -> set[str]:
        """Every scope that something is kept for."""
        return {*self._told_at, *self._places}

    def _look_at(self, places: Iterable[_Place]) -> None:
        self._due |= dict.fromkeys(places)
        self._changed.set()

    def _told_since(self, scope_id: str, refused_at: float) -> bool:
        told_at = self._told_at.get(scope_id)
        return told_at is not None and told_at >= refused_at

    def _take_off(self, scope_id: str) -> None:
        place = self._places.get(scope_id)
        if place is not None:
            self._remove(place, scope_id)

    def _remove(self, place: _Place, scope_id: str | None) -> None:
        refusals = self._refused[place]
        del refusals[scope_id]
        if scope_id is not None:
            del self._places[scope_id]
        if not refusals:
            del self._refused[place]
