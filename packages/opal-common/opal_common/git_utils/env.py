import os
import shlex
from pathlib import Path
from typing import List, Optional

from opal_common.config import opal_common_config

SSH_PREFIX = "ssh://"
GIT_SSH_USER_PREFIX = "git@"
# The known hosts of every user of the machine, which ssh reads by default.
_SYSTEM_KNOWN_HOSTS = "/etc/ssh/ssh_known_hosts"
# The server's own record of the hosts it trusted on first use, beside the
# key file (GIT_SSH_KEY_FILE).
_KNOWN_HOSTS_RECORD = "opal_known_hosts"


def save_ssh_key_to_pem_file(key: str) -> Path:
    """Write ``key`` (newlines given as ``_``) to GIT_SSH_KEY_FILE.

    The file is made readable by its owner only before any of the key is
    written, and an existing file is closed to others first.
    """
    key = key.replace("_", "\n")
    if not key.endswith("\n"):
        key = key + "\n"  # pem file must end with newline
    key_path = os.path.expanduser(opal_common_config.GIT_SSH_KEY_FILE)
    parent_directory = os.path.dirname(key_path)
    if not os.path.exists(parent_directory):
        os.makedirs(parent_directory, mode=0o700, exist_ok=True)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            fd = -1
            f.write(key)
    finally:
        if fd != -1:
            os.close(fd)
    return Path(key_path)


def is_ssh_repo_url(repo_url: str):
    """Return True if the repo url uses SSH authentication.

    (see:
    https://docs.github.com/en/github/authenticating-to-github/connecting-to-github-with-ssh)
    """
    return repo_url.startswith(SSH_PREFIX) or repo_url.startswith(GIT_SSH_USER_PREFIX)


def known_hosts_record() -> Path:
    """Where ssh records the host keys of the policy repository trusted on
    first use: a file beside GIT_SSH_KEY_FILE."""
    key_path = os.path.abspath(os.path.expanduser(opal_common_config.GIT_SSH_KEY_FILE))
    return Path(key_path).parent / _KNOWN_HOSTS_RECORD


def _ssh_path_problem(path: str) -> str:
    """What keeps ssh from reading ``path`` as one known_hosts file, or "": it
    reads whitespace as a list of files, expands % and $, and takes quotes and
    backslashes as quoting."""
    if any(c.isspace() for c in path):
        return "holds whitespace, which ssh would read as more than one file"
    if "%" in path or "$" in path:
        return "holds % or $, which ssh would expand"
    if any(c in path for c in "'\"\\"):
        return "holds a quote or a backslash, which ssh would read as quoting"
    return ""


def _host_key_options() -> List[str]:
    """Ssh's host-key options for the policy repository.

    With GIT_SSH_KNOWN_HOSTS set, only the hosts and keys in that file are
    taken (StrictHostKeyChecking=yes), and nothing is recorded. Otherwise
    host keys are trusted on first use: ssh checks a host against the
    known_hosts files the server's user and the machine already have (read
    as global files, which ssh never writes) and the server's record
    (known_hosts_record), records a host none of them names
    (StrictHostKeyChecking=accept-new), and refuses one whose key is not
    the one they have.

    Raises:
        ValueError: GIT_SSH_KNOWN_HOSTS names no readable file, or a path
            ssh would misread.
    """
    strict = opal_common_config.GIT_SSH_KNOWN_HOSTS
    if strict:
        path = os.path.abspath(os.path.expanduser(strict))
        problem = _ssh_path_problem(path)
        if problem:
            raise ValueError(f"GIT_SSH_KNOWN_HOSTS={path!r}: the path {problem}")
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            raise ValueError(f"GIT_SSH_KNOWN_HOSTS={path!r}: no readable file there")
        return [
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={path}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "UpdateHostKeys=no",
        ]
    record = str(known_hosts_record())
    problem = _ssh_path_problem(record)
    if problem:
        raise ValueError(
            f"GIT_SSH_KEY_FILE={opal_common_config.GIT_SSH_KEY_FILE!r}: the SSH host "
            f"keys are recorded in {record!r}, beside it, whose path {problem}; "
            "use another GIT_SSH_KEY_FILE, or set GIT_SSH_KNOWN_HOSTS"
        )
    trusted = [
        path
        for path in (
            os.path.expanduser("~/.ssh/known_hosts"),
            _SYSTEM_KNOWN_HOSTS,
        )
        if path != record
        and not _ssh_path_problem(path)
        and os.path.isfile(path)
        and os.access(path, os.R_OK)
    ]
    return [
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={record}",
        "-o",
        f"GlobalKnownHostsFile={' '.join(trusted) or '/dev/null'}",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "CheckHostIP=no",
    ]


def validate_git_ssh_settings(url: str, ssh_key: Optional[str]) -> None:
    """Check, at start, that ssh can use the host-key settings of the policy
    repository at ``url``: GIT_SSH_KNOWN_HOSTS, or the record beside
    GIT_SSH_KEY_FILE. Nothing to check for a URL that is not SSH, or with no
    key.

    Raises:
        ValueError: it cannot, naming the setting (see _host_key_options).
    """
    if is_ssh_repo_url(url or "") and ssh_key is not None:
        _host_key_options()


def provide_git_ssh_environment(url: str, ssh_key: str):
    """Provides git SSH configuration via GIT_SSH_COMMAND.

    the git ssh config will be provided only if the following conditions are met:
    - the repo url is a git ssh url
    - an ssh private key is provided in Repo Cloner __init__

    Raises:
        ValueError: the known_hosts files cannot be used (see _host_key_options).
    """
    if not is_ssh_repo_url(url) or ssh_key is None:
        return {}  # no ssh config
    host_key_options = _host_key_options()
    git_ssh_identity_file = save_ssh_key_to_pem_file(ssh_key)
    ssh = [
        "ssh",
        *host_key_options,
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        str(git_ssh_identity_file),
    ]
    env = {"GIT_SSH_COMMAND": shlex.join(ssh)}
    # This function only runs for SSH clones (non-SSH urls early-return above),
    # so the value of gating GIT_TRACE / GIT_CURL_VERBOSE here is reducing the
    # verbose SSH protocol noise / host disclosure git dumps to stderr (which
    # OPAL captures into its logs) - not closing an HTTP Authorization-header
    # leak, since SSH uses key auth, not HTTP headers. (HTTPS clones, where
    # GIT_CURL_VERBOSE would dump Authorization headers, never enter this path;
    # that would have to be handled where the HTTPS clone env is built.)
    # Only enable verbose tracing when diagnosis logging is explicitly turned on.
    if opal_common_config.LOG_DIAGNOSE:
        env["GIT_TRACE"] = "1"
        env["GIT_CURL_VERBOSE"] = "1"
    return env
