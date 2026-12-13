import asyncio
import json
import secrets
from datetime import timedelta
from enum import Enum
from typing import Any, List, NoReturn, Optional, Tuple
from urllib.parse import urlsplit
from uuid import uuid4

import typer
from opal_common.schemas.data import DEFAULT_DATA_TOPIC, DataSourceEntry, DataUpdate
from opal_common.schemas.security import AccessTokenRequest, PeerType


class SecretFormat(str, Enum):
    hex = "hex"
    bytes = "bytes"
    urlsafe = "urlsafe"


def generate_secret(
    size: int = typer.Option(32, help="size in bytes of the secret"),
    format: SecretFormat = SecretFormat.urlsafe,
):
    if format == SecretFormat.hex:
        res = secrets.token_hex(size)
    elif format == SecretFormat.bytes:
        res = repr(secrets.token_bytes(size))
    else:
        res = secrets.token_urlsafe(size)

    typer.echo(res)


def _secret_or_positional(
    positional: Optional[str], secret: Optional[str], option: str, envvar: str
) -> Optional[str]:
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


def _reply_detail(body: str) -> Optional[str]:
    """The ``detail`` of an OPAL server's JSON error reply, as text: the
    ``error`` it holds when it has one, else the detail itself."""
    try:
        detail = json.loads(body).get("detail")
    except ValueError, AttributeError, RecursionError:
        return None
    if isinstance(detail, dict) and isinstance(detail.get("error"), str):
        return detail["error"]
    if detail is None or isinstance(detail, str):
        return detail
    return json.dumps(detail)


def _describe_reply(status: int, reason: str, body: str, token: Optional[str]) -> str:
    """A reply's status, with its detail or else the start of its body, the
    token the request carried masked: a proxy's error page may echo the
    request's Authorization header."""
    if token:
        body = body.replace(token, "***")
    head = f"HTTP {status} {reason}".rstrip()
    detail = _reply_detail(body)
    if detail:
        return f"{head}: {detail}"
    if not body.strip():
        return f"{head}, with no body"
    return f"{head}: {_body_excerpt(body)}"


def _fail(message: str) -> NoReturn:
    """Prints ``message`` on stderr and exits with 1."""
    typer.secho(message, fg="red", err=True)
    raise typer.Exit(code=1)


def _json_option(value: str, option: str) -> Any:
    """``value`` read as JSON. A value that is not JSON, or that nests
    deeper than the decoder can read, fails the command with a line that
    names ``option``, without quoting the value: it may hold a data
    source's credentials."""
    try:
        return json.loads(value)
    except RecursionError:
        _fail(f"{option} is nested too deeply to read as JSON")
    except ValueError as error:
        _fail(f"{option} is not valid JSON: {error}")


def _holds_credentials(url: str) -> bool:
    """Whether ``url`` holds a user name or a password. A URL ``urlsplit``
    cannot read is left to the request, which refuses it as not valid."""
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


def obtain_token(
    master_token_positional: Optional[str] = typer.Argument(
        None, metavar="MASTER_TOKEN (deprecated)", hidden=True, show_default=False
    ),
    master_token: Optional[str] = typer.Option(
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
    type: PeerType = PeerType("client"),
    ttl: Tuple[int, str] = typer.Option(
        (365, "days"),
        help="Time-To-Live / expiration for the token in `<int> <str>` e.g. `365 days`, or `1000000 milliseconds` ",
    ),
    claims: str = typer.Option(
        "{}",
        help="claims to include in the returned signed JWT as a JSON object",
    ),
    just_the_token: bool = typer.Option(
        True,
        help="Should the command return only the cryptographic token, or the full JSON object",
    ),
):
    """Obtain a secret JWT (JSON-Web-Token) from the server, to be used by
    clients or data sources for authentication Using the master token (as
    assigned to the server as OPAL_AUTH_MASTER_TOKEN)

    A refused request, a reply that holds no token, a server that cannot be
    reached, a --server-url that holds a user name or a password, or options
    that cannot make a request are reported on stderr, and the command exits
    with 1.
    """

    from aiohttp import ClientError, ClientSession, InvalidURL, NonHttpUrlClientError
    from opal_common.http_utils import redact_url
    from opal_common.logging_utils.errors import describe_error

    server_url = f"{server_url}/token"
    failure = f"Could not obtain a token from {redact_url(server_url)}"
    if _holds_credentials(server_url):
        _fail(
            f"{failure}: --server-url holds a user name or a password, which the "
            "request cannot send, as its Authorization header carries the master "
            "token; remove them from the URL"
        )
    claims = _json_option(claims, "--claims")
    if not isinstance(claims, dict):
        _fail("--claims must be a JSON object")
    ttl_number, ttl_unit = ttl
    if ttl_unit not in _TTL_UNITS:
        _fail(f"--ttl unit must be one of {', '.join(_TTL_UNITS)}, as in `365 days`")
    try:
        ttl = timedelta(**{ttl_unit: ttl_number})
    except OverflowError:
        _fail(f"--ttl is too long: it must be at most {timedelta.max.days} days")

    master_token = _secret_or_positional(
        master_token_positional, master_token, "--master-token", "OPAL_MASTER_TOKEN"
    )
    if master_token is None:
        # On stderr, so that `$(opal-client obtain-token)` captures only the JWT.
        master_token = typer.prompt("Master token", hide_input=True, err=True)

    async def fetch() -> Tuple[int, str, str]:
        async with ClientSession(
            headers={"Authorization": f"bearer {master_token}"},
            trust_env=True,
        ) as session:
            details = AccessTokenRequest(
                type=type, ttl=ttl, claims=claims
            ).model_dump_json()
            async with session.post(
                server_url, data=details, headers={"content-type": "application/json"}
            ) as res:
                return res.status, res.reason or "", await res.text(errors="replace")

    try:
        status, reason, body = asyncio.run(fetch())
    except InvalidURL, NonHttpUrlClientError:
        _fail(f"{failure}: not a valid http or https URL (check --server-url)")
    except (ClientError, TimeoutError, ValueError) as error:
        _fail(f"{failure}: {describe_error(error, server_url)}")
    if status >= 400:
        _fail(f"{failure}: {_describe_reply(status, reason, body, master_token)}")
    try:
        data = json.loads(body)
        token = data["token"]
    except ValueError, TypeError, KeyError, RecursionError:
        reply = _describe_reply(status, reason, body, master_token)
        _fail(f"{failure}: the reply holds no token ({reply})")
    typer.echo(token if just_the_token else data)


def publish_data_update(
    token_positional: Optional[str] = typer.Argument(
        None, metavar="TOKEN (deprecated)", hidden=True, show_default=False
    ),
    token: Optional[str] = typer.Option(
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
    server_route: str = typer.Option(
        "/data/config", help="route in the server for update"
    ),
    reason: str = typer.Option("", help="The reason for the update"),
    entries: str = typer.Option(
        "[]",
        "--entries",
        "-e",
        help="Pass in the the DataUpdate entries as JSON",
    ),
    src_url: str = typer.Option(
        None,
        help="[SINGLE-ENTRY-UPDATE] url of the data-source this update relates to, which the clients should approach",
    ),
    topics: List[str] = typer.Option(
        None,
        "--topic",
        "-t",
        help="[SINGLE-ENTRY-UPDATE] [List] topic (can several) for the published update "
        "(to be matched to client subscriptions); without --topic, the entry is "
        f"published on {DEFAULT_DATA_TOPIC}",
    ),
    data: str = typer.Option(
        None,
        help="[SINGLE-ENTRY-UPDATE] actual data to include in the update (if src_url is also supplied, it would be sent but not used)",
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
):
    """Publish a DataUpdate through an OPAL-server (indicated by --server_url).

    [SINGLE-ENTRY-UPDATE]     Send a single update DataSourceEntry via
    the --src-url, --src-config, --topics, --dst-path, --save-method
    must include --src-url to use this flow. [Multiple entries]     Set
    DataSourceEntires as JSON (via --entries)     if you include a
    single entry as well- it will be merged into the given JSON

    A refused update, a server that cannot be reached, or options that
    do not make a valid update are reported on stderr, and the command
    exits with 1.
    """
    from aiohttp import ClientError, ClientSession, InvalidURL, NonHttpUrlClientError
    from opal_common.http_utils import redact_url
    from opal_common.logging_utils.errors import (
        describe_error,
        describe_validation_error,
    )
    from pydantic import ValidationError

    token = _secret_or_positional(
        token_positional, token, "--token", "OPAL_CLIENT_TOKEN"
    )
    entry_list = _json_option(entries, "--entries")
    if not isinstance(entry_list, list):
        _fail("--entries must be a JSON list of data source entries")
    if not entry_list and not src_url:
        _fail(
            "Nothing to publish: pass the entries as JSON with --entries, "
            "or a single entry with --src-url"
        )
    fetch_config = _json_option(src_config, "--src-config")
    entry_data = None if data is None else _json_option(data, "--data")

    try:
        # single entry update (if used, we ignore the value of "entries")
        if src_url is not None:
            entry_fields = dict(
                url=src_url,
                data=entry_data,
                dst_path=dst_path,
                save_method=save_method,
                config=fetch_config,
            )
            # Without --topic, the schema's default topic applies, as on the route.
            if topics:
                entry_fields["topics"] = topics
            entry_list = [DataSourceEntry(**entry_fields)]
        update = DataUpdate(entries=entry_list, reason=reason)
    except ValidationError as error:
        _fail(f"The update is not valid: {describe_validation_error(error)}")

    server_url = f"{server_url}{server_route}"

    async def publish_update() -> Tuple[int, str, str]:
        headers = {"content-type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"bearer {token}"
        async with ClientSession(headers=headers, trust_env=True) as session:
            body = update.model_dump_json()
            async with session.post(server_url, data=body) as res:
                return res.status, res.reason or "", await res.text(errors="replace")

    typer.echo("Publishing event:")
    typer.secho(str(update), fg="cyan")
    failure = f"Could not publish the update to {redact_url(server_url)}"
    try:
        status, reply_reason, reply_body = asyncio.run(publish_update())
    except InvalidURL, NonHttpUrlClientError:
        _fail(
            f"{failure}: not a valid http or https URL "
            "(check --server-url and --server-route)"
        )
    except (ClientError, TimeoutError, ValueError) as error:
        _fail(f"{failure}: {describe_error(error, server_url)}")
    if status != 200:
        _fail(f"{failure}: {_describe_reply(status, reply_reason, reply_body, token)}")
    typer.secho("Event Published Successfully", fg="green")


def version():
    """Print the OPAL version."""
    from importlib.metadata import version

    typer.echo(version("opal_common"))


all_commands = [obtain_token, generate_secret, publish_data_update, version]
