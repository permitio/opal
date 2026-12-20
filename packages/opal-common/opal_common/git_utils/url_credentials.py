"""A user and password in a git remote's http(s) URL, kept out of its clone.

git given ``https://user:token@host/repo.git`` keeps that URL, user and
password included, as the remote URL in the clone's .git/config. git is
given the URL without them instead (remote_url_for_git), and gets them, for
one clone or fetch, from a credential helper set in that op's environment
(GIT_CONFIG_COUNT, git_credential_env), which gives them only to the URL's
own host. The scope clones of opal-server (opal_server.git_cli) get theirs
from the same helper.
"""

import os
from typing import NamedTuple
from urllib.parse import unquote, urlsplit, urlunsplit

_HTTP_SCHEMES = ("http", "https")
# The credential helper, in git's environment config. It answers git's "get"
# with the op's user and password only when git asks for the source's own
# host[:port], over the source's protocol or, for an http source, https (where
# a redirect to https on the same host takes git). A redirect to another host,
# or from https to http, gets nothing. It reads them from variables of git's
# environment, so they are in no helper text, command line or file. Everything
# it runs (test, read, printf) is built into sh.
CREDENTIAL_ENV = (
    "OPAL_GIT_CREDENTIAL_PROTOCOL",
    "OPAL_GIT_CREDENTIAL_HOST",
    "OPAL_GIT_CREDENTIAL_USERNAME",
    "OPAL_GIT_CREDENTIAL_PASSWORD",
)
CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || return 0; p=; h=; '
    'while IFS= read -r l; do case "$l" in '
    "protocol=*) p=${l#protocol=};; host=*) h=${l#host=};; '') break;; "
    "esac; done; "
    'if test "$h" = "$OPAL_GIT_CREDENTIAL_HOST" && { '
    'test "$p" = "$OPAL_GIT_CREDENTIAL_PROTOCOL" || '
    'test "$p/$OPAL_GIT_CREDENTIAL_PROTOCOL" = https/http; }; then '
    "printf 'username=%s\\npassword=%s\\n' "
    '"$OPAL_GIT_CREDENTIAL_USERNAME" "$OPAL_GIT_CREDENTIAL_PASSWORD"; '
    "fi; }; f"
)


class UrlCredential(NamedTuple):
    """What CREDENTIAL_HELPER gives git.

    The protocol and host[:port] it answers for, and the user and password it
    answers with.
    """

    protocol: str
    host: str
    username: str
    password: str


def stored_remote_url(url: str) -> str:
    """The URL a clone's remote keeps in its .git/config.

    That is ``url`` without its password, and an http(s) URL without its user
    either, which can be a token.

    An scp-like URL, which holds no password, or one that does not
    parse, as it is.
    """
    scheme, sep, _ = url.partition("://")
    if not sep:
        return url
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        return url
    if parts.username is None and parts.password is None:
        return url
    host = parts.netloc.rpartition("@")[2]
    username = parts.username or ""
    netloc = host if scheme.lower() in _HTTP_SCHEMES or not username else f"{username}@{host}"
    return urlunsplit(parts._replace(netloc=netloc))


def url_credential(url: str) -> UrlCredential | None:
    """The credential CREDENTIAL_HELPER gives git for ``url``.

    For an http(s) URL with a user or a password in it: its protocol,
    host[:port], and its user and password, percent-decoded (an empty
    password for a URL that names a user alone, such as a token as the user).
    None for any other URL: one that names neither, is not http(s) or does
    not parse.
    """
    scheme, sep, _ = url.partition("://")
    if not sep or scheme.lower() not in _HTTP_SCHEMES:
        return None
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        return None
    username = parts.username or ""
    password = parts.password or ""
    if not username and not password:
        return None
    return UrlCredential(
        protocol=scheme.lower(),
        host=parts.netloc.rpartition("@")[2],
        username=unquote(username),
        password=unquote(password),
    )


def remote_url_for_git(url: str) -> str:
    """The URL git is given for a clone or fetch of ``url``, which the clone's remote keeps.

    That is an http(s) URL with a user or a password (url_credential) without
    them (stored_remote_url), and any other URL as it is.
    """
    if url_credential(url) is None:
        return url
    return stored_remote_url(url)


def git_credential_env(url: str) -> dict[str, str]:
    """The environment that gives git the user and password of ``url`` for one op.

    That is the user and password of url_credential, through
    CREDENTIAL_HELPER; empty for a URL url_credential gives none for.

    The helper is configured by GIT_CONFIG_COUNT, after the entries this
    process's environment already gives git there. An empty
    credential.helper before it drops the helpers git's config files
    name: the URL's own user and password are the ones sent, as when git
    had them in the URL, and no helper stores them.

    Raises:
        ValueError: the user or password holds a newline, which git's
            credential protocol cannot carry, or a NUL, which no
            environment variable can; or the environment's
            GIT_CONFIG_COUNT is not a count.
    """
    credential = url_credential(url)
    if credential is None:
        return {}
    if any("\n" in part or "\0" in part for part in credential):
        msg = (
            "the user or password in the repository URL holds a newline or a NUL, "
            "which git's credential helpers cannot be given"
        )
        raise ValueError(msg)
    count = os.environ.get("GIT_CONFIG_COUNT") or "0"
    if not (count.isascii() and count.isdigit()):
        msg = (
            f"GIT_CONFIG_COUNT={count!r} in the environment is not a count, "
            "so git can be given no credential helper"
        )
        raise ValueError(msg)
    env = dict(zip(CREDENTIAL_ENV, credential, strict=False))
    first = int(count)
    for i, (key, value) in enumerate(
        (("credential.helper", ""), ("credential.helper", CREDENTIAL_HELPER)),
        start=first,
    ):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    env["GIT_CONFIG_COUNT"] = str(first + 2)
    return env
