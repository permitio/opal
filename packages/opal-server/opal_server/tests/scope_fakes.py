"""Stand-ins for what the scope routes, the scopes service and the purge channel are built from.

They stand in for the authenticator, the pub/sub endpoint and the scope
repository, and the git scopes stored in it.

A test module that needs a fake with a behaviour of its own (a repository that
fails, one that counts its reads) defines it next to its tests.
"""

import asyncio
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Protocol
from unittest.mock import NonCallableMock

from fastapi_websocket_pubsub import EventBroadcaster
from opal_common.schemas.policy import PolicyUpdateMessage
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.scopes.owed import OwedScopes
from opal_server.scopes.refused import RefusedScopes
from opal_server.scopes.scope_repository import ScopeNotFoundError

# --- authenticators -----------------------------------------------------------


class DisabledAuthenticator:
    """Mimics a JWTAuthenticator whose verifier is disabled (no public key)."""

    enabled = False

    def __call__(self) -> dict[str, Any]:
        return {}


class FixedClaimsAuthenticator:
    """A JWTAuthenticator's answer for every request: these claims, or authentication off.

    With None, authentication is off (no public key), and every caller has
    empty claims.
    """

    def __init__(self, claims: dict[str, Any] | None) -> None:
        self.enabled = claims is not None
        self._claims = claims or {}

    def __call__(self) -> dict[str, Any]:
        return dict(self._claims)


# --- pub/sub endpoints --------------------------------------------------------


class NullPubSub:
    """Takes every publish and keeps nothing of it."""

    async def publish(self, topics: str | list[str], data: object = None) -> None:
        pass


class RecordingPubSub:
    """Records each publish in ``published``, with the topics as they were passed."""

    def __init__(self) -> None:
        self.published: list[tuple[str | list[str], Any]] = []

    async def publish(self, topics: str | list[str], data: object = None) -> None:
        self.published.append((topics, data))

    def notices(self) -> list[PolicyUpdateMessage]:
        """The policy changes clients were told of, without what servers tell each other."""
        return [data for _, data in self.published if isinstance(data, PolicyUpdateMessage)]


class TopicListPubSub:
    """Records each publish in ``published``, with the topics as a list."""

    broadcaster: EventBroadcaster | None = None

    def __init__(self) -> None:
        self.published: list[tuple[list[str], Any]] = []

    async def publish(self, topics: str | list[str], data: object = None) -> None:
        self.published.append((list(topics), data))


# --- the scopes service --------------------------------------------------------


class NothingOwed:
    """The part of a ScopesService that serves what is owed, for a stand-in that owes nothing."""

    owed = OwedScopes()
    refused = RefusedScopes()
    remote_check: object | None = None
    copies: object | None = None

    async def tell_owed_scopes(self) -> None:
        pass

    async def fetch_owed_clones(self) -> None:
        pass

    async def tell_refused_scopes(self) -> None:
        pass


# --- scope repositories -------------------------------------------------------


class _ReadsEveryScope(Protocol):
    async def all(self) -> list[Scope]: ...


class FirstOnAll:
    """``ScopeRepository.first`` for a fake with an ``all``, which it reads.

    For the fakes a purge reads: the check for another scope on the same clone uses ``first``.
    """

    async def first(self: _ReadsEveryScope, matches: Callable[[Scope], bool]) -> Scope | None:
        return next((scope for scope in await self.all() if matches(scope)), None)


class AllOfOnAll:
    """``ScopeRepository.all_of`` for a fake with an ``all``, which it reads.

    For the fakes a poll reads: a pass over the scopes with ``poll_updates`` alone uses ``all_of``.
    """

    async def all_of(self: _ReadsEveryScope, scope_ids: Sequence[str]) -> list[Scope]:
        return [scope for scope in await self.all() if scope.scope_id in scope_ids]


class _StoresScopes(Protocol):
    async def put(self, scope: Scope) -> None: ...


class PutNewOnPut:
    """``ScopeRepository.put_new`` for a fake with a ``put``, where nobody else writes.

    For the fakes a PUT of a scope that is not stored yet reaches.
    """

    async def put_new(self: _StoresScopes, scope: Scope) -> bool:
        await self.put(scope)
        return True


class ScopeStore:
    """The scopes it was made with, by id, in ``scopes``."""

    def __init__(self, scopes: Iterable[Scope]) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self.scopes.values())


class ReadOnlyScopeStore(AllOfOnAll):
    """The scopes it was made with, which a test sees only through its reads."""

    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self) -> list[Scope]:
        return list(self._scopes.values())


class YieldingScopeStore(AllOfOnAll):
    """The scopes it was made with; every read lets the other tasks run first.

    Every read lets the other tasks run first, as a read from Redis does.
    """

    def __init__(self, scopes: Iterable[Scope]) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        await asyncio.sleep(0)
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self) -> list[Scope]:
        await asyncio.sleep(0)
        return list(self._scopes.values())


class WritableScopeStore(AllOfOnAll, PutNewOnPut):
    """The scopes it was made with and the ones put since, by id, in ``scopes``."""

    def __init__(self, scopes: Iterable[Scope] = ()) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def get_many(self, scope_ids: Sequence[str]) -> dict[str, Scope]:
        return {s: self.scopes[s] for s in scope_ids if s in self.scopes}

    async def all(self) -> list[Scope]:
        return list(self.scopes.values())

    async def put(self, scope: Scope) -> None:
        self.scopes[scope.scope_id] = scope


class EmptyScopeStore(PutNewOnPut):
    """No scope at first; the ones put since, by id, in ``stored``."""

    def __init__(self) -> None:
        self.stored: dict[str, Scope] = {}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.stored:
            raise ScopeNotFoundError(scope_id)
        return self.stored[scope_id]

    async def put(self, scope: Scope) -> None:
        self.stored[scope.scope_id] = scope

    async def all(self) -> list[Scope]:
        return list(self.stored.values())


# --- scopes -------------------------------------------------------------------


def git_scope(scope_id: str, url: str, branch: str = "main") -> Scope:
    """A scope on a git source without credentials."""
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


def live_scope(
    scope_id: str = "live", url: str = "https://git/live.git", branch: str = "main"
) -> Scope:
    """A scope on a git source without credentials, for a test that does not care which one."""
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


# A ScopesService for routes a test never reaches it through: any use of it raises
# AttributeError.
UNUSED_SCOPES_SERVICE = NonCallableMock(spec_set=[])

# A PubSubEndpoint for code a test never reaches it through: any use of it raises
# AttributeError.
UNUSED_PUBSUB_ENDPOINT = NonCallableMock(spec_set=[])

# The PubSubEndpoint of a scopes router whose routes the test calls publish nothing it looks at:
# any use of it raises AttributeError, which a policy request that asks for a fetch logs.
NO_PUBSUB_ENDPOINT = NonCallableMock(spec_set=[])
