"""Stand-ins for what the scope routes, the scopes service and the purge channel
are built from: the authenticator, the pub/sub endpoint and the scope
repository, and the git scopes stored in it.

A test module that needs a fake with a behaviour of its own (a repository that
fails, one that counts its reads) defines it next to its tests.
"""

import asyncio
from typing import Any

from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server.scopes.scope_repository import ScopeNotFoundError

# --- authenticators -----------------------------------------------------------


class DisabledAuthenticator:
    """Mimics a JWTAuthenticator whose verifier is disabled (no public key)."""

    enabled = False

    def __call__(self):
        return {}


class FixedClaimsAuthenticator:
    """A JWTAuthenticator's answer for every request: these claims, or, with
    None, authentication off (no public key), where every caller has empty
    claims.
    """

    def __init__(self, claims: dict[str, Any] | None) -> None:
        self.enabled = claims is not None
        self._claims = claims or {}

    def __call__(self) -> dict[str, Any]:
        return dict(self._claims)


# --- pub/sub endpoints --------------------------------------------------------


class NullPubSub:
    """Takes every publish and keeps nothing of it."""

    async def publish(self, topics, data=None) -> None:
        pass


class RecordingPubSub:
    """Records each publish in ``published``, with the topics as they were
    passed.
    """

    def __init__(self) -> None:
        self.published = []

    async def publish(self, topics, data=None) -> None:
        self.published.append((topics, data))


class TopicListPubSub:
    """Records each publish in ``published``, with the topics as a list."""

    def __init__(self) -> None:
        self.published = []

    async def publish(self, topics, data=None) -> None:
        self.published.append((list(topics), data))


# --- scope repositories -------------------------------------------------------


class ScopeStore:
    """The scopes it was made with, by id, in ``scopes``."""

    def __init__(self, scopes) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self):
        return list(self.scopes.values())


class ReadOnlyScopeStore:
    """The scopes it was made with, which a test sees only through ``get`` and
    ``all``.
    """

    def __init__(self, scopes) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self):
        return list(self._scopes.values())


class YieldingScopeStore:
    """The scopes it was made with; every read lets the other tasks run first,
    as a read from Redis does.
    """

    def __init__(self, scopes) -> None:
        self._scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        await asyncio.sleep(0)
        if scope_id not in self._scopes:
            raise ScopeNotFoundError(scope_id)
        return self._scopes[scope_id]

    async def all(self):
        await asyncio.sleep(0)
        return list(self._scopes.values())


class WritableScopeStore:
    """The scopes it was made with and the ones put since, by id, in
    ``scopes``.
    """

    def __init__(self, scopes=()) -> None:
        self.scopes = {s.scope_id: s for s in scopes}

    async def get(self, scope_id):
        if scope_id not in self.scopes:
            raise ScopeNotFoundError(scope_id)
        return self.scopes[scope_id]

    async def all(self):
        return list(self.scopes.values())

    async def put(self, scope) -> None:
        self.scopes[scope.scope_id] = scope


class EmptyScopeStore:
    """No scope at first; the ones put since, by id, in ``stored``."""

    def __init__(self) -> None:
        self.stored = {}

    async def get(self, scope_id):
        if scope_id not in self.stored:
            raise ScopeNotFoundError(scope_id)
        return self.stored[scope_id]

    async def put(self, scope) -> None:
        self.stored[scope.scope_id] = scope

    async def all(self):
        return list(self.stored.values())


# --- scopes -------------------------------------------------------------------


def git_scope(scope_id, url, branch="main"):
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


def live_scope(scope_id="live", url="https://git/live.git", branch="main"):
    """A scope on a git source without credentials, for a test that does not
    care which one.
    """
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
