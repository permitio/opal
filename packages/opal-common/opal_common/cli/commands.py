import asyncio
import importlib.metadata
import json
import secrets
from datetime import timedelta
from enum import StrEnum
from http import HTTPStatus
from typing import NoReturn, cast
from urllib.parse import urlsplit

import typer
from aiohttp import ClientError, ClientSession, InvalidURL, NonHttpUrlClientError
from opal_common.http_utils import ProxyOptions, env_proxy_options, redact_url
from opal_common.logging_utils.errors import describe_error, describe_validation_error
from opal_common.schemas.data import DEFAULT_DATA_TOPIC, DataSourceEntry, DataUpdate
from opal_common.schemas.security import AccessTokenRequest, PeerType
from pydantic import ValidationError


class SecretFormat(StrEnum):
    """The encodings ``generate-secret`` can print a secret in."""

    hex = "hex"
    bytes = "bytes"
    urlsafe = "urlsafe"


def generate_secret(
    size: int = typer.Option(32, help="size in bytes of the secret"),
    format: SecretFormat = SecretFormat.urlsafe,  # noqa: A002  # typer names the --format option after it
) -> None:
    """Generate a random secret and print it."""
    if format == SecretFormat.hex:
        res = secrets.token_hex(size)
    elif format == SecretFormat.bytes:
        res = repr(secrets.token_bytes(size))
    else:
        res = secrets.token_urlsafe(size)

    typer.echo(res)


def _secret_or_positional(
    positional: str | None, secret: str | None, option: str, envvar: str
) -> str | None:
    """The secret given as a (deprecated) positional argument, else ``secret``.

    A positional secret is still used, with a warning on stderr: it ends
    up in the shell history and the process list, where an option read
    from the environment or a prompt does not.
    """
    if positional is None:
        return secret
    typer.secho(
        "Warning: passing the token as a positional argument is deprecated and will "
        f"be removed in a later release. Set {envvar} or pass {option} instead.",
        fg="yellow",
        err=True,
    )
    return positional


#: How much of a reply's body the CLI shows when the reply is not the one
#: it expects.
_BODY_EXCERPT_LENGTH = 200


def _body_excerpt(body: str) -> str:
    """The start of a reply's body, on one line."""
    text = " ".join(body.split())
    if len(text) > _BODY_EXCERPT_LENGTH:
        return f"{text[:_BODY_EXCERPT_LENGTH]}..."
    return text


def _reply_detail(body: str) -> str | None:
    """The ``detail`` of an OPAL server's JSON error reply, as text.

    The ``error`` it holds when it has one, else the detail itself.
    """
    try:
        detail = json.loads(body).get("detail")
    except ValueError, AttributeError, RecursionError:
        return None
    if isinstance(detail, dict):
        error = detail.get("error")
        if isinstance(error, str):
            return error
    if detail is None or isinstance(detail, str):
        return detail
    return json.dumps(detail)


def _describe_reply(status: int, reason: str, body: str, token: str | None) -> str:
    """A reply's status, with its detail or else the start of its body.

    The token the request carried is masked: a proxy's error page may echo
    the request's Authorization header.
    """
    if token is not None and token:
        body = body.replace(token, "***")
    head = f"HTTP {status} {reason}".rstrip()
    detail = _reply_detail(body)
    if detail is not None and detail:
        return f"{head}: {detail}"
    if not body.strip():
        return f"{head}, with no body"
    return f"{head}: {_body_excerpt(body)}"


def _fail(message: str) -> NoReturn:
    """Prints ``message`` on stderr and exits with 1."""
    typer.secho(message, fg="red", err=True)
    raise typer.Exit(code=1)


def _json_option(value: str, option: str) -> object:
    """``value`` read as JSON.

    A value that is not JSON, or that nests deeper than the decoder can
    read, fails the command with a line that names ``option``, without
    quoting the value: it may hold a data source's credentials.
    """
    try:
        return json.loads(value)
    except RecursionError:
        _fail(f"{option} is nested too deeply to read as JSON")
    except ValueError as error:
        _fail(f"{option} is not valid JSON: {error}")


def _holds_credentials(url: str) -> bool:
    """Whether ``url`` holds a user name or a password.

    A URL ``urlsplit`` cannot read is left to the request, which refuses it
    as not valid.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(parts.username or parts.password)


#: The units ``obtain-token --ttl`` takes: those of ``datetime.timedelta``.
_TTL_UNITS = (
    "weeks",
    "days",
    "hours",
    "minutes",
    "seconds",
    "milliseconds",
    "microseconds",
)


def _ttl_delta(ttl: tuple[int, str]) -> timedelta:
    """The ``obtain-token --ttl`` value as a ``timedelta``; fails the command when invalid."""
    ttl_number, ttl_unit = ttl
    if ttl_unit not in _TTL_UNITS:
        _fail(f"--ttl unit must be one of {', '.join(_TTL_UNITS)}, as in `365 days`")
    try:
        return timedelta(**{ttl_unit: ttl_number})
    except OverflowError:
        _fail(f"--ttl is too long: it must be at most {timedelta.max.days} days")


def obtain_token(
    *,
    master_token_positional: str | None = typer.Argument(
        None, metavar="MASTER_TOKEN (deprecated)", hidden=True, show_default=False
    ),
    master_token: str | None = typer.Option(
        None,
        "--master-token",
        help="The master token the OPAL-server was started with "
        "(OPAL_AUTH_MASTER_TOKEN); prompted for, without echo, when not set",
        envvar="OPAL_MASTER_TOKEN",
        show_default=False,
    ),
    server_url: str = typer.Option(
        "http://localhost:7002", help="url of the OPAL-server to obtain the token from"
    ),
    type: PeerType = PeerType.client,  # noqa: A002  # typer names the --type option after it
    ttl: tuple[int, str] = typer.Option(
        (365, "days"),
        help="Time-To-Live / expiration for the token in `<int> <str>` e.g. `365 days`, "
        "or `1000000 milliseconds` ",
    ),
    claims: str = typer.Option(
        "{}",
        help="claims to include in the returned signed JWT as a JSON object",
    ),
    just_the_token: bool = typer.Option(
        default=True,
        help="Should the command return only the cryptographic token, or the full JSON object",
    ),
) -> None:
    """Obtain a secret JWT (JSON-Web-Token) from the server.

    To be used by clients or data sources for authentication Using the master
    token (as assigned to the server as OPAL_AUTH_MASTER_TOKEN).

    A refused request, a reply that holds no token, a server that cannot be
    reached, a --server-url that holds a user name or a password, or options
    that cannot make a request are reported on stderr, and the command exits
    with 1.
    """
    server_url = f"{server_url}/token"
    failure = f"Could not obtain a token from {redact_url(server_url)}"
    if _holds_credentials(server_url):
        _fail(
            f"{failure}: --server-url holds a user name or a password, which the "
            "request cannot send, as its Authorization header carries the master "
            "token; remove them from the URL"
        )
    claims_object = _json_option(claims, "--claims")
    if not isinstance(claims_object, dict):
        _fail("--claims must be a JSON object")
    ttl_delta = _ttl_delta(ttl)

    master_token = _secret_or_positional(
        master_token_positional, master_token, "--master-token", "OPAL_MASTER_TOKEN"
    )
    if master_token is None:
        # On stderr, so that `$(opal-client obtain-token)` captures only the JWT.
        # With no type given, the prompt returns the text typed.
        master_token = cast("str", typer.prompt("Master token", hide_input=True, err=True))

    async def fetch() -> tuple[int, str, str]:
        details = AccessTokenRequest(
            type=type, ttl=ttl_delta, claims=claims_object
        ).model_dump_json()
        proxy_options = await env_proxy_options(
            server_url,
            {"Authorization": f"bearer {master_token}", "content-type": "application/json"},
        )
        # no trust_env: it would also read ~/.netrc for the server's host, and aiohttp refuses a
        # request with credentials from there beside the Authorization header; the proxy is the
        # one the environment gives server_url, kept for a redirect (see env_proxy_options)
        async with (
            ClientSession() as session,
            session.post(server_url, data=details, **proxy_options) as res,
        ):
            return res.status, res.reason or "", await res.text(errors="replace")

    try:
        status, reason, body = asyncio.run(fetch())
    except InvalidURL, NonHttpUrlClientError:
        _fail(f"{failure}: not a valid http or https URL (check --server-url)")
    except (ClientError, TimeoutError, ValueError) as error:
        _fail(f"{failure}: {describe_error(error, server_url)}")
    if status >= HTTPStatus.BAD_REQUEST:
        _fail(f"{failure}: {_describe_reply(status, reason, body, master_token)}")
    try:
        data = json.loads(body)
        token = data["token"]
    except ValueError, TypeError, KeyError, RecursionError:
        reply = _describe_reply(status, reason, body, master_token)
        _fail(f"{failure}: the reply holds no token ({reply})")
    typer.echo(token if just_the_token else data)


async def _post_update(
    server_url: str, update: DataUpdate, token: str | None
) -> tuple[int, str, str]:
    """Posts ``update`` to ``server_url``; returns the reply's status, reason and body.

    With a token, the session has no ``trust_env``, which would also read ``~/.netrc`` for the
    server's host and refuse the request when it has credentials there beside the Authorization
    header. The proxy is the one the environment gives ``server_url``, as ``trust_env`` takes it,
    and aiohttp keeps it for a redirect (see ``env_proxy_options``). Without a token,
    ``trust_env`` sends the netrc file's credentials for the server's host, and looks the proxy
    up for each URL, as before.
    """
    headers = {"content-type": "application/json"}
    if token is None:
        proxy_options: ProxyOptions = {"headers": headers, "proxy": None, "proxy_headers": None}
    else:
        headers["Authorization"] = f"bearer {token}"
        proxy_options = await env_proxy_options(server_url, headers)
    async with (
        ClientSession(trust_env=token is None) as session,
        session.post(server_url, data=update.model_dump_json(), **proxy_options) as res,
    ):
        return res.status, res.reason or "", await res.text(errors="replace")


def publish_data_update(
    *,
    token_positional: str | None = typer.Argument(
        None, metavar="TOKEN (deprecated)", hidden=True, show_default=False
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="the JWT obtained from the server for authentication (see obtain-token "
        "command); not needed when the server runs without authentication",
        envvar="OPAL_CLIENT_TOKEN",
        show_default=False,
    ),
    server_url: str = typer.Option(
        "http://localhost:7002",
        help="url of the OPAL-server to send the update through",
    ),
    server_route: str = typer.Option("/data/config", help="route in the server for update"),
    reason: str = typer.Option("", help="The reason for the update"),
    entries: str = typer.Option(
        "[]",
        "--entries",
        "-e",
        help="Pass in the the DataUpdate entries as JSON",
    ),
    src_url: str | None = typer.Option(
        None,
        help="[SINGLE-ENTRY-UPDATE] url of the data-source this update relates to, "
        "which the clients should approach",
    ),
    topics: list[str] = typer.Option(
        None,
        "--topic",
        "-t",
        help="[SINGLE-ENTRY-UPDATE] [List] topic (can several) for the published update "
        "(to be matched to client subscriptions); without --topic, the entry is "
        f"published on {DEFAULT_DATA_TOPIC}",
    ),
    data: str | None = typer.Option(
        None,
        help="[SINGLE-ENTRY-UPDATE] actual data to include in the update "
        "(if src_url is also supplied, it would be sent but not used)",
    ),
    src_config: str = typer.Option(
        "{}",
        help="[SINGLE-ENTRY-UPDATE] Fetching Config as JSON",
    ),
    dst_path: str = typer.Option(
        "",
        help="[SINGLE-ENTRY-UPDATE] Path the client should set this value in its data-store",
    ),
    save_method: str = typer.Option(
        "PUT",
        help="[SINGLE-ENTRY-UPDATE] How the data should be saved into the give dst-path",
    ),
) -> None:
    """Publish a DataUpdate through an OPAL-server (indicated by --server_url).

    [SINGLE-ENTRY-UPDATE]     Send a single update DataSourceEntry via
    the --src-url, --src-config, --topics, --dst-path, --save-method
    must include --src-url to use this flow. [Multiple entries]     Set
    DataSourceEntries as JSON (via --entries)     if you include a
    single entry as well- it will be merged into the given JSON

    A refused update, a server that cannot be reached, or options that
    do not make a valid update are reported on stderr, and the command
    exits with 1.
    """
    token = _secret_or_positional(token_positional, token, "--token", "OPAL_CLIENT_TOKEN")
    entry_list = _json_option(entries, "--entries")
    if not isinstance(entry_list, list):
        _fail("--entries must be a JSON list of data source entries")
    if not entry_list and (src_url is None or not src_url):
        _fail(
            "Nothing to publish: pass the entries as JSON with --entries, "
            "or a single entry with --src-url"
        )
    fetch_config = _json_option(src_config, "--src-config")
    entry_data = None if data is None else _json_option(data, "--data")

    try:
        # single entry update (if used, we ignore the value of "entries")
        if src_url is not None:
            entry_fields: dict[str, object] = {
                "url": src_url,
                "data": entry_data,
                "dst_path": dst_path,
                "save_method": save_method,
                "config": fetch_config,
            }
            # Without --topic, the schema's default topic applies, as on the route.
            if topics:
                entry_fields["topics"] = topics
            entry_list = [DataSourceEntry.model_validate(entry_fields)]
        update = DataUpdate(entries=entry_list, reason=reason)
    except ValidationError as error:
        _fail(f"The update is not valid: {describe_validation_error(error)}")

    server_url = f"{server_url}{server_route}"

    typer.echo("Publishing event:")
    typer.secho(str(update), fg="cyan")
    failure = f"Could not publish the update to {redact_url(server_url)}"
    try:
        status, reply_reason, reply_body = asyncio.run(_post_update(server_url, update, token))
    except InvalidURL, NonHttpUrlClientError:
        _fail(f"{failure}: not a valid http or https URL (check --server-url and --server-route)")
    except (ClientError, TimeoutError, ValueError) as error:
        _fail(f"{failure}: {describe_error(error, server_url)}")
    if status != HTTPStatus.OK:
        _fail(f"{failure}: {_describe_reply(status, reply_reason, reply_body, token)}")
    typer.secho("Event Published Successfully", fg="green")


def version() -> None:
    """Print the OPAL version."""
    typer.echo(importlib.metadata.version("opal_common"))


all_commands = [obtain_token, generate_secret, publish_data_update, version]
