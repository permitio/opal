"""Servers that share a Redis with copies of lost branches' policies, each with clones of its own.

Git, the syncs and the copies are the real ones. Redis is a stand-in whose keys end with a clock
that the test moves on; policy_copies_test runs its tests of the scripts on a real one too. The
servers of a test run in one process, one after the other: what the fetcher keeps in memory is
dropped as one hands over to the other.
"""

import asyncio
import base64
import contextlib
from collections.abc import AsyncGenerator, Callable, Collection, Mapping
from pathlib import Path
from typing import Any, cast, override

import pytest
from opal_common.schemas.policy import PolicyBundle
from opal_common.schemas.scopes import Scope
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import policy_copies, wanted_copies
from opal_server.scopes.policy_copies import PolicyCopies, ReadCopy
from opal_server.scopes.record_encryption import ScopeRecordError
from opal_server.scopes.remote_check import RemoteCheck, RemoteCheckTask, RemoteList
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.source_changes import filters_fingerprint
from opal_server.scopes.task import _preload
from opal_server.tests.conftest import GitOrigin
from opal_server.tests.scope_fakes import WritableScopeStore, git_scope
from opal_server.tests.scope_leader import Leader, _running
from opal_server.tests.scope_policy_clone_wait_test import until
from opal_server.tests.scope_redis_fake import FakeRedis, _bytes
from opal_server.tests.token_cutoff_fakes import ManualTime
from redis.exceptions import OutOfMemoryError

KEPT = policy_copies._KEPT_SECONDS

type _Arg = bytes | str | int


def sealing_key(key_id: str) -> str:
    """A key as the settings take it, always the same one for an id."""
    return f"{key_id}:{base64.b64encode(key_id.encode().ljust(32, b'.')).decode()}"


class CopiesRedis(FakeRedis):
    """A FakeRedis whose keys end, and which runs the scripts of the copies."""

    def __init__(self, clock: ManualTime) -> None:
        super().__init__()
        self._clock = clock
        #: When each key that has an end ends.
        self.ends: dict[str, float] = {}
        #: Every command that was sent: its name, or its script.
        self.sent: list[str] = []
        #: Whether a command that is sent now fails, as when no Redis answers.
        self.fails: Callable[[str], bool] = lambda _command: False
        #: Whether its memory is full: it refuses what takes more, and does all else.
        self.is_full = False
        #: The key of each value that was read whole.
        self.gets: list[str] = []

    def end_keys(self) -> None:
        """Drop the keys whose end has come, and the hashes that have no field left."""
        ended = {key for key, end in self.ends.items() if end <= self._clock.now}
        empty = {key for key, fields in self.hashes.items() if not fields}
        for key in ended | empty:
            self.ends.pop(key, None)
            self.values.pop(key, None)
            self.hashes.pop(key, None)

    def _needs_memory(self) -> None:
        if self.is_full:
            msg = "command not allowed when used memory > 'maxmemory'."
            raise OutOfMemoryError(msg)

    def _begin(self, command: str) -> None:
        self.sent.append(command)
        if self.fails(command):
            msg = "no Redis answers"
            raise ConnectionError(msg)
        self.end_keys()

    @override
    def _hash(self, key: str) -> dict[bytes, bytes]:
        self._begin("hash")
        return super()._hash(key)

    @override
    def _exists(self, key: str) -> int:
        self._begin("exists")
        return super()._exists(key)

    @override
    def _start(self, key: str, end: int) -> bytes:
        self._begin("getrange")
        return super()._start(key, end)

    @override
    async def get(self, key: str) -> bytes | None:
        await asyncio.sleep(0)
        self._begin("get")
        self.gets.append(key)
        return await super().get(key)

    @override
    async def delete(self, key: str) -> None:
        await asyncio.sleep(0)
        self._begin("delete")
        self.ends.pop(key, None)
        self.hashes.pop(key, None)
        await super().delete(key)

    async def expire(self, key: str, seconds: int) -> bool:
        await asyncio.sleep(0)
        self._begin("expire")
        if not super()._exists(key):
            return False
        self.ends[key] = self._clock.now + seconds
        return True

    async def hdel(self, key: str, *fields: bytes | str) -> int:
        await asyncio.sleep(0)
        self._begin("hdel")
        held = self.hashes.get(key, {})
        return sum(held.pop(_bytes(field), None) is not None for field in fields)

    async def ttl(self, key: str) -> int:
        """The seconds until a key ends; -1 for one without an end, -2 for none."""
        self.end_keys()
        if key in self.ends:
            return int(self.ends[key] - self._clock.now)
        return -1 if super()._exists(key) else -2

    @override
    async def eval(self, script: str, _keys: int, key: str, *args: _Arg) -> int:
        await asyncio.sleep(0)
        self._begin(script)
        if script == policy_copies._INDEX_SCRIPT:
            return self._change_index(key, *args)
        if script == policy_copies._COPY_SCRIPT:
            return self._change_copy(key, *args)
        if script == wanted_copies._ASK_SCRIPT:
            return self._ask_for(key, *args)
        return await super().eval(script, _keys, key, *cast(tuple[bytes | str, ...], args))

    def _change_index(self, key: str, *args: _Arg) -> int:
        field, expected, value = (_bytes(cast(bytes | str, arg)) for arg in args[:3])
        growth, limit, seconds = (int(arg) for arg in args[3:])
        fields = self.hashes.setdefault(key, {})
        held = fields.get(field, b"")
        if held == value:
            return 1
        if held != expected:
            return 0
        total = int(fields.get(b"bytes", b"0"))
        if growth > 0 and 0 <= limit < total + growth:
            return -1
        if value:
            self._needs_memory()
            fields[field] = value
        else:
            del fields[field]
        fields[b"bytes"] = str(total + growth).encode()
        self.ends[key] = self._clock.now + seconds
        return 1

    def _ask_for(self, key: str, asked_at: _Arg, seconds: _Arg, *branches: _Arg) -> int:
        self._needs_memory()
        fields = self.hashes.setdefault(key, {})
        for branch in branches:
            fields[_bytes(cast(bytes | str, branch))] = str(asked_at).encode()
        self.ends[key] = self._clock.now + int(seconds)
        return 1

    def _change_copy(self, key: str, *args: _Arg) -> int:
        expected, value = (_bytes(cast(bytes | str, arg)) for arg in args[:2])
        held = self.values.get(key, b"")
        if held == value:
            return 1
        if held != expected:
            return 0
        self._needs_memory()
        self._store(key, value)
        self.ends[key] = self._clock.now + int(args[2])
        return 1


class CopiesStore(WritableScopeStore):
    """The scopes every server serves. The copies are in its Redis."""

    def __init__(self, db: RedisDB) -> None:
        super().__init__()
        self.db = db
        #: The id of each scope whose record was read by itself.
        self.read: list[str] = []
        #: The scopes whose record does not open.
        self.unreadable: set[str] = set()

    @override
    async def get(self, scope_id: str) -> Scope:
        self.read.append(scope_id)
        if scope_id in self.unreadable:
            raise ScopeRecordError(scope_id, "k0", "is sealed with another key")
        return await super().get(scope_id)


class HurriedCheck:
    """The remote check, of which only is known what it was asked to hurry."""

    def __init__(self) -> None:
        #: The source id of each, and whether another server noted its branches.
        self.hurried: list[tuple[str, bool]] = []

    def hurry(self, source_id: str, *, noted_elsewhere: bool = False) -> None:
        self.hurried.append((source_id, noted_elsewhere))


class Server:
    """An OPAL server with a disk of its own."""

    def __init__(
        self,
        base_dir: Path,
        store: CopiesStore,
        source_id: str,
        *,
        endpoint: object | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.store = store
        self._source_id = source_id
        self.leader = Leader(base_dir, store=store, endpoint=endpoint)
        self.check = HurriedCheck()
        self.restarts()

    def restarts(self) -> None:
        """Take the settings as they are now."""
        service = self.leader.service
        self.copies = PolicyCopies(
            self.base_dir, cast(ScopeRepository, self.store), service.branches, service.refused
        )
        service.copies = self.copies

    async def syncs(self) -> None:
        """Clone or fetch what the scopes name, as the repository is now."""
        GitPolicyFetcher.reset_caches()
        await self.leader.service.sync_scopes()
        GitPolicyFetcher.reset_caches()

    async def hears(
        self,
        *,
        lost: Mapping[str, str] | None = None,
        present: Mapping[str, str] | None = None,
        missing: Collection[str] = (),
    ) -> None:
        """Hear a good list of the repository's branches, and do all that comes of it."""
        await self.copies.on_list(
            RemoteList(self._source_id, lost or {}, present or {}, frozenset(missing))
        )
        async with self.runs():
            await until(self.is_done)

    def runs(self) -> contextlib.AbstractAsyncContextManager[None]:
        """The leader looks after the copies within the block. No repository is checked."""
        return _running(self.copies.run(cast(RemoteCheck, self.check)))

    @contextlib.asynccontextmanager
    async def checks(self) -> AsyncGenerator[RemoteCheckTask]:
        """The leader checks the repository too, within the block."""
        async with (
            self.leader.checking(self.copies.on_list) as check,
            _running(self.copies.run(check)),
        ):
            yield check

    def is_done(self) -> bool:
        """Whether all is done that came of the lists so far."""
        return not self.copies._changed.is_set()

    def fetcher(self, scope_id: str) -> GitPolicyFetcher:
        """The fetcher a policy request of the scope is answered with."""
        return GitPolicyFetcher(self.base_dir, scope_id, self.store.scopes[scope_id].policy)

    async def reads(self, scope_id: str) -> PolicyBundle | None:
        """The copy that a policy request of the scope would get."""
        return (await self.looks_for_copy(scope_id)).bundle

    async def looks_for_copy(self, scope_id: str) -> ReadCopy:
        """What a policy request of the scope finds when it looks for a copy."""
        fetcher = self.fetcher(scope_id)
        filters = filters_fingerprint(fetcher.source)
        return await self.copies.read(fetcher.clone_source_id, fetcher.branch, filters)


class Fleet:
    """Servers whose scopes are all on branches of one repository."""

    def __init__(self, base_dir: Path, origin: GitOrigin, monkeypatch: pytest.MonkeyPatch) -> None:
        self._base_dir = base_dir
        self._monkeypatch = monkeypatch
        self.origin = origin
        self.source_id = GitPolicyFetcher.repo_source_ids(origin.url)[0]
        self.clock = ManualTime()
        self.redis = CopiesRedis(self.clock)
        self.store = CopiesStore(self.redis.db())
        monkeypatch.setattr(policy_copies, "time", self.clock)
        monkeypatch.setattr(wanted_copies, "time", self.clock)
        self.sets("SCOPES_KEEP_LAST_POLICY", "redis")
        self.has_keys("k1")

    def sets(self, setting: str, value: object) -> None:
        """Have a setting for the servers that start from now on."""
        self._monkeypatch.setattr(opal_server_config, setting, value)

    def has_keys(self, key_id: str | None, *old: str) -> None:
        """Have these keys for the servers that start from now on."""
        self.sets("SCOPES_SECRETS_KEY", None if key_id is None else sealing_key(key_id))
        self.sets("SCOPES_SECRETS_OLD_KEYS", [sealing_key(old_id) for old_id in old])

    def puts(self, scope_id: str, branch: str, /, **source: Any) -> None:
        """Store a scope on a branch, ``source`` being what else its source says."""
        scope = git_scope(scope_id, self.origin.url, branch)
        policy = scope.policy.model_copy(update=source)
        self.store.scopes[scope_id] = scope.model_copy(update={"policy": policy})

    def new_server(self, name: str, *, endpoint: object | None = None) -> Server:
        """A server that has no clone. Its leader publishes on ``endpoint``, or on Clients."""
        return Server(self._base_dir / name, self.store, self.source_id, endpoint=endpoint)

    async def server(self, name: str) -> Server:
        """A server that has cloned what the scopes name."""
        server = self.new_server(name)
        await server.syncs()
        return server

    async def starts(self, server: Server) -> None:
        """Have a server do what it does before its workers start: the preload's work."""
        self.sets("BASE_DIR", str(server.base_dir))
        GitPolicyFetcher.reset_caches()
        await _preload(cast(ScopeRepository, self.store), server.leader.service)
        GitPolicyFetcher.reset_caches()

    def head(self, branch: str) -> str:
        """The commit a branch of the repository is at."""
        return str(self.origin.repo.references[f"refs/heads/{branch}"].target)

    def deletes(self, *branches: str) -> dict[str, str]:
        """Delete branches of the repository: the commit each was at."""
        heads = {branch: self.head(branch) for branch in branches}
        for branch in branches:
            self.origin.delete(branch)
        return heads

    def evicts(self, scope_id: str) -> None:
        """Have Redis drop the copy that a scope is served from, as it may when it is full."""
        name = policy_copies._COPY_PREFIX + self.key(scope_id)
        del self.redis.values[name]
        del self.redis.ends[name]

    def key(self, scope_id: str) -> str:
        """The key of the copy that the scope is served from."""
        source = self.store.scopes[scope_id].policy
        source_id = GitPolicyFetcher.source_id(source)
        return policy_copies.copy_key(source_id, source.branch, filters_fingerprint(source))

    def ids(self, *branches: str) -> set[str]:
        """What names branches of the repository in Redis."""
        return {wanted_copies.branch_id(self.source_id, branch) for branch in branches}

    def wanted(self) -> set[str]:
        """The ids of the branches that Redis has on the wanted list."""
        self.redis.end_keys()
        return {id_.decode() for id_ in self.redis.hashes.get(wanted_copies._WANTED_KEY, ())}

    def copies(self) -> dict[str, bytes]:
        """Every copy that Redis holds now, by its copy key."""
        self.redis.end_keys()
        return {
            key.removeprefix(policy_copies._COPY_PREFIX): value
            for key, value in self.redis.values.items()
            if key.startswith(policy_copies._COPY_PREFIX)
        }

    def index(self) -> dict[str, policy_copies._Entry]:
        """What the index says of each copy, as it is written."""
        self.redis.end_keys()
        fields = dict(self.redis.hashes.get(policy_copies._INDEX_KEY, {}))
        fields.pop(b"bytes", None)
        entries = {}
        for key, raw in fields.items():
            entry = policy_copies._Entry.parse(raw)
            assert entry is not None, raw
            entries[key.decode()] = entry
        return entries

    def total(self) -> int:
        """The size of all copies that the index says."""
        return int(self.redis.hashes.get(policy_copies._INDEX_KEY, {}).get(b"bytes", b"0"))

    def entries(self) -> dict[str, policy_copies._Entry]:
        """The index, which says of every copy how large it is and when it ends, and of no other."""
        entries, copies = self.index(), self.copies()
        assert {key: entry.size for key, entry in entries.items()} == {
            key: len(value) for key, value in copies.items()
        }
        assert {key: entry.end for key, entry in entries.items()} == {
            key: self.redis.ends[policy_copies._COPY_PREFIX + key] for key in copies
        }
        assert all(entry.commit is not None for entry in entries.values())
        assert self.total() == sum(map(len, copies.values()))
        return entries
