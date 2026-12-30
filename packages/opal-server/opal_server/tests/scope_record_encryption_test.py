"""Scope records sealed with OPAL_SCOPES_SECRETS_KEY.

A scope was stored in Redis as its JSON: its SSH key, token or password,
a password in its URL and its data entries' fetch headers as written, for
anyone who can read the store. With a key set, each record is stored as
one AES-256-GCM envelope bound to its scope id; a record copied under
another scope's key does not open.

At start, the preload (or, without one, the leader) rewrites every record
into the form the settings ask for: sealed with OPAL_SCOPES_SECRETS_KEY, or
stored as its JSON when that key is only among OPAL_SCOPES_SECRETS_OLD_KEYS
(the way back). A record sealed with a key the settings do not give stops
the start.

The tests run against the Redis on 127.0.0.1:6379, under a key prefix of
their own, and skip where no Redis answers there.
"""

import asyncio
import base64
import json
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict, cast

import opal_server.scopes.task as task_module
import pygit2
import pytest
import pytest_asyncio
import redis as sync_redis
import redis.asyncio as redis
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from opal_common import logger as opal_common_logger
from opal_common.logger import logger
from opal_common.schemas.data import DataSourceConfig, DataSourceEntry
from opal_common.schemas.policy_source import (
    GitHubTokenAuthData,
    GitPolicyScopeSource,
    NoAuthData,
    SSHAuthData,
    UserPassAuthData,
)
from opal_common.schemas.scopes import Scope
from opal_common.start_refusal import StartRefusedError
from opal_common.tests.keyless_start import free_port
from opal_common.tests.log_capture import capture_records
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_cli import cli_clone
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.redis_utils import RedisDB
from opal_server.scopes import scope_repository as scope_repository_module
from opal_server.scopes.loader import load_scopes
from opal_server.scopes.record_encryption import RecordKeys, ScopeRecordError, SealedKind
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.startup_checks import check_scopes_settings
from opal_server.tests.conftest import GitOrigin, Sshd
from opal_server.tests.redis_db_reconnect_test import (
    REDIS_HOST,
    REDIS_PORT,
    requires_redis,
)

_ENVELOPE_FIELDS = {"v", "kid", "nonce", "ct"}
_FAKE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\n{}\n-----END OPENSSH PRIVATE KEY-----\n"

type _Auth = SSHAuthData | GitHubTokenAuthData | UserPassAuthData


class _Envelope(TypedDict):
    """A sealed record, as stored (scopes/record_encryption.py)."""

    v: int
    kid: str
    nonce: str
    ct: str


def _key(key_id: str, length: int = 32) -> str:
    """A key as the settings take it: ``<key id>:<base64 of the key>``."""
    return f"{key_id}:{base64.b64encode(secrets.token_bytes(length)).decode()}"


@dataclass
class _Store:
    db: RedisDB
    admin: redis.Redis
    prefix: str
    monkeypatch: pytest.MonkeyPatch

    def repository(self, key: str | None = None, old_keys: Sequence[str] = ()) -> ScopeRepository:
        """A ScopeRepository on this store, made with these settings."""
        self.monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", key)
        self.monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", list(old_keys))
        repository = ScopeRepository(self.db)
        repository._prefix = self.prefix
        return repository

    def redis_key(self, scope_id: str) -> str:
        return f"{self.prefix}:{scope_id}"

    async def raw(self, scope_id: str) -> bytes:
        value = await self.admin.get(self.redis_key(scope_id))
        assert value is not None, f"scope {scope_id} is not stored"
        assert isinstance(value, bytes), value
        return value


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Store]:
    """A Redis store under a key prefix of its own, its keys deleted at the end."""
    prefix = f"opal-test:{uuid.uuid4().hex}/Scope"
    db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")
    admin = redis.Redis(host=REDIS_HOST, port=REDIS_PORT)
    try:
        yield _Store(db, admin, prefix, monkeypatch)
    finally:
        keys = [key async for key in admin.scan_iter(match=f"{prefix}:*")]
        if keys:
            await admin.delete(*keys)
        await db.close()
        await admin.aclose()


@pytest.fixture
def errors() -> Iterator[Callable[[], list[str]]]:
    """The ERROR lines logged meanwhile, as a function."""
    records: list[str] = []
    sink = logger.add(lambda m: records.append(m.record["message"]), level="ERROR")
    yield lambda: list(records)
    logger.remove(sink)


def _secret() -> str:
    return secrets.token_hex(16)


def _auth(kind: str, secret: str) -> _Auth:
    if kind == "ssh":
        return SSHAuthData(username="git", private_key=_FAKE_KEY.format(secret))
    if kind == "github_token":
        return GitHubTokenAuthData(token=secret)
    return UserPassAuthData(username="u", password=secret)


def _scope(
    scope_id: str, auth: _Auth | None = None, url_password: str = "", header: str = ""
) -> Scope:
    credentials = f"u:{url_password}@" if url_password else ""
    entries: list[DataSourceEntry] = []
    if header:
        entries.append(
            DataSourceEntry(
                url="https://data.example.test/users",
                config={"headers": {"Authorization": f"Bearer {header}"}},
                topics=["users"],
                dst_path="/users",
            )
        )
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(
            source_type="git",
            url=f"https://{credentials}git.example.test/org/policy.git",
            branch="main",
            auth=auth or NoAuthData(),
        ),
        data=DataSourceConfig(entries=entries),
    )


def _envelope(raw: bytes) -> _Envelope:
    record = json.loads(raw)
    assert isinstance(record, dict), record
    assert set(record) == _ENVELOPE_FIELDS, record
    return cast(_Envelope, record)


@pytest.mark.parametrize("kind", ["ssh", "github_token", "userpass"])
@requires_redis
@pytest.mark.asyncio
async def test_a_stored_record_holds_none_of_its_secrets_and_names_its_key(
    kind: str, store: _Store
) -> None:
    """Mutation: storing the scope's JSON as before fails here."""
    auth_secret, url_password, header = _secret(), _secret(), _secret()
    scope = _scope("a", _auth(kind, auth_secret), url_password, header)
    repository = store.repository(key=_key("k1"))

    await repository.put(scope)

    raw = await store.raw("a")
    for secret in (auth_secret, url_password, header):
        assert secret.encode() not in raw
    assert _envelope(raw)["kid"] == "k1"
    assert await repository.get("a") == scope
    assert await repository.all() == [scope]


@requires_redis
@pytest.mark.asyncio
async def test_a_record_copied_under_another_scope_s_key_does_not_open(
    store: _Store, errors: Callable[[], list[str]]
) -> None:
    """The scope id is the envelope's associated data.

    Mutation: sealing without it opens A's record as B's.
    """
    repository = store.repository(key=_key("k1"))
    await repository.put(_scope("a", url_password=_secret()))
    await repository.put(_scope("b"))
    await store.admin.set(store.redis_key("b"), await store.raw("a"))

    with pytest.raises(ScopeRecordError, match="does not belong to scope 'b'"):
        await repository.get("b")
    assert [scope.scope_id for scope in await repository.all()] == ["a"]
    logged = errors()
    assert any("'b'" in line and "k1" in line for line in logged), logged


@requires_redis
@pytest.mark.asyncio
async def test_a_clone_through_git_cli_gets_the_key_the_record_holds(
    store: _Store,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sshd takes only its client key.

    The sshd takes only its client key: the clone works only with the key
    the sealed record holds.
    """
    key_files = tmp_path / "shm"
    key_files.mkdir()
    monkeypatch.setattr(git_cli, "_SHM", str(key_files))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    origin = make_origin(tmp_path / "served" / "repo.git")
    url = sshd.url(origin.path)
    scope = Scope(
        scope_id="ssh",
        policy=GitPolicyScopeSource(
            source_type="git",
            url=url,
            branch="master",
            auth=SSHAuthData(username="git", private_key=sshd.client_key),
        ),
    )
    repository = store.repository(key=_key("k1"))
    await repository.put(scope)
    raw = await store.raw("ssh")
    assert _envelope(raw)["kid"] == "k1"
    assert b"PRIVATE KEY" not in raw

    stored = await repository.get("ssh")
    dest = tmp_path / "clone"
    await cli_clone(url, dest, stored.policy, remote="origin", timeout=60)

    clone = pygit2.Repository(str(dest))
    try:
        assert "refs/remotes/origin/master" in list(clone.references)
    finally:
        clone.free()
    assert list(key_files.iterdir()) == []


@requires_redis
@pytest.mark.asyncio
async def test_with_no_key_a_record_is_stored_as_before(store: _Store) -> None:
    scope = _scope("a", _auth("userpass", _secret()))
    repository = store.repository()

    await repository.put(scope)

    assert await store.raw("a") == scope.model_dump_json().encode()
    assert await repository.get("a") == scope


@requires_redis
@pytest.mark.asyncio
async def test_a_plain_record_is_still_read_with_a_key_set(store: _Store) -> None:
    """A record stored before the key was set, or by an earlier release."""
    scope = _scope("plain", _auth("github_token", _secret()))
    await store.admin.set(store.redis_key("plain"), scope.model_dump_json())
    repository = store.repository(key=_key("k1"))

    assert await repository.get("plain") == scope
    assert await repository.all() == [scope]


@requires_redis
@pytest.mark.asyncio
async def test_an_old_key_opens_the_records_it_sealed_and_put_seals_with_the_key(
    store: _Store,
) -> None:
    old = _key("k0")
    scope = _scope("a", _auth("userpass", _secret()))
    await store.repository(key=old).put(scope)
    repository = store.repository(key=_key("k1"), old_keys=[old])

    assert await repository.get("a") == scope
    await repository.put(scope)
    assert _envelope(await store.raw("a"))["kid"] == "k1"
    assert await repository.get("a") == scope


@pytest.mark.parametrize("settings", ["other key", "no key"])
@requires_redis
@pytest.mark.asyncio
async def test_a_record_whose_key_the_settings_do_not_give_fails_by_its_key_id(
    settings: str, store: _Store, errors: Callable[[], list[str]]
) -> None:
    """Its own scope fails, by name; every other scope is still read."""
    await store.repository(key=_key("k9")).put(_scope("sealed"))
    await store.repository().put(_scope("plain"))
    repository = store.repository(key=_key("k1") if settings == "other key" else None)

    with pytest.raises(ScopeRecordError, match="'k9'") as info:
        await repository.get("sealed")
    assert "OPAL_SCOPES_SECRETS_KEY" in str(info.value)
    assert [scope.scope_id for scope in await repository.all()] == ["plain"]
    logged = errors()
    assert any("'sealed'" in line and "'k9'" in line for line in logged), logged


@requires_redis
@pytest.mark.asyncio
async def test_an_altered_record_does_not_open(store: _Store) -> None:
    repository = store.repository(key=_key("k1"))
    await repository.put(_scope("a", url_password=_secret()))
    envelope = _envelope(await store.raw("a"))
    ct = bytearray(base64.b64decode(envelope["ct"]))
    ct[0] ^= 1
    envelope["ct"] = base64.b64encode(bytes(ct)).decode()
    await store.admin.set(store.redis_key("a"), json.dumps(envelope))

    with pytest.raises(ScopeRecordError, match="does not belong to scope 'a'"):
        await repository.get("a")


@requires_redis
@pytest.mark.asyncio
async def test_two_seals_of_one_record_differ(store: _Store) -> None:
    """A nonce of its own per seal: the same record sealed twice is two different values."""
    scope = _scope("a", _auth("userpass", _secret()))
    repository = store.repository(key=_key("k1"))

    await repository.put(scope)
    first = _envelope(await store.raw("a"))
    await repository.put(scope)
    second = _envelope(await store.raw("a"))

    assert first["nonce"] != second["nonce"]
    assert first["ct"] != second["ct"]


@pytest.mark.parametrize(
    ("key", "old_keys", "setting"),
    [
        ("k1", [], "OPAL_SCOPES_SECRETS_KEY"),
        (":" + base64.b64encode(bytes(32)).decode(), [], "OPAL_SCOPES_SECRETS_KEY"),
        ("k 1:" + base64.b64encode(bytes(32)).decode(), [], "OPAL_SCOPES_SECRETS_KEY"),
        ("k1:not base64!", [], "OPAL_SCOPES_SECRETS_KEY"),
        (_key("k1", 16), [], "OPAL_SCOPES_SECRETS_KEY"),
        (_key("k1", 33), [], "OPAL_SCOPES_SECRETS_KEY"),
        (_key("k1"), [_key("k0", 31)], "OPAL_SCOPES_SECRETS_OLD_KEYS"),
        (_key("k1"), [_key("k1")], "OPAL_SCOPES_SECRETS_OLD_KEYS"),
        (None, [_key("k0"), _key("k0")], "OPAL_SCOPES_SECRETS_OLD_KEYS"),
    ],
    ids=[
        "no colon",
        "empty key id",
        "key id with a space",
        "not base64",
        "16 bytes",
        "33 bytes",
        "old key of 31 bytes",
        "key id repeated",
        "old key id repeated",
    ],
)
def test_a_key_setting_that_cannot_work_is_refused_by_name(
    key: str | None, old_keys: list[str], setting: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal names the setting and never the key."""
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", key)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", old_keys)

    with pytest.raises(ValueError, match=setting) as info:
        ScopeRepository(RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}"))

    for spec in [key or "", *old_keys]:
        material = spec.partition(":")[2]
        if material:
            assert material not in str(info.value)


# --- other values sealed with the same keys -----------------------------------

_NOTE = SealedKind(b"opal/test-note/v1\x00", "note", "team")


def test_a_record_sealed_by_an_earlier_release_opens() -> None:
    """What a record is bound to is part of what is stored.

    Mutation: another prefix for scope records leaves every stored one unreadable.
    """
    key = secrets.token_bytes(32)
    nonce = secrets.token_bytes(12)
    record = _scope("a", _auth("userpass", _secret())).model_dump_json().encode()
    sealed = AESGCM(key).encrypt(nonce, record, b"opal/scope-record/v1\x00a")
    stored = json.dumps(
        {
            "v": 1,
            "kid": "k1",
            "nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(sealed).decode(),
        }
    )
    keys = RecordKeys(f"k1:{base64.b64encode(key).decode()}", [])

    assert keys.open("a", stored) == record


def test_a_sealed_value_opens_only_as_the_kind_it_was_sealed_as() -> None:
    """The kind's prefix is part of what a value is bound to.

    Mutation: one prefix for every kind opens a scope's record as a note, and a note as a record.
    """
    keys = RecordKeys(_key("k1"), [])
    note = keys.seal("a", b"\x00 any \xff bytes", kind=_NOTE)
    record = keys.seal("a", b"{}")

    assert keys.open_sealed("a", note, kind=_NOTE) == b"\x00 any \xff bytes"
    with pytest.raises(ScopeRecordError, match="does not belong to scope 'a'"):
        keys.open("a", note)
    with pytest.raises(ScopeRecordError, match="does not belong to team 'a'") as refused:
        keys.open_sealed("a", record, kind=_NOTE)
    assert str(refused.value).startswith("The stored note of team 'a' ")
    assert "scope" not in str(refused.value)


@pytest.mark.parametrize("plain", [b"", b"{}", '{"scope_id": "a"}', b"\x1f\x8b\x08\x00"])
def test_a_value_that_is_never_stored_plain_is_refused_when_it_is(plain: bytes | str) -> None:
    """Whoever can write to Redis can write a plain value; only a server can write a sealed one.

    Mutation: returning a plain value as it is, as for a scope record, takes it for the server's.
    """
    keys = RecordKeys(_key("k1"), [])

    with pytest.raises(ScopeRecordError, match="The stored note of team 'a' is not sealed"):
        keys.open_sealed("a", plain, kind=_NOTE)


def test_a_value_of_another_kind_names_its_owner_and_never_a_scope_when_it_does_not_open() -> None:
    keys = RecordKeys(_key("k1"), [])
    other = RecordKeys(_key("k9"), []).seal("a", b"text", kind=_NOTE)

    for stored, reason in (
        (other, "is sealed with key 'k9'"),
        ('{"v": 1}', "is not a sealed note"),
        ('{"v": 2, "kid": "k1", "nonce": "", "ct": ""}', "is sealed in envelope version 2"),
        ('{"v": 1, "kid": " ", "nonce": "", "ct": ""}', "has a key id that is not"),
        ('{"v": 1, "kid": "k1", "nonce": "-", "ct": ""}', "has a nonce that is not base64"),
        ('{"v": 1, "kid": "k1", "nonce": "", "ct": ""}', "has a nonce that is not 12 bytes"),
    ):
        with pytest.raises(ScopeRecordError, match=reason) as refused:
            keys.open_sealed("a", stored, kind=_NOTE)
        assert str(refused.value).startswith("The stored note of team 'a' "), reason
        assert "scope" not in str(refused.value), reason


# --- at start: every record rewritten into the form the settings ask for -----

_NO_KEY_WARNING = "OPAL_SCOPES_SECRETS_KEY is not set"
_REWROTE = "Rewrote "


@pytest.fixture
def first_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process in which no start has rewritten the stored records yet.

    A process in which no start has rewritten the stored records yet, as
    a server's first leader with no preload before it. (conftest says one
    has, for every other test.).
    """
    monkeypatch.setattr(scope_repository_module, "_resealed_at_start", False)


def _messages(records: list[dict[str, Any]], level: str) -> list[str]:
    return [r["message"] for r in records if r["level"].name == level]


async def _source_ids(repository: ScopeRepository) -> list[str]:
    return sorted(GitPolicyFetcher.source_id(s.policy) for s in await repository.all())


def _by_id(scopes: list[Scope]) -> list[Scope]:
    return sorted(scopes, key=lambda scope: scope.scope_id)


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_plain_records_are_sealed_and_sealed_ones_are_left_as_stored(
    store: _Store,
) -> None:
    """Mixed records: one stored before the key was set, one sealed since.

    Mutation: no rewrite at start leaves the plain record as written;
    rewriting every record writes the sealed one again, with a nonce of its
    own.
    """
    auth_secret, url_password, header = _secret(), _secret(), _secret()
    plain = _scope("plain", _auth("ssh", auth_secret), url_password, header)
    sealed = _scope("sealed", _auth("github_token", _secret()))
    await store.repository().put(plain)
    repository = store.repository(key=_key("k1"))
    await repository.put(sealed)
    sealed_before = await store.raw("sealed")
    ids_before = await repository.ids()
    source_ids_before = await _source_ids(repository)

    with capture_records() as logs:
        await scope_repository_module.reseal_at_start(repository, refuse=True)

    raw = await store.raw("plain")
    assert _envelope(raw)["kid"] == "k1"
    for secret in (auth_secret, url_password, header):
        assert secret.encode() not in raw
    assert await store.raw("sealed") == sealed_before
    assert await repository.get("plain") == plain
    assert await repository.ids() == ids_before
    assert await _source_ids(repository) == source_ids_before
    infos = _messages(logs.deployed, "INFO")
    [rewrote] = [m for m in infos if m.startswith(_REWROTE)]
    assert rewrote.startswith("Rewrote 1 stored scope record"), rewrote
    assert "'k1'" in rewrote
    assert not [m for m in _messages(logs.emitted, "WARNING") if _NO_KEY_WARNING in m]


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_a_rotation_seals_every_record_with_the_new_key(store: _Store) -> None:
    """A start rewrites every record under the new key, keeping their ids and clone ids.

    OPAL_SCOPES_SECRETS_KEY is the new key and the earlier one is among
    OPAL_SCOPES_SECRETS_OLD_KEYS: after the start a server given the new key
    alone reads every record, with the same ids and clone ids.

    Mutation: leaving the records of the old key as they are fails that
    read.
    """
    old, new = _key("k0"), _key("k1")
    under_old = _scope("old", _auth("userpass", _secret()), header=_secret())
    plain = _scope("plain", _auth("github_token", _secret()))
    under_new = _scope("new", url_password=_secret())
    await store.repository(key=old).put(under_old)
    await store.repository().put(plain)
    await store.repository(key=new).put(under_new)
    repository = store.repository(key=new, old_keys=[old])
    source_ids_before = await _source_ids(repository)

    await scope_repository_module.reseal_at_start(repository, refuse=True)

    for scope_id in ("old", "plain", "new"):
        assert _envelope(await store.raw(scope_id))["kid"] == "k1"
    new_only = store.repository(key=new)
    assert _by_id(await new_only.all()) == [under_new, under_old, plain]
    assert await new_only.ids() == ["new", "old", "plain"]
    assert await _source_ids(new_only) == source_ids_before


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_the_way_back_stores_every_record_as_its_json(store: _Store) -> None:
    """With only old keys set, every record is stored as an earlier release stores it.

    OPAL_SCOPES_SECRETS_KEY unset and its key among
    OPAL_SCOPES_SECRETS_OLD_KEYS: every record is stored as an earlier
    release stores it, and a server with no key settings reads them all.

    Mutation: rewriting only towards a key leaves the sealed records sealed.
    """
    key = _key("k1")
    scopes = [
        _scope("a", _auth("ssh", _secret()), url_password=_secret()),
        _scope("b", _auth("userpass", _secret()), header=_secret()),
        _scope("c", _auth("github_token", _secret())),
    ]
    for scope in scopes[:2]:
        await store.repository(key=key).put(scope)
    await store.repository().put(scopes[2])
    repository = store.repository(old_keys=[key])

    await scope_repository_module.reseal_at_start(repository, refuse=True)

    for scope in scopes:
        assert await store.raw(scope.scope_id) == scope.model_dump_json().encode()
    assert _by_id(await store.repository().all()) == scopes


@pytest.mark.parametrize("settings", ["other keys", "no key"])
@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_a_record_sealed_with_a_key_the_settings_do_not_give_stops_it(
    settings: str, store: _Store
) -> None:
    """The refusal names the key id, its scope and both settings, once, before any rewrite.

    The refusal names the key id, its scope and both settings, is logged
    once at ERROR, and comes before any record is rewritten.

    Mutation: without the refusal the start goes on and seals the plain
    record; refusing after the rewrite seals it too.
    """
    await store.repository(key=_key("k9")).put(_scope("lost", _auth("userpass", _secret())))
    await store.repository().put(_scope("plain", _auth("github_token", _secret())))
    plain_before = await store.raw("plain")
    lost_before = await store.raw("lost")
    if settings == "other keys":
        repository = store.repository(key=_key("k1"), old_keys=[_key("k0")])
    else:
        repository = store.repository()

    with capture_records() as logs, pytest.raises(StartRefusedError) as refused:
        await scope_repository_module.reseal_at_start(repository, refuse=True)

    message = str(refused.value)
    assert message.startswith("Cannot start:"), message
    for part in (
        "'k9'",
        "'lost'",
        "OPAL_SCOPES_SECRETS_KEY",
        "OPAL_SCOPES_SECRETS_OLD_KEYS",
    ):
        assert part in message, message
    assert "'plain'" not in message
    assert _messages(logs.deployed, "ERROR") == [message]
    assert await store.raw("plain") == plain_before
    assert await store.raw("lost") == lost_before


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_a_leader_without_a_preload_rewrites_the_records_and_logs_a_lost_key(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no preload (uvicorn alone) the leader rewrites the records when it starts.

    A worker past its start cannot stop the start: a record sealed with a key the settings do not
    give is logged at ERROR and left as stored, and every other record is rewritten.

    Mutation: without the rewrite in load_scopes the plain record stays as
    written.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", None)
    await store.repository(key=_key("k9")).put(_scope("lost"))
    await store.repository().put(_scope("plain", _auth("userpass", _secret())))
    lost_before = await store.raw("lost")
    repository = store.repository(key=_key("k1"))

    with capture_records() as logs:
        await load_scopes(repository)

    assert _envelope(await store.raw("plain"))["kid"] == "k1"
    assert await store.raw("lost") == lost_before
    [error] = _messages(logs.deployed, "ERROR")
    assert "'k9'" in error, error
    assert "'lost'" in error, error
    assert not error.startswith("Cannot start"), error


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_a_record_written_after_it_was_read_keeps_that_write(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PUT or a DELETE between the read and the rewrite wins.

    A PUT or a DELETE on another worker or replica between the read and
    the rewrite wins: the rewrite replaces only the value it read.

    Mutation: a plain SET in place of the compare-and-set puts the record
    back as read, over the PUT, and brings the deleted scope back.
    """
    await store.repository().put(_scope("put", _auth("userpass", _secret())))
    await store.repository().put(_scope("deleted"))
    await store.repository().put(_scope("still"))
    repository = store.repository(key=_key("k1"))
    written = _scope("put", _auth("github_token", _secret()))
    scan = repository.db.scan

    async def scan_then_write(pattern: str) -> AsyncIterator[tuple[bytes, bytes | None]]:
        async for item in scan(pattern):
            yield item
        await store.admin.set(store.redis_key("put"), written.model_dump_json())
        await store.admin.delete(store.redis_key("deleted"))

    monkeypatch.setattr(repository.db, "scan", scan_then_write)

    with capture_records() as logs:
        await scope_repository_module.reseal_at_start(repository, refuse=True)

    assert await store.raw("put") == written.model_dump_json().encode()
    assert await store.admin.get(store.redis_key("deleted")) is None
    assert _envelope(await store.raw("still"))["kid"] == "k1"
    infos = _messages(logs.deployed, "INFO")
    assert any(m.startswith("Rewrote 1 stored scope record") for m in infos), infos
    assert any("2 stored scope record" in m and "left" in m for m in infos), infos


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_a_refusal_names_five_scopes_of_a_lost_key_and_counts_the_rest(store: _Store) -> None:
    """However many records a lost key sealed, the refusal stays one line."""
    lost = _key("k9")
    for index in range(7):
        await store.repository(key=lost).put(_scope(f"lost-{index}"))
    repository = store.repository(key=_key("k1"))

    with pytest.raises(StartRefusedError) as refused:
        await scope_repository_module.reseal_at_start(repository, refuse=True)

    message = str(refused.value)
    assert message.startswith("Cannot start: 7 stored scope record(s)"), message
    named = [f"'lost-{index}'" in message for index in range(7)]
    assert named == [True] * 5 + [False] * 2, message
    assert "and 2 more" in message


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_a_record_that_does_not_open_is_logged_and_left_as_stored(
    store: _Store,
) -> None:
    """As a read of it is: its scope fails, the start goes on, and every other record is rewritten.

    Mutation: without the ERROR the record is left without a word.
    """
    old = _key("k0")
    await store.repository(key=old).put(_scope("a", url_password=_secret()))
    await store.admin.set(store.redis_key("b"), await store.raw("a"))
    await store.repository().put(_scope("plain"))
    copied = await store.raw("b")
    repository = store.repository(key=_key("k1"), old_keys=[old])

    with capture_records() as logs:
        await scope_repository_module.reseal_at_start(repository, refuse=True)

    assert await store.raw("b") == copied
    assert _envelope(await store.raw("a"))["kid"] == "k1"
    assert _envelope(await store.raw("plain"))["kid"] == "k1"
    [error] = _messages(logs.deployed, "ERROR")
    assert "'b'" in error, error
    assert "'k0'" in error, error
    assert "left as stored" in error, error


@requires_redis
@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_at_start_a_record_sealed_with_other_bytes_under_the_key_id_is_logged(
    store: _Store,
) -> None:
    """Two servers with one key id and other key bytes: the start reports the other's record.

    Two servers given one key id with other key bytes: the start reports
    the record the other sealed, rather than only the reads that follow.

    Mutation: not opening a record sealed under OPAL_SCOPES_SECRETS_KEY's
    id leaves it without a word at start.
    """
    await store.repository(key=_key("k1")).put(_scope("a", url_password=_secret()))
    sealed = await store.raw("a")
    repository = store.repository(key=_key("k1"))

    with capture_records() as logs:
        await scope_repository_module.reseal_at_start(repository, refuse=True)

    assert await store.raw("a") == sealed
    [error] = _messages(logs.deployed, "ERROR")
    assert "'a'" in error, error
    assert "'k1'" in error, error
    assert "left as stored" in error, error


@pytest.mark.asyncio
@pytest.mark.usefixtures("first_start")
async def test_a_leader_whose_redis_fails_while_rewriting_logs_it_and_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leader keeps its lock and goes on to its first sync; the next start rewrites.

    Mutation: without the except, load_scopes raises and the leader gives
    up its lock.
    """
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", _key("k1"))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    db = RedisDB(f"redis://127.0.0.1:{free_port()}")
    try:
        with capture_records() as logs:
            await load_scopes(ScopeRepository(db))
    finally:
        await db.close()

    [error] = _messages(logs.deployed, "ERROR")
    assert error.startswith("Could not rewrite the stored scope records"), error
    assert "ConnectionError" in error, error


def test_a_scopes_server_refuses_to_start_on_a_key_setting_that_cannot_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key setting without a colon is refused by the start checks.

    Among the scope settings that a worker, the preload and
    ``opal-server run`` check before they start; without OPAL_SCOPES nothing
    is checked. The key here has no colon; every other key setting that
    cannot work is in test_a_key_setting_that_cannot_work_is_refused_by_name.

    Mutation: without the check there, the first ScopeRepository raises
    instead, after the start.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", "k1")
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    monkeypatch.setattr(opal_server_config, "SCOPES", True)

    with pytest.raises(ValueError, match="OPAL_SCOPES_SECRETS_KEY"):
        check_scopes_settings()

    monkeypatch.setattr(opal_server_config, "SCOPES", False)
    check_scopes_settings()


# --- the preload, in gunicorn's master --------------------------------------


@dataclass
class _Preload:
    """A preload's scope store on the test Redis, and the stored values its sync found.

    A preload's scope store on the test Redis, and the stored values its
    sync found, one dict per sync.
    """

    prefix: str
    admin: sync_redis.Redis
    synced: list[dict[str, bytes]] = field(default_factory=list)

    def store_plain(self, scope: Scope) -> None:
        self.admin.set(f"{self.prefix}:{scope.scope_id}", scope.model_dump_json())

    def store_sealed(self, scope: Scope, key: str) -> None:
        sealed = RecordKeys(key, []).seal(scope.scope_id, scope.model_dump_json().encode())
        self.admin.set(f"{self.prefix}:{scope.scope_id}", sealed)

    def stored(self) -> dict[str, bytes]:
        values: dict[str, bytes] = {}
        for key in self.admin.scan_iter(match=f"{self.prefix}:*"):
            value = self.admin.get(key)
            assert isinstance(value, bytes), (key, value)
            values[key.decode()[len(self.prefix) + 1 :]] = value
        return values

    def leader_start(self) -> None:
        """load_scopes, as a worker forked from this preload runs it when it becomes the leader."""

        async def start() -> None:
            db = RedisDB(f"redis://{REDIS_HOST}:{REDIS_PORT}")
            try:
                repository = ScopeRepository(db)
                repository._prefix = self.prefix
                await load_scopes(repository)
            finally:
                await db.close()

        asyncio.run(start())


@pytest.fixture
def preload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_Preload]:
    """preload_scopes() in scopes mode on a store of its own, its sync recorded.

    preload_scopes() in scopes mode on a store of its own on the test Redis,
    with logging configured (as gunicorn_conf leaves it) and its sync
    recorded instead of run; the store's keys deleted at the end.
    """
    admin = sync_redis.Redis(host=REDIS_HOST, port=REDIS_PORT)
    seen = _Preload(prefix=f"opal-test:{uuid.uuid4().hex}/Scope", admin=admin)

    def repository(db: RedisDB) -> ScopeRepository:
        made = ScopeRepository(db)
        made._prefix = seen.prefix
        return made

    class _Service:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def sync_scopes(self, **_kwargs: object) -> None:
            seen.synced.append(seen.stored())

    monkeypatch.setattr(opal_common_logger, "_logs_configured", True)
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setattr(opal_server_config, "REDIS_URL", f"redis://{REDIS_HOST}:{REDIS_PORT}")
    monkeypatch.setattr(opal_server_config, "POLICY_REPO_URL", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_OLD_KEYS", [])
    monkeypatch.setattr(task_module, "ScopeRepository", repository)
    monkeypatch.setattr(task_module, "ScopesService", _Service)
    monkeypatch.setattr(task_module, "configure_server_metrics", lambda: None)
    try:
        yield seen
    finally:
        keys = list(admin.scan_iter(match=f"{seen.prefix}:*"))
        if keys:
            admin.delete(*keys)
        admin.close()


@requires_redis
@pytest.mark.usefixtures("first_start")
def test_the_preload_refuses_a_record_of_a_lost_key_before_its_sync(
    preload: _Preload, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gunicorn's master then ends with exit code 3 (gunicorn_conf.py).

    Mutation: without the rewrite at the start of the preload, the sync runs.
    """
    preload.store_sealed(_scope("lost", _auth("userpass", _secret())), _key("k9"))
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", _key("k1"))

    with capture_records() as logs, pytest.raises(StartRefusedError) as refused:
        task_module.ScopesPolicyWatcherTask.preload_scopes()

    assert "'k9'" in str(refused.value)
    assert "'lost'" in str(refused.value)
    assert _messages(logs.deployed, "ERROR") == [str(refused.value)]
    assert preload.synced == []


@requires_redis
@pytest.mark.usefixtures("first_start")
def test_the_preload_seals_the_plain_records_before_its_sync(
    preload: _Preload, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And the leader forked from it does not rewrite them again.

    Mutation: rewriting after the sync leaves the sync reading plain records.
    """
    scope = _scope("plain", _auth("userpass", _secret()), url_password=_secret())
    preload.store_plain(scope)
    monkeypatch.setattr(opal_server_config, "SCOPES_SECRETS_KEY", _key("k1"))

    with capture_records() as logs:
        task_module.ScopesPolicyWatcherTask.preload_scopes()
        preload.leader_start()

    [at_sync] = preload.synced
    assert _envelope(at_sync["plain"])["kid"] == "k1"
    rewrote = [m for m in _messages(logs.deployed, "INFO") if m.startswith(_REWROTE)]
    assert len(rewrote) == 1, rewrote


@requires_redis
@pytest.mark.usefixtures("first_start")
def test_with_no_key_the_start_rewrites_nothing_and_warns_once(preload: _Preload) -> None:
    """The preload warns, and the leader forked from it does not again.

    Mutation: a warning in each start step logs it twice.
    """
    scope = _scope("a", _auth("userpass", _secret()))
    preload.store_plain(scope)

    with capture_records() as logs:
        task_module.ScopesPolicyWatcherTask.preload_scopes()
        preload.leader_start()

    assert preload.stored() == {"a": scope.model_dump_json().encode()}
    warnings = [m for m in _messages(logs.deployed, "WARNING") if _NO_KEY_WARNING in m]
    assert len(warnings) == 1, warnings
    assert not [m for m in _messages(logs.emitted, "INFO") if m.startswith(_REWROTE)]
