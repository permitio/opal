import re
from pathlib import Path
from typing import List

from opal_common.paths import PathUtils

POLICY_PREFIX = "policy:"
# Where a scope id ends in a scope's topic: "<scope_id>:policy:..." or
# "<scope_id>:data:...". A lookahead, so overlapping markers are all found.
_SCOPE_TOPIC_MARKERS = re.compile(r"(?=:(?:policy|data):)")


def scope_ids_in(topic: str) -> List[str]:
    """The scope ids ``topic`` may belong to: the text before each ``:policy:``
    and ``:data:`` in it.

    Empty for a topic that belongs to no scope.
    """
    return [topic[: marker.start()] for marker in _SCOPE_TOPIC_MARKERS.finditer(topic)]


def policy_topics(paths: List[Path]) -> List[str]:
    """Prefixes a list of directories with the policy topic prefix."""
    return ["{}{}".format(POLICY_PREFIX, str(path)) for path in paths]


def remove_prefix(topic: str, prefix: str = POLICY_PREFIX):
    """Removes the policy topic prefix to get the path (directory) encoded in
    the topic."""
    if topic.startswith(prefix):
        return topic[len(prefix) :]
    return topic


def pubsub_topics_from_directories(dirs: List[str]) -> List[str]:
    """Converts a list of directories on the policy repository that the client
    wants to subscribe to into a list of topics.

    this method also ensures the client only subscribes to non-
    intersecting directories by dedupping directories that are
    descendents of one another.
    """
    policy_directories = PathUtils.non_intersecting_directories([Path(d) for d in dirs])
    return policy_topics(policy_directories)
