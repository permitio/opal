from functools import partial
from typing import TYPE_CHECKING

from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification
from git import Repo
from opal_common.async_utils import run_sync
from opal_common.git_utils.commit_viewer import (
    CommitViewer,
    FileFilter,
    VersionedFile,
    find_ignore_match,
    has_extension,
)
from opal_common.git_utils.diff_viewer import DiffViewer
from opal_common.logger import logger
from opal_common.paths import PathUtils
from opal_common.schemas.policy import (
    PolicyUpdateMessage,
    PolicyUpdateMessageNotification,
)
from opal_common.topics.utils import policy_topics
from opal_server.config import opal_server_config
from opal_server.pubsub_resilience import (
    POSTGRES_NOTIFY_MAX_BYTES,
    backbone_is_postgres,
)

if TYPE_CHECKING:
    import os
    from pathlib import Path

    from git.objects import Commit
    from opal_common.topics.publisher import TopicPublisher


def create_update_all_directories_in_repo(
    old_commit: Commit,
    new_commit: Commit,
    file_extensions: list[str] | None = None,
    bundle_ignore: list[str] | None = None,
    predicate: FileFilter | None = None,
    source_id: str | None = None,
) -> PolicyUpdateMessageNotification:
    """Create the notification of every relevant directory in the tracked repo.

    Publishing it prompts the client to ask for *all* contents of these
    directories (and not just diffs).

    Blocking: it walks the commit's whole tree through git processes.

    Args:
        old_commit: The commit the clients have.
        new_commit: The commit whose tree is walked.
        file_extensions: The extensions of the policy files, None for every file.
        bundle_ignore: Glob paths of the files to leave out.
        predicate: Picks the files instead of ``file_extensions`` and ``bundle_ignore``.

    Returns:
        The notification of the directories' policy topics.
    """
    with CommitViewer(new_commit) as viewer:
        file_filter: FileFilter
        if predicate is None:
            _has_extension = partial(has_extension, extensions=file_extensions)
            _find_ignore_match = partial(find_ignore_match, bundle_ignore=bundle_ignore)

            def file_filter(f: VersionedFile) -> bool:
                return _has_extension(f) and _find_ignore_match(f.path) is None

        else:
            file_filter = predicate
        all_paths = [p.path for p in list(viewer.files(file_filter))]
        directories = PathUtils.intermediate_directories(all_paths)
        logger.info(
            "Publishing policy update, directories: {directories}",
            directories=[str(d) for d in directories],
        )
        topics = policy_topics(directories, source_id=source_id)
        message = PolicyUpdateMessage(
            old_policy_hash=old_commit.hexsha,
            new_policy_hash=new_commit.hexsha,
            changed_directories=[str(path) for path in directories],
            source_id=source_id,
        )

        return PolicyUpdateMessageNotification(topics=topics, update=message)


def create_policy_update(
    old_commit: Commit,
    new_commit: Commit,
    file_extensions: list[str] | None = None,
    bundle_ignore: list[str] | None = None,
    predicate: FileFilter | None = None,
    source_id: str | None = None,
) -> PolicyUpdateMessageNotification | None:
    """Return the notification of what changed between two commits.

    Blocking: it diffs them (or walks the tree, for one commit) through git
    processes.

    Args:
        old_commit: The commit the clients have.
        new_commit: The commit they move to.
        file_extensions: The extensions of the policy files, None or empty for every file.
        bundle_ignore: Glob paths of the files to leave out.
        predicate: Picks the files, when both commits are the same.

    Returns:
        The notification, or None when no tracked file changed.
    """
    if new_commit == old_commit:
        return create_update_all_directories_in_repo(
            old_commit,
            new_commit,
            file_extensions=file_extensions,
            bundle_ignore=bundle_ignore,
            predicate=predicate,
            source_id=source_id,
        )

    with DiffViewer(old_commit, new_commit) as viewer:

        def is_path_affected(path: Path) -> bool:
            if file_extensions is None or len(file_extensions) == 0:
                return True
            if path.suffix not in file_extensions:
                return False
            return find_ignore_match(path, bundle_ignore) is None

        all_paths = list(viewer.affected_paths(is_path_affected))
        if not all_paths:
            logger.warning(
                "new commits detected but no tracked files were affected: "
                "'{old_commit.hexsha}' -> '{new_commit.hexsha}'",
                old_commit=old_commit,
                new_commit=new_commit,
            )
            return None
        directories = PathUtils.intermediate_directories(all_paths)
        logger.debug(
            "Generating policy update notification, directories: {directories}",
            directories=[str(d) for d in directories],
        )
        topics = policy_topics(directories, source_id=source_id)
        message = PolicyUpdateMessage(
            old_policy_hash=old_commit.hexsha,
            new_policy_hash=new_commit.hexsha,
            changed_directories=[str(path) for path in directories],
            source_id=source_id,
        )

        return PolicyUpdateMessageNotification(topics=topics, update=message)


def _broadcast_bytes(topic: str, update: PolicyUpdateMessage) -> int:
    """Return how many bytes the broadcast of ``update`` on ``topic`` takes.

    The size is that of the broadcast the broadcaster sends to the backbone
    (with a notifier id of its own).
    """
    note = BroadcastNotification(notifier_id="0" * 32, topics=[topic], data=update.model_dump())
    return len(note.model_dump_json().encode())


def publications_of(
    notification: PolicyUpdateMessageNotification, topic_prefix: str = ""
) -> list[PolicyUpdateMessageNotification]:
    """Return what to publish for ``notification``.

    That is itself, each of its topics with every changed directory, unless
    the backbone is Postgres and its NOTIFY would refuse those broadcasts. Then
    one notification per topic, with that topic's directory only, so that the
    broadcasts reach the other workers.

    An opal-client from 0.10.0 on fetches every directory it subscribes to at
    each policy update, so it loads the same policy either way. One before
    0.10.0 fetches the changed directories it subscribes to: subscribed to one
    directory, or to a directory and directories under it, it also loads the
    same policy, but subscribed to several sibling directories it gets each in
    an update of its own and may load the changes of the first alone.
    ``topic_prefix`` is what the publisher puts before each topic
    (``<scope_id>:`` for a scope's), as the broadcasts carry it.

    Args:
        notification: The policy update to publish.
        topic_prefix: What the publisher puts before each topic.

    Returns:
        The notifications to publish.
    """
    if not notification.topics or not backbone_is_postgres(opal_server_config.BROADCAST_URI):
        return [notification]
    update = notification.update
    longest_topic = max(notification.topics, key=len)
    size = _broadcast_bytes(topic_prefix + longest_topic, update)
    if size < POSTGRES_NOTIFY_MAX_BYTES:
        return [notification]
    logger.warning(
        "A policy update of {count} directories would broadcast {size} bytes on a "
        "topic, too big for Postgres's NOTIFY (it takes less than {limit}): each "
        "policy topic is published with its own directory only. An opal-client "
        "before 0.10.0 subscribed to several of them (OPAL_POLICY_SUBSCRIPTION_DIRS) "
        "gets each in an update of its own and may load the changes of only the "
        "first: upgrade it, or subscribe it to one directory that holds them all.",
        count=len(update.changed_directories),
        size=size,
        limit=POSTGRES_NOTIFY_MAX_BYTES,
    )
    return [
        PolicyUpdateMessageNotification(
            topics=[topic],
            update=PolicyUpdateMessage(
                old_policy_hash=update.old_policy_hash,
                new_policy_hash=update.new_policy_hash,
                changed_directories=[directory],
                source_id=update.source_id,
            ),
        )
        for topic, directory in zip(
            notification.topics, update.changed_directories, strict=True
        )
    ]


def _policy_update_in_a_repo_of_its_own(
    git_dir: str | os.PathLike[str],
    old_sha: str,
    new_sha: str,
    file_extensions: list[str] | None,
    bundle_ignore: list[str] | None,
    source_id: str | None = None,
) -> PolicyUpdateMessageNotification | None:
    """Run create_policy_update on a Repo opened for this call alone.

    The Repo is closed once the notification is built.
    """
    with Repo(git_dir) as repo:
        return create_policy_update(
            repo.commit(old_sha),
            repo.commit(new_sha),
            file_extensions,
            bundle_ignore,
            source_id=source_id,
        )


async def publish_changed_directories(
    old_commit: Commit,
    new_commit: Commit,
    publisher: TopicPublisher,
    file_extensions: list[str] | None = None,
    bundle_ignore: list[str] | None = None,
    source_id: str | None = None,
) -> None:
    """Publish the policy topics of the directories that changed between two commits.

    Publishing prompts the client to ask for *all* contents of these
    directories (and not just diffs).

    Args:
        old_commit: The commit the clients have.
        new_commit: The commit they move to.
        publisher: Publishes the notification.
        file_extensions: The extensions of the policy files, None or empty for every file.
        bundle_ignore: Glob paths of the files to leave out.
        source_id: The API bundle source whose policy changed, if any.
    """
    # On a thread: it diffs the commits (or walks the tree) through git
    # processes for as long as the diff or the tree is large. On a Repo of its
    # own: a Repo (and its git cat-file processes) is for one thread at a time,
    # and the watcher's is its pulls'.
    notification = await run_sync(
        _policy_update_in_a_repo_of_its_own,
        new_commit.repo.git_dir,
        old_commit.hexsha,
        new_commit.hexsha,
        file_extensions,
        bundle_ignore,
        source_id,
    )

    if notification:
        async with publisher:
            for publication in publications_of(notification):
                await publisher.publish(
                    topics=publication.topics, data=publication.update.model_dump()
                )
