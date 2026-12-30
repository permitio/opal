"""Sealed copies, in Redis, of the policy of branches that their Git repository lost.

A branch that is gone from its repository can still be served by a server whose clone has it, but
not by one without such a clone: a new server, or one whose disk is gone. So with
SCOPES_KEEP_LAST_POLICY at ``redis``, the leaders that have such a branch store its policy in Redis
for the others.

What a copy is made, kept and removed for is always a good list of a remote's branches (a
RemoteList of the remote check), never a check that failed or a fetch that worked:

- made, or replaced by one of a newer commit, when the list lacks the branch and our clone has it;
- kept for seven days more when the list lacks the branch, whether our clone has it or not;
- removed when the list names the branch with the commit our clone has.

A new server asks for the copies it lacks (``ask_for_unfetched``, wanted_copies), so that
the leaders of the others check those repositories at once and not when their turn comes.

In Redis, none of it under a key that a scan of the scopes takes for a scope:

- ``permit.io/PolicyCopy:<copy key>``: a copy, sealed with the keys of the scope records
  (record_encryption). What is sealed is a JSON object with the version of this form and the commit,
  a newline, and the gzipped JSON of the PolicyBundle. It ends by itself.
- ``permit.io/PolicyCopies``: a hash that says which copies there are, so that none has to be read
  for that. A field for each (_Entry), named by its copy key, and ``bytes``, the size of them all.
  It is written before a copy is, so the size is never too low, and ends when nothing changes it for
  seven days.

A copy key is a digest of all that a policy is made of: the clone, which tells the repository and
the credentials, the branch and the filters. Scopes with the same ones share a copy, and a scope
with other credentials finds none.
"""

import asyncio
import enum
import gzip
import hashlib
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, NamedTuple, cast

import pygit2
from opal_common.async_utils import run_sync
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from opal_common.monitoring import metrics
from opal_common.schemas.policy import PolicyBundle
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.last_policy import KeepLastPolicy, keep_last_policy
from opal_server.scopes.record_encryption import (
    RecordKeys,
    ScopeRecordError,
    SealedKind,
    UnknownRecordKeyError,
)
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.source_changes import filters_fingerprint
from opal_server.scopes.wanted_copies import (
    WantedCopies,
    branch_id,
    branches_in,
    branches_not_brought,
)
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from pathlib import Path

    from opal_server.redis_utils import RedisDB
    from opal_server.scopes.branches import TrackedBranches
    from opal_server.scopes.remote_check import RemoteCheck, RemoteList
    from opal_server.scopes.scope_repository import ScopeRepository

_COPY_PREFIX = "permit.io/PolicyCopy:"
_INDEX_KEY = "permit.io/PolicyCopies"
_TOTAL_FIELD = "bytes"
# How long a copy is kept after the last list that lacked its branch.
_KEPT_SECONDS = 7 * 86_400
# Seconds between two looks of a leader at the wanted list.
_WANTED_PACE = 10.0
# The most seconds that a start spends on asking for copies.
_ASKING_SECONDS = 10.0

_COPY = SealedKind(b"opal/policy-copy/v1\x00", "copy", "policy")
_FORM_VERSION = 1

# No size has more digits, and int() raises on some thousands of them.
_SIZE_RE = re.compile(rb"[0-9]{1,15}")
_ENTRY_RE = re.compile(
    rb"(-|[0-9a-f]{40,64}) ([0-9]{1,15}) ([0-9]{1,15}) ([A-Za-z0-9._-]{1,64}) ([0-9a-f]{64})"
)

# Puts ARGV[3] in the field ARGV[1] in place of ARGV[2], the empty string standing for no field, and
# adds ARGV[4] to the size of all copies. Returns 1 when that is done, also by the same script sent
# before; 0 when the field holds something else; and -1 when the size would grow past ARGV[5], a
# limit unless it is negative. The hash then ends in ARGV[6] seconds.
_INDEX_SCRIPT = """
local held = redis.call('HGET', KEYS[1], ARGV[1]) or ''
if held == ARGV[3] then
  return 1
end
if held ~= ARGV[2] then
  return 0
end
local growth = tonumber(ARGV[4])
local limit = tonumber(ARGV[5])
local total = tonumber(redis.call('HGET', KEYS[1], 'bytes') or '0')
if limit >= 0 and growth > 0 and total + growth > limit then
  return -1
end
if ARGV[3] == '' then
  redis.call('HDEL', KEYS[1], ARGV[1])
else
  redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
end
redis.call('HINCRBY', KEYS[1], 'bytes', ARGV[4])
redis.call('EXPIRE', KEYS[1], ARGV[6])
return 1
"""

# Sets KEYS[1] to ARGV[2] for ARGV[3] seconds, only while it holds ARGV[1], the empty string
# standing for no key. A key that holds ARGV[2] already was set by the same script sent before.
_COPY_SCRIPT = """
local held = redis.call('GET', KEYS[1]) or ''
if held == ARGV[2] then
  return 1
end
if held ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""


def copy_key(source_id: str, branch: str, filters: str) -> str:
    """What names the copy of a policy.

    Args:
        source_id: The clone the policy is made from (``GitPolicyFetcher.source_id``).
        branch: The branch.
        filters: The filters_fingerprint of the scope's source.
    """
    return hashlib.sha256(f"{source_id}\0{branch}\0{filters}".encode()).hexdigest()


@dataclass(frozen=True)
class _Entry:
    """What the index says of a copy.

    Attributes:
        commit: The commit it is of; None from before it is stored until it is.
        size: Its size in Redis, in bytes.
        end: When it ends, in seconds since the epoch.
        key_id: The id of the key it is sealed with.
        branch_id: The branch_id of its branch.
    """

    commit: str | None
    size: int
    end: int
    key_id: str
    branch_id: str

    def stored(self) -> str:
        """The value of its field."""
        return f"{self.commit or '-'} {self.size} {self.end} {self.key_id} {self.branch_id}"

    @classmethod
    def parse(cls, value: bytes) -> _Entry | None:
        """The entry that a field holds; None when it holds none that this release wrote."""
        found = _ENTRY_RE.fullmatch(value)
        if found is None:
            return None
        commit, size, end, key_id, of_branch = (part.decode() for part in found.groups())
        return cls(None if commit == "-" else commit, int(size), int(end), key_id, of_branch)


class _Held(NamedTuple):
    """What a field of the index held when it was read; ``raw`` is empty when there is none."""

    raw: bytes
    entry: _Entry | None


class _Put(enum.IntEnum):
    """What came of a change of the index (_INDEX_SCRIPT)."""

    DONE = 1
    # Another server changed the entry since it was read.
    CHANGED = 0
    # The copies would take more than they may.
    NO_ROOM = -1


class _CopyIndex:
    """Which copies there are: the hash ``permit.io/PolicyCopies``."""

    def __init__(self, redis_db: RedisDB) -> None:
        self._db = redis_db

    async def read(self) -> dict[str, _Held]:
        """What it holds of every copy, by copy key. Reports the size of them all."""
        found: dict[str, _Held] = {}
        total = 0
        async for page in self._db.hash_pages(_INDEX_KEY):
            for field, raw in page.items():
                if field == _TOTAL_FIELD.encode():
                    total = _size(raw)
                elif (entry := _Entry.parse(raw)) is not None:
                    found[field.decode(errors="replace")] = _Held(raw, entry)
        metrics.gauge("opal_server.scopes.policy_copies_bytes", total)
        return found

    async def get(self, key: str) -> tuple[_Held, int]:
        """What it holds of one copy, and the size of all of them."""
        raw, total = await self._db.hash_fields([(_INDEX_KEY, key), (_INDEX_KEY, _TOTAL_FIELD)])
        return _Held(raw or b"", _Entry.parse(raw or b"")), _size(total)

    async def put(self, key: str, held: _Held, entry: _Entry | None, *, limit: int = -1) -> _Put:
        """Change what it holds of a copy, unless another server did since ``held`` was read.

        Args:
            key: The copy key.
            held: What was read.
            entry: What to hold in its place; None for nothing.
            limit: The most bytes all copies may take after it, if they grow; negative for any.
        """
        size_before = 0 if held.entry is None else held.entry.size
        done = await self._db.run_script(
            _INDEX_SCRIPT,
            _INDEX_KEY,
            key,
            held.raw,
            "" if entry is None else entry.stored(),
            (0 if entry is None else entry.size) - size_before,
            limit,
            _KEPT_SECONDS,
        )
        return _Put(cast("int", done))


def _size(value: bytes | None) -> int:
    return int(value) if value is not None and _SIZE_RE.fullmatch(value) else 0


@dataclass(frozen=True)
class _Copy:
    """A copy to look after, because a list lacked its branch.

    Attributes:
        key: Its copy key.
        source_id: The clone.
        branch: The branch.
        commit: The commit our clone has of it; None when it has none.
        scope_ids: The scopes whose policy it is, as far as is known.
    """

    key: str
    source_id: str
    branch: str
    commit: str | None
    scope_ids: Sequence[str]


class _Sealed(NamedTuple):
    """A copy as it is stored, and the commit it is of."""

    commit: str
    value: bytes


class _Opened(NamedTuple):
    """A copy that was opened: its commit, its gzipped bundle, and all that was sealed."""

    commit: str
    bundle: bytes
    content: bytes


class _OtherFormError(ScopeRecordError):
    """A copy that opens, in a form of another release."""


class _Verdict(enum.Enum):
    """What to do about a copy, when it isn't to be kept as it is."""

    # Store the one that our clone makes.
    MAKE = enum.auto()
    # Nothing: it may be of a newer commit than ours, or of a history that was replaced.
    LEAVE = enum.auto()


class PolicyCopies:
    """The copies in Redis: ``read`` serves every worker, all else the leader's task (``run``).

    With SCOPES_KEEP_LAST_POLICY at anything but ``redis``, or without a key to seal the copies
    with, it reads and writes nothing.
    """

    def __init__(self, base_dir: Path, scopes: ScopeRepository, branches: TrackedBranches) -> None:
        """Hold what the copies are made of; nothing runs yet.

        Args:
            base_dir: BASE_DIR, where the scopes' clones are.
            scopes: The store of the scopes, whose Redis holds the copies too.
            branches: Which scopes are on a branch.
        """
        self._base_dir = base_dir
        self._scopes = scopes
        self._branches = branches
        self._db = scopes.db
        self._index = _CopyIndex(scopes.db)
        self._wanted = WantedCopies(scopes.db)
        self._keys = RecordKeys.from_settings()
        self._key_id = self._keys.sealing_key_id or ""
        self._is_on = keep_last_policy() is KeepLastPolicy.redis and bool(self._key_id)
        self._limit = max(0, opal_server_config.SCOPES_KEEP_LAST_POLICY_MAX_MB) * 1024 * 1024
        # The newest list of each clone that is not acted on yet, by source id.
        self._lists: dict[str, RemoteList] = {}
        # The copies to look after now, by copy key.
        self._due: dict[str, _Copy] = {}
        self._changed = asyncio.Event()
        # The copies there was no room for: copy key -> source id, and how many bytes more it
        # takes to store it, 1 when that is not known.
        self._no_room: dict[str, tuple[str, int]] = {}
        self._no_room_logged = False
        # The copies that could not be made: copy key -> source id.
        self._unmade: dict[str, str] = {}
        # The wanted list as it was last read, and what of it was acted on: branch id -> value.
        self._asked: dict[str, bytes] = {}
        self._acted_on: dict[str, bytes] = {}
        # What was done since the last line about it, by the outcome that the metric counts.
        self._done: Counter[str] = Counter()
        self._thread: ThreadPoolExecutor | None = None
        # Whether a failure is logged already, until what failed works again.
        self._store_fails = self._reading_fails = False
        # The ids of the keys (None: no key at all) of the copies that did not open.
        self._unopened: set[str | None] = set()

    # --- every worker: a copy instead of a clone ------------------------------------

    async def read(self, fetcher: GitPolicyFetcher) -> PolicyBundle | None:
        """The copy of a scope's policy; None when there is none, or it can't be read in time.

        It never raises: what fails is logged, once until it works again.

        Args:
            fetcher: The scope's, made from its stored record.
        """
        if not self._is_on:
            return None
        key = copy_key(fetcher.clone_source_id, fetcher.branch, filters_fingerprint(fetcher.source))
        timeout = opal_server_config.SCOPES_STORE_READ_TIMEOUT
        try:
            async with asyncio.timeout(timeout if timeout > 0 else None):
                stored = await self._db.get(_COPY_PREFIX + key)
                bundle = None if stored is None else await run_sync(self._bundle_of, key, stored)
        except ScopeRecordError as e:
            self._log_unopened(e)
            return None
        except Exception as e:  # noqa: BLE001  # whatever fails, there is no copy (logged)
            if not self._reading_fails:
                self._reading_fails = True
                logger.warning(
                    "Could not read the copy of a policy from Redis: {err}. Until this worker "
                    "can, a scope whose branch its clone lacks is answered as if there were none",
                    err=describe_error(e),
                )
            return None
        if self._reading_fails:
            self._reading_fails = False
            logger.info("Read the copies of policies from Redis again")
        return bundle

    def _bundle_of(self, key: str, stored: bytes) -> PolicyBundle:
        return PolicyBundle.model_validate_json(gzip.decompress(self._open(key, stored).bundle))

    def _open(self, key: str, stored: bytes) -> _Opened:
        """Open a copy.

        Raises:
            UnknownRecordKeyError: it is sealed with a key the settings do not give.
            _OtherFormError: it is in a form this release does not read.
            ScopeRecordError: it is not sealed, or not as the copy ``key``.
        """
        content = self._keys.open_sealed(key, stored, kind=_COPY)
        header, _, bundle = content.partition(b"\n")
        fields = json.loads(header)
        if fields["v"] != _FORM_VERSION:
            reason = f"is in form {fields['v']!r}, and this release reads {_FORM_VERSION}"
            raise _OtherFormError(key, None, reason, kind=_COPY)
        return _Opened(fields["commit"], bundle, content)

    def _log_unopened(self, error: ScopeRecordError) -> None:
        if error.key_id not in self._unopened:
            self._unopened.add(error.key_id)
            logger.warning("{err}. It is not served, nor is any other like it", err=str(error))

    # --- a server that starts: the copies it lacks ------------------------------------

    async def ask_for_unfetched(self, since: float, tracked: Mapping[str, Collection[str]]) -> None:
        """Put the branches on the wanted list that the fetches of a start did not bring.

        It never raises, and gives up after _ASKING_SECONDS: a start waits for no copy, which
        there may never be. The leader asks for what is left when it checks the repositories.

        Args:
            since: When the start's fetches began (epoch seconds).
            tracked: The branches that stored scopes are on, by the source id of their clone.
        """
        if not self._is_on:
            return
        try:
            async with asyncio.timeout(_ASKING_SECONDS):
                copied = _copied(await self._index.read())
                for source_id, branches in tracked.items():
                    lacking = await run_sync(
                        branches_not_brought, self._clone(source_id), branches, since
                    )
                    await self._wanted.ask_for(_branch_ids([(source_id, lacking)]) - copied)
        except Exception as e:  # noqa: BLE001  # logged: the start goes on
            logger.warning(
                "Could not ask the other servers for the policies of the branches that this "
                "one could not fetch: {err}. The scopes leader asks for them when it checks "
                "the repositories",
                err=describe_error(e),
            )

    # --- the leader: what a list means for the copies ---------------------------------

    async def on_list(self, seen: RemoteList) -> None:
        """Have ``run`` act on a good list of a remote's branches (an OnList)."""
        if self._is_on:
            self._lists[seen.source_id] = seen
            self._changed.set()

    async def run(self, check: RemoteCheck) -> None:
        """Make, keep and remove copies as the lists say, until cancelled.

        One at a time, those that most scopes would be served from first. After it made one it does
        nothing for as long as that took, so it takes no more than half of one CPU. Beside that it
        looks at the wanted list every _WANTED_PACE seconds.

        Args:
            check: Asked for the lists of the repositories that others want copies from.
        """
        if not self._is_on:
            return
        self._thread = ThreadPoolExecutor(1, thread_name_prefix="opal-policy-copies")
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._watch_wanted(check))
                while True:
                    if self._lists or self._due:
                        await asyncio.sleep(await self._work())
                        continue
                    self._log_done()
                    self._changed.clear()
                    await self._changed.wait()
        finally:
            self._thread.shutdown(wait=False, cancel_futures=True)

    async def _watch_wanted(self, check: RemoteCheck) -> None:
        while True:
            try:
                await self._look_at_wanted(check)
            except Exception as e:  # noqa: BLE001  # the store's: logged, and tried again
                self._log_store_failure(e)
            await asyncio.sleep(_WANTED_PACE)

    async def _look_at_wanted(self, check: RemoteCheck) -> None:
        """Have the repositories checked now whose branches others want and our clones have.

        Only what a check then says makes a copy. An entry is acted on once: another server may
        do it, and a branch that no server has stays on the list until its end.
        """
        self._asked = asked = await self._wanted.read()
        self._acted_on = {i: at for i, at in self._acted_on.items() if asked.get(i) == at}
        new = asked.keys() - self._acted_on.keys()
        if not new:
            return
        tracked = [(s, tuple(self._branches.on(s))) for s in self._branches.source_ids()]
        wanted = await self._on_thread(_named_by, new, tracked)
        for source_id, branches in wanted.items():
            names = tuple(branches.values())
            if bool(await self._on_thread(branches_in, self._clone(source_id), names)):
                check.hurry(source_id, noted_elsewhere=True)
            self._acted_on |= {of_branch: asked[of_branch] for of_branch in branches}

    async def _work(self) -> float:
        """Act on the new lists, or look after one copy; the seconds to do nothing then.

        What fails because of Redis is dropped: the next check of each repository starts it again.
        """
        try:
            if self._lists:
                lists, self._lists = self._lists, {}
                await self._take(lists.values())
                pause = 0.0
            else:
                copy = max(self._due.values(), key=lambda copy: len(copy.scope_ids))
                del self._due[copy.key]
                pause = await self._look_after(copy)
                await self._take_off_wanted(copy)
        except Exception as e:  # noqa: BLE001  # the store's: logged, and tried again
            self._due.clear()
            self._log_store_failure(e)
            return 0.0
        if self._store_fails:
            self._store_fails = False
            logger.info("Looking after the copies of lost branches' policies in Redis again")
        return pause

    def _log_store_failure(self, error: Exception) -> None:
        if not self._store_fails:
            self._store_fails = True
            logger.warning(
                "Could not look after the copies of lost branches' policies in Redis: {err}. "
                "It is tried again when a repository is checked",
                err=describe_error(error),
            )

    async def _take(self, lists: Collection[RemoteList]) -> None:
        """Remove the copies that these lists end, and note those that are to be looked after.

        Of a branch that our clone lacks too, the copy that isn't there is asked for.
        """
        held = await self._index.read()
        if held or self._asked:
            back = await self._on_thread(
                _branch_ids, [(seen.source_id, tuple(seen.present)) for seen in lists]
            )
            await self._remove_ended(held, back)
            await self._wanted.take_off(back & self._asked.keys())
        missing = _branch_ids((seen.source_id, seen.missing) for seen in lists)
        await self._wanted.ask_for(missing - _copied(held))
        for seen in lists:
            source_id = seen.source_id
            self._due = {k: c for k, c in self._due.items() if c.source_id != source_id}
            for branch in (*seen.lost, *seen.missing):
                commit = seen.lost.get(branch)
                for filters, scope_ids in self._branches.by_filters(source_id, branch).items():
                    key = copy_key(source_id, branch, filters)
                    if commit is not None or key in held:
                        self._due[key] = _Copy(key, source_id, branch, commit, scope_ids)
            self._no_room = {
                key: (of_source, growth)
                for key, (of_source, growth) in self._no_room.items()
                if of_source != source_id or key in self._due
            }
            self._unmade = {
                key: of_source
                for key, of_source in self._unmade.items()
                if of_source != source_id or key in self._due
            }

    async def _remove_ended(self, held: dict[str, _Held], back: Collection[str]) -> None:
        """Remove the copies of the branches that are back, and what is said of ended ones."""
        now = time.time()
        for key, (raw, entry) in tuple(held.items()):
            if entry is None or not (entry.branch_id in back or entry.end < now):
                continue
            # The copy first: of one that is there, the index has to know.
            await self._db.delete(_COPY_PREFIX + key)
            await self._index.put(key, _Held(raw, entry), None)
            del held[key]
            if entry.branch_id in back:
                self._count("removed")

    async def _take_off_wanted(self, copy: _Copy) -> None:
        """Take the branch of a copy off the wanted list, once the copy is there."""
        of_branch = branch_id(copy.source_id, copy.branch)
        if of_branch in self._asked:
            held, _ = await self._index.get(copy.key)
            if held.entry is not None and held.entry.commit is not None:
                await self._wanted.take_off([of_branch])

    async def _look_after(self, copy: _Copy) -> float:
        """Keep a copy for longer, and store ours where it is better; the seconds ours took."""
        _, growth = self._no_room.pop(copy.key, ("", 1))
        fetcher = await self._fetcher_for(copy)
        if fetcher is None:
            # No scope has this policy any more. The copy ends by itself.
            return 0.0
        held, total = await self._index.get(copy.key)
        kept = await self._keep(copy, held)
        if kept is None:
            return 0.0
        stored = await self._db.get(_COPY_PREFIX + copy.key) or b""
        verdict = await self._on_thread(self._judge, copy, stored, kept.entry)
        if verdict is _Verdict.MAKE:
            if total + growth > self._limit:
                self._note_no_room(copy, growth)
                return 0.0
            began = asyncio.get_running_loop().time()
            made = await self._make(copy, fetcher)
            took = asyncio.get_running_loop().time() - began
            if made is not None:
                await self._store(copy, kept, stored, made)
            return took
        if isinstance(verdict, _Sealed):
            await self._store(copy, kept, stored, verdict)
        elif not stored and kept.entry is not None and kept.entry.commit is not None:
            # Redis dropped the copy before its end, and we have none to store. (One that another
            # server is storing now has no commit yet.)
            await self._index.put(copy.key, kept, None)
        return 0.0

    async def _keep(self, copy: _Copy, held: _Held) -> _Held | None:
        """Have a copy end later, if it is there.

        Returns:
            What the index holds of it then. None when nothing else is to be done: the copy is of
            our commit, or we have none, or another server is changing it.
        """
        is_there = await self._db.expire(_COPY_PREFIX + copy.key, _KEPT_SECONDS)
        if held.entry is None or not is_there:
            return held
        entry = replace(held.entry, end=_end())
        if await self._index.put(copy.key, held, entry) is not _Put.DONE:
            return None
        is_stored = entry.commit is not None and entry.key_id == self._key_id
        if is_stored and copy.commit in (None, entry.commit):
            return None
        return _Held(entry.stored().encode(), entry)

    async def _fetcher_for(self, copy: _Copy) -> GitPolicyFetcher | None:
        """The fetcher of a scope that has the policy of a copy by its record, read now."""
        for scope_id in copy.scope_ids:
            try:
                scope = await self._scopes.get(scope_id)
            except ScopeNotFoundError, ScopeRecordError, ValidationError:
                continue
            source = scope.policy
            source_id = GitPolicyFetcher.source_id(source)
            if copy_key(source_id, source.branch, filters_fingerprint(source)) == copy.key:
                return GitPolicyFetcher(self._base_dir, scope_id, source)
        return None

    def _judge(self, copy: _Copy, stored: bytes, entry: _Entry | None) -> _Sealed | _Verdict:
        """What to do about a copy that is not what we would store; blocking.

        One of another commit gives way to ours only when it is of an older one, which our history
        has. Which commit it is of is what was sealed with it, and what the index says only when
        it can't be read here.

        Returns:
            The copy as it is to be stored when it stays, sealed with the key that seals now.
        """
        ours_or_none = _Verdict.LEAVE if copy.commit is None else _Verdict.MAKE
        if not stored:
            return ours_or_none
        try:
            opened = self._open(copy.key, stored)
        except (UnknownRecordKeyError, _OtherFormError) as e:
            self._log_unopened(e)
            is_older = entry is not None and self._gives_way(copy, entry.commit)
            return _Verdict.MAKE if is_older else _Verdict.LEAVE
        except ScopeRecordError as e:
            # No server can serve it.
            self._log_unopened(e)
            return ours_or_none
        if opened.commit != copy.commit and self._gives_way(copy, opened.commit):
            return _Verdict.MAKE
        if json.loads(stored)["kid"] == self._key_id:
            return _Sealed(opened.commit, stored)
        return _Sealed(opened.commit, self._seal(copy.key, opened.content))

    def _gives_way(self, copy: _Copy, commit: str | None) -> bool:
        """Whether a copy of ``commit`` gives way to one of our commit: ours, or one before it."""
        if commit is None or copy.commit is None:
            return False
        return commit == copy.commit or _is_before(self._clone(copy.source_id), commit, copy.commit)

    def _clone(self, source_id: str) -> Path:
        return GitPolicyFetcher.base_dir(self._base_dir) / source_id

    async def _make(self, copy: _Copy, fetcher: GitPolicyFetcher) -> _Sealed | None:
        """Make a copy from our clone; None when that fails, which the next check tries again.

        No lock is taken, as for a policy request: the branch is still there, and its commit.
        """
        try:
            made = await self._on_thread(self._make_blocking, copy, fetcher)
        except Exception as e:  # noqa: BLE001  # the clone's: logged, and tried again
            self._count("failed")
            if not self._unmade:
                logger.warning(
                    "Could not make a copy of a lost branch's policy (clone {source_id}): {err}. "
                    "It is tried again when the repository is checked",
                    source_id=copy.source_id,
                    err=describe_error(e),
                )
            self._unmade[copy.key] = copy.source_id
            return None
        self._unmade.pop(copy.key, None)
        return made

    def _make_blocking(self, copy: _Copy, fetcher: GitPolicyFetcher) -> _Sealed:
        bundle = fetcher.make_bundle(head=copy.commit)
        header = json.dumps({"v": _FORM_VERSION, "commit": bundle.hash}).encode()
        body = gzip.compress(bundle.model_dump_json().encode(), compresslevel=6, mtime=0)
        return _Sealed(bundle.hash, self._seal(copy.key, header + b"\n" + body))

    def _seal(self, key: str, content: bytes) -> bytes:
        return self._keys.seal(key, content, kind=_COPY).encode()

    async def _store(self, copy: _Copy, held: _Held, stored: bytes, better: _Sealed) -> None:
        """Store a copy in place of ``stored``, unless another server did, and say so in the index.

        The index says first that it is being stored. A server that ends in between leaves that,
        and the next check finds out what is there.
        """
        entry = _Entry(
            commit=None,
            size=len(better.value),
            end=_end(),
            key_id=self._key_id,
            branch_id=branch_id(copy.source_id, copy.branch),
        )
        if better.value != stored:
            put = await self._index.put(copy.key, held, entry, limit=self._limit)
            if put is _Put.NO_ROOM:
                size_before = 0 if held.entry is None else held.entry.size
                self._note_no_room(copy, entry.size - size_before)
            if put is not _Put.DONE:
                return
            key = _COPY_PREFIX + copy.key
            if not await self._db.run_script(
                _COPY_SCRIPT, key, stored, better.value, _KEPT_SECONDS
            ):
                return
            self._count("written")
        # Read again: another server may have removed the entry since. Without one, nothing would
        # remove the copy before its end.
        held, _ = await self._index.get(copy.key)
        await self._index.put(copy.key, held, replace(entry, commit=better.commit))

    def _note_no_room(self, copy: _Copy, growth: int) -> None:
        self._no_room[copy.key] = (copy.source_id, growth)
        self._count("over_limit")
        if not self._no_room_logged:
            self._no_room_logged = True
            logger.warning(
                "There is no room for more copies of lost branches' policies in Redis: they may "
                "take {limit} MB (OPAL_SCOPES_KEEP_LAST_POLICY_MAX_MB). A server without a clone "
                "of the branches that got none cannot serve their scopes: push the branches "
                "again, or raise the limit",
                limit=self._limit // (1024 * 1024),
            )

    def _count(self, outcome: str) -> None:
        self._done[outcome] += 1
        metrics.increment("opal_server.scopes.policy_copies", tags={"outcome": outcome})

    def _log_done(self) -> None:
        """One line for all that was done since the last one, not one for each copy."""
        written, removed = self._done["written"], self._done["removed"]
        if written or removed:
            logger.info(
                "Copies of lost branches' policies in Redis: stored {written}, and removed "
                "{removed} whose branch is back",
                written=written,
                removed=removed,
            )
        self._done.clear()
        self._no_room_logged = bool(self._no_room)

    async def _on_thread[**P, T](
        self, work: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Run blocking work on the one thread of the copies, which policy requests don't share."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._thread, partial(work, *args, **kwargs))


def _end() -> int:
    return int(time.time()) + _KEPT_SECONDS


def _branch_ids(branches: Iterable[tuple[str, Collection[str]]]) -> frozenset[str]:
    """The branch_id of some branches of each of some clones."""
    return frozenset(branch_id(source_id, name) for source_id, names in branches for name in names)


def _copied(held: Mapping[str, _Held]) -> frozenset[str]:
    """The branch_id of each branch that the index says there is a copy of."""
    now = time.time()
    return frozenset(
        entry.branch_id
        for _, entry in held.values()
        if entry is not None and entry.commit is not None and entry.end >= now
    )


def _named_by(
    ids: Collection[str], tracked: Iterable[tuple[str, Collection[str]]]
) -> dict[str, dict[str, str]]:
    """The branches that ``ids`` name: by source id, the name of each by its branch_id."""
    found: dict[str, dict[str, str]] = {}
    for source_id, branches in tracked:
        by_id = {branch_id(source_id, branch): branch for branch in branches}
        if named := {i: branch for i, branch in by_id.items() if i in ids}:
            found[source_id] = named
    return found


def _is_before(clone: Path, commit: str, head: str) -> bool:
    """Whether the history of ``head`` has ``commit``; False when the clone lacks either."""
    try:
        repo = pygit2.Repository(str(clone))
    except pygit2.GitError:
        return False
    try:
        return repo.descendant_of(head, commit)
    except KeyError, ValueError, pygit2.GitError:
        return False
    finally:
        repo.free()
