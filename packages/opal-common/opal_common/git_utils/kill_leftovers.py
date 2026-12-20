"""What a git that was killed leaves in a clone, and its removal."""

import math
import os
import re
from pathlib import Path

from opal_common.logger import logger

# Left in a clone's .git by a git killed while it updated refs, the index or the
# clone's config (a repack's git config), or while gc --auto ran. git removes its
# own on SIGTERM, not on SIGKILL. The locks of refs and of their reflogs are found
# under refs/ and logs/.
# packed-refs.new is the packed-refs git writes (O_EXCL) while it holds
# packed-refs.lock: left behind, it fails every later rewrite of packed-refs,
# the ref deletions of a pruning fetch included.
# commit-graph.lock fails every later gc. gc.pid keeps each from starting for 12
# hours when it names another host, as that of a container that is gone.
_GIT_DIR_LOCKS = (
    "HEAD.lock",
    "ORIG_HEAD.lock",
    "packed-refs.lock",
    "packed-refs.new",
    "FETCH_HEAD.lock",
    "shallow.lock",
    "index.lock",
    "config.lock",
    "gc.pid",
    "gc.pid.lock",
    "objects/info/commit-graph.lock",
)
# git's temporary names in objects/pack. A fetch or a pack-objects that a signal
# ended, or that failed, leaves its in-progress tmp_pack_XXXXXX (also
# tmp_idx_/tmp_rev_/...; measured on git 2.39, the image's, and 2.54). A repack,
# gc's included, stages the finished pack as .tmp-<pid>-pack-<hash>.* before it
# renames it into place, and no later git removes one that stays.
PACK_TEMP_PREFIXES = ("tmp_", ".tmp-")
# What git's dumb HTTP transport downloads into: a loose object's directory
# (objects/00 to ff), where each object is written to <name>.temp (resumed,
# by a later download, from <name>.prev), a pack's <name>.temp in
# objects/pack, and a pack's index, tmp_pack_<hash>.idx, in objects itself.
# Each is renamed into place only once complete.
_LOOSE_OBJECTS_DIR_RE = re.compile(r"\A[0-9a-f]{2}\Z")
_DOWNLOAD_TEMP_SUFFIXES = (".temp", ".prev")
# A .keep that index-pack writes beside a fetched pack while fetch updates the
# refs, so that no gc deletes it meanwhile: "fetch-pack <pid> on <host>".
_FETCH_KEEP_RE = re.compile(r"\Afetch-pack [0-9]+ on .*\Z")

# sh reports a death by signal N as 128 plus N.
_SH_SIGNAL_BASE = 128
# The highest signal number sh reports as 128 plus it; Linux's go to 64.
_MAX_SIGNAL = 64


def killed_by_signal(status: int | None) -> bool:
    """Return whether a git exit ``status`` is a death by a signal.

    Whether a git exit ``status`` is a death by a signal: no status at all
    (git's sh was killed first), a negative one (a Popen's for a signal), or
    sh's 128 plus the signal.

    Not git's own 255, which some of its fatal paths exit with (a
    config.lock it cannot take): what it left is its own to clean up,
    and the locks it found held may be live.
    """
    if status is None or status < 0:
        return True
    return _SH_SIGNAL_BASE < status <= _SH_SIGNAL_BASE + _MAX_SIGNAL


def remove_kill_leftovers(repo_path: Path, made_since: float | None = None) -> bool:
    """Remove what a git op killed by a signal can leave in a clone.

    Remove what a git fetch, a git gc, or a repack's git config or git
    pack-refs, killed by a signal can leave in a clone; whether all of it is
    gone (False: some of it could not be listed or removed, each logged).

    With ``made_since`` (a ``time.time()``: when the killed git's step
    started), a lock file or packed-refs.new is removed only when it was last
    written at that second or later, as the step's own would be; an older one
    is not the step's, and is left, logged at INFO. Seconds, not finer, since a
    filesystem may keep no more.

    Run only by the holder of the clone's lock, with no other op's process
    left, and only inside this clone's git dir: the lock files of the refs
    it was updating and of their reflogs, of packed-refs, FETCH_HEAD, shallow,
    the index, the config and the commit graph, the packed-refs.new it was
    writing under packed-refs.lock, gc's pid file, and what a fetch had not
    finished downloading, or a repack writing (partial_downloads; another
    repack, which also holds the clone's lock, cannot be writing any of it).
    A stale lock or packed-refs.new fails every later fetch that has to write
    them, a pack with a ``.keep`` is never merged by a repack, and a partial
    pack takes the disk for good. Never raises.

    Such a ``.keep`` names the pid and host of its fetch, and is removed
    whatever they are: only a git command-line fetch writes one, and that
    fetch holds the clone's lock, which needs a filesystem where flock
    works, for as long as any of its processes lives. A pid can be handed
    out again (a container restart in the same pod keeps the host name),
    and a host name can be another pod's (a volume of clones mounted by a
    new one), so neither says whether the fetch is alive; the lock does.
    """
    git_dir = repo_path / ".git"
    ref_locks, complete = _lock_files(git_dir / "refs", git_dir / "logs")
    doomed = [git_dir / name for name in _GIT_DIR_LOCKS] + ref_locks
    if made_since is not None:
        doomed = [lock for lock in doomed if _made_since(lock, made_since)]
    downloads, listed = partial_downloads(git_dir / "objects")
    doomed += downloads
    complete = complete and listed
    for path in doomed:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning(
                "Could not remove {path}, left by a git op that was killed: "
                "later fetches of this clone fail while it is there: {err!r}",
                path=path,
                err=e,
            )
            complete = False
            continue
        logger.info("Removed {path}, left by a git op that was killed", path=path)
    return complete


def file_names(directory: Path) -> list[str] | None:
    """Return the names of the files directly in ``directory``.

    The names of the files directly in ``directory``: none when it is not
    there, None (logged) when it cannot be listed.
    """
    try:
        with os.scandir(directory) as entries:
            return [e.name for e in entries if e.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.warning("Could not list {path}: {err!r}", path=directory, err=e)
        return None


def _loose_object_dirs(objects_dir: Path) -> list[Path] | None:
    """Return the loose objects' directories in ``objects_dir``.

    The loose objects' directories in ``objects_dir`` (00 to ff): none when
    it is not there, None (logged) when it cannot be listed.
    """
    try:
        with os.scandir(objects_dir) as entries:
            return [
                Path(e.path)
                for e in entries
                if _LOOSE_OBJECTS_DIR_RE.match(e.name) and e.is_dir(follow_symlinks=False)
            ]
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.warning("Could not list {path}: {err!r}", path=objects_dir, err=e)
        return None


def partial_downloads(objects_dir: Path) -> tuple[list[Path], bool]:
    """Return what a killed fetch had not finished downloading into ``objects_dir``.

    What a killed fetch had not finished downloading into ``objects_dir``,
    and whether every directory there could be listed.

    A smart fetch's or a repack's partial pack (``pack/tmp_*`` and
    ``pack/.tmp-*``) and the ``.keep`` index-pack writes beside a pack
    until fetch has updated the refs; and
    what git's dumb HTTP transport was downloading: a pack
    (``pack/pack-*.temp``), its index (``tmp_*`` in ``objects_dir``), and a
    loose object (``.temp`` or ``.prev`` in 00 to ff). The loose objects the
    transport completed stay:
    they are whole objects, counted in the clone's size, and a later fetch
    over it does not download them again.
    """
    doomed: list[Path] = []
    complete = True
    pack_dir = objects_dir / "pack"
    names = file_names(pack_dir)
    if names is None:
        names, complete = [], False
    doomed.extend(
        pack_dir / name
        for name in names
        if (
            name.startswith(PACK_TEMP_PREFIXES)
            or name.endswith(_DOWNLOAD_TEMP_SUFFIXES)
            or (
                name.startswith("pack-")
                and name.endswith(".keep")
                and _is_fetch_keep(pack_dir / name)
            )
        )
    )
    names = file_names(objects_dir)
    if names is None:
        names, complete = [], False
    doomed += [objects_dir / n for n in names if n.startswith(PACK_TEMP_PREFIXES)]
    loose_dirs = _loose_object_dirs(objects_dir)
    if loose_dirs is None:
        loose_dirs, complete = [], False
    for directory in loose_dirs:
        names = file_names(directory)
        if names is None:
            complete = False
            continue
        doomed += [directory / n for n in names if n.endswith(_DOWNLOAD_TEMP_SUFFIXES)]
    return doomed, complete


def _made_since(lock: Path, since: float) -> bool:
    """Return whether ``lock`` is there and was last written at ``since`` or later.

    Whether ``lock`` is there and was last written at the second of
    ``since`` (a ``time.time()``) or later. One whose time cannot be read
    counts as made since: the removal then tries it, and says why it
    failed.
    """
    try:
        written = lock.lstat().st_mtime
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if written >= math.floor(since):
        return True
    logger.info(
        "Left {path}: it is older than the git step that was stopped, so another op's",
        path=lock,
    )
    return False


def _lock_files(*directories_to_search: Path) -> tuple[list[Path], bool]:
    """The lock files under these directories, and whether every one there could be listed."""
    locks = []
    complete = True
    directories = [*directories_to_search]
    while directories:
        directory = directories.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
                    elif entry.name.endswith(".lock"):
                        locks.append(Path(entry.path))
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning("Could not list {path}: {err!r}", path=directory, err=e)
            complete = False
    return locks, complete


def _is_fetch_keep(keep: Path) -> bool:
    """Return whether ``keep`` is the ``.keep`` of a fetch.

    Whether ``keep`` is the ``.keep`` of a fetch; not one that cannot be
    read, nor one a person wrote to keep a pack.
    """
    try:
        with keep.open(encoding="utf-8", errors="replace") as f:
            text = f.read(4096).strip()
    except OSError:
        return False
    return _FETCH_KEEP_RE.match(text) is not None
