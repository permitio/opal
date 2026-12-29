import re
from collections.abc import Iterable  # noqa: TC003  # inspect.signature evaluates annotations
from pathlib import Path

from opal_common.paths import PathUtils

POLICY_PREFIX = "policy:"
# Where a scope id ends in a scope's topic: "<scope_id>:policy:..." or
# "<scope_id>:data:...". A lookahead, so overlapping markers are all found.
_SCOPE_TOPIC_MARKERS = re.compile(r"(?=:(?:policy|data):)")


def scope_ids_in(topic: str) -> list[str]:
    """The scope ids ``topic`` may belong to.

    That is, the text before each ``:policy:`` and ``:data:`` in it.

    Empty for a topic that belongs to no scope.
    """
    return [topic[: marker.start()] for marker in _SCOPE_TOPIC_MARKERS.finditer(topic)]


def policy_topics(paths: Iterable[Path], source_id: str | None = None) -> list[str]:
    """Prefixes a list of directories with the policy topic prefix."""
    source_prefix = f"{source_id}:" if source_id else ""
    return [f"{POLICY_PREFIX}{source_prefix}{path!s}" for path in paths]


def remove_prefix(topic: str, prefix: str = POLICY_PREFIX) -> str:
    """Removes the policy topic prefix to get the path (directory) encoded in the topic."""
    if topic.startswith(prefix):
        return topic[len(prefix) :]
    return topic


def pubsub_topics_from_directories(
    dirs: Iterable[str], source_id: str | None = None
) -> list[str]:
    """Converts wanted policy directories into pub/sub topics.

    The directories are those the client wants to subscribe to.

    this method also ensures the client only subscribes to non-
    intersecting directories by dedupping directories that are
    descendents of one another.
    """
    policy_directories = PathUtils.non_intersecting_directories([Path(d) for d in dirs])
    return policy_topics(policy_directories, source_id=source_id)


def pubsub_topics_from_sources(dirs: list[str], source_ids: list[str]) -> list[str]:
    return [
        topic
        for source_id in source_ids
        for topic in pubsub_topics_from_directories(dirs, source_id=source_id)
    ]
