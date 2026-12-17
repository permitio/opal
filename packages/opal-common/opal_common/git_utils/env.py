import os
import shlex
from pathlib import Path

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
    # os.path, not pathlib: Path.expanduser raises where there is no home
    # directory, and Path reads the "" dirname of a bare file name as ".".
    key_path = os.path.expanduser(opal_common_config.GIT_SSH_KEY_FILE)  # noqa: PTH111  # see above
    parent_directory = os.path.dirname(key_path)  # noqa: PTH120  # see above
    if not os.path.exists(parent_directory):  # noqa: PTH110  # see above
        os.makedirs(parent_directory, mode=0o700, exist_ok=True)  # noqa: PTH103  # see above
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


def is_ssh_repo_url(repo_url: str) -> bool:
    """Return True if the repo url uses SSH authentication.

    (see:
    https://docs.github.com/en/github/authenticating-to-github/connecting-to-github-with-ssh)
    """
    return repo_url.startswith((SSH_PREFIX, GIT_SSH_USER_PREFIX))


def known_hosts_record() -> Path:
    """Where ssh records the host keys of the policy repository trusted on first use.

    That is a file beside GIT_SSH_KEY_FILE.
    """
    # Path.expanduser raises where there is no home directory; os.path leaves the ~.
    # os.path.abspath does not resolve symlinks, as Path.resolve would.
    key_path = os.path.abspath(  # noqa: PTH100  # see above
        os.path.expanduser(opal_common_config.GIT_SSH_KEY_FILE)  # noqa: PTH111  # see above
    )
    return Path(key_path).parent / _KNOWN_HOSTS_RECORD


def _ssh_path_problem(path: str) -> str:
    """What keeps ssh from reading ``path`` as one known_hosts file, or "".

    ssh reads whitespace as a list of files, expands % and $, and takes quotes
    and backslashes as quoting.
    """
    if any(c.isspace() for c in path):
        return "holds whitespace, which ssh would read as more than one file"
    if "%" in path or "$" in path:
        return "holds % or $, which ssh would expand"
    if any(c in path for c in "'\"\\"):
        return "holds a quote or a backslash, which ssh would read as quoting"
    return ""


def _host_key_options() -> list[str]:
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
        # Path.expanduser raises where there is no home directory; os.path leaves the ~.
        # os.path.abspath does not resolve symlinks, as Path.resolve would.
        path = os.path.abspath(os.path.expanduser(strict))  # noqa: PTH100, PTH111  # see above
        problem = _ssh_path_problem(path)
        if problem:
            msg = f"GIT_SSH_KNOWN_HOSTS={path!r}: the path {problem}"
            raise ValueError(msg)
        if not Path(path).is_file() or not os.access(path, os.R_OK):
            msg = f"GIT_SSH_KNOWN_HOSTS={path!r}: no readable file there"
            raise ValueError(msg)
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
        msg = (
            f"GIT_SSH_KEY_FILE={opal_common_config.GIT_SSH_KEY_FILE!r}: the SSH host "
            f"keys are recorded in {record!r}, beside it, whose path {problem}; "
            "use another GIT_SSH_KEY_FILE, or set GIT_SSH_KNOWN_HOSTS"
        )
        raise ValueError(msg)
    trusted = [
        path
        for path in (
            # Path.expanduser raises where there is no home directory.
            os.path.expanduser("~/.ssh/known_hosts"),  # noqa: PTH111  # see above
            _SYSTEM_KNOWN_HOSTS,
        )
        if path != record
        and not _ssh_path_problem(path)
        and Path(path).is_file()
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


def _refuse_to_replace_the_environment_s_ssh() -> None:
    """Refuse when the environment names the ssh git runs (GIT_SSH_COMMAND, or GIT_SSH).

    A GIT_SSH_COMMAND that carries GIT_SSH_KNOWN_HOSTS would replace it, and
    the identity or options it gives ssh with it.

    Raises:
        ValueError: it does, naming it.
    """
    for name in ("GIT_SSH_COMMAND", "GIT_SSH"):
        if os.environ.get(name, ""):
            msg = (
                f"OPAL_GIT_SSH_KNOWN_HOSTS is set and OPAL_POLICY_REPO_SSH_KEY is "
                f"not, and the environment sets {name}, which the host-key options "
                f"would replace: give the key in OPAL_POLICY_REPO_SSH_KEY, or have "
                f"{name} give ssh the known_hosts file itself and unset "
                "OPAL_GIT_SSH_KNOWN_HOSTS"
            )
            raise ValueError(msg)


def _checked_host_key_options(url: str, ssh_key: str | None) -> list[str] | None:
    """Ssh's host-key options for the policy repository at ``url``, checked.

    See _host_key_options; None when ssh gets no options from the server.

    It gets none for a URL that is not SSH, and for one with neither a key
    nor GIT_SSH_KNOWN_HOSTS: ssh's own configuration then checks the host,
    by default against ~/.ssh/known_hosts and /etc/ssh/ssh_known_hosts,
    refusing a host they do not name (it cannot ask). That is stricter than
    trust on first use, and it keeps an operator's GIT_SSH_COMMAND,
    core.sshCommand or ~/.ssh/config in force. With GIT_SSH_KNOWN_HOSTS and
    no key, ssh finds its identities itself (~/.ssh, an agent).

    Raises:
        ValueError: ssh cannot use the settings, naming the setting.
    """
    if not is_ssh_repo_url(url):
        return None
    if ssh_key is None and not opal_common_config.GIT_SSH_KNOWN_HOSTS:
        return None
    host_key_options = _host_key_options()
    if ssh_key is None:
        _refuse_to_replace_the_environment_s_ssh()
    return host_key_options


def validate_git_ssh_settings(url: str, ssh_key: str | None) -> None:
    """Check, at start, that ssh can use the host-key settings of the policy repository.

    That of the repository at ``url``: GIT_SSH_KNOWN_HOSTS, or the record
    beside GIT_SSH_KEY_FILE (with a key). Nothing to check for a URL that is
    not SSH, or with neither a key nor GIT_SSH_KNOWN_HOSTS.

    Raises:
        ValueError: it cannot, naming the setting (see
            _checked_host_key_options).
    """
    _checked_host_key_options(url or "", ssh_key)


def provide_git_ssh_environment(url: str, ssh_key: str | None) -> dict[str, str]:
    """Provides git SSH configuration via GIT_SSH_COMMAND, for an SSH url.

    With a key, ssh gets the host-key options and that key alone as its
    identity. Without one, it gets the host-key options of
    GIT_SSH_KNOWN_HOSTS when that is set, and nothing otherwise (see
    _checked_host_key_options).

    Raises:
        ValueError: the known_hosts files cannot be used (see
            _checked_host_key_options).
    """
    host_key_options = _checked_host_key_options(url, ssh_key)
    if host_key_options is None:
        return {}  # no ssh config
    ssh = ["ssh", *host_key_options]
    if ssh_key is not None:
        git_ssh_identity_file = save_ssh_key_to_pem_file(ssh_key)
        ssh += ["-o", "IdentitiesOnly=yes", "-i", str(git_ssh_identity_file)]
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
