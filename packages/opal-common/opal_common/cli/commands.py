import asyncio
import json
import secrets
from datetime import timedelta
from enum import Enum
from typing import List, NoReturn, Optional, Tuple
from uuid import uuid4

import typer
from opal_common.schemas.data import DataSourceEntry, DataUpdate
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


#: How much of a reply's body obtain-token shows when the reply is not a token.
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
    except ValueError, AttributeError:
        return None
    if isinstance(detail, dict) and isinstance(detail.get("error"), str):
        return detail["error"]
    if detail is None or isinstance(detail, str):
        return detail
    return json.dumps(detail)


def _describe_reply(status: int, reason: str, body: str, master_token: str) -> str:
    """A reply's status, with its detail or else the start of its body, the
    master token masked: a proxy's error page may echo the request's
    Authorization header."""
    if master_token:
        body = body.replace(master_token, "***")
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
        help="claims to to include in the returned signed JWT as a JSON string",
        callback=lambda x: json.loads(x),
    ),
    just_the_token: bool = typer.Option(
        True,
        help="Should the command return only the cryptographic token, or the full JSON object",
    ),
):
    """Obtain a secret JWT (JSON-Web-Token) from the server, to be used by
    clients or data sources for authentication Using the master token (as
    assigned to the server as OPAL_AUTH_MASTER_TOKEN)

    A refused request, a reply that holds no token or a server that cannot
    be reached is reported on stderr, and the command exits with 1.
    """

    from aiohttp import ClientError, ClientSession

    master_token = _secret_or_positional(
        master_token_positional, master_token, "--master-token", "OPAL_MASTER_TOKEN"
    )
    if master_token is None:
        # On stderr, so that `$(opal-client obtain-token)` captures only the JWT.
        master_token = typer.prompt("Master token", hide_input=True, err=True)
    server_url = f"{server_url}/token"
    ttl_number, ttl_unit = ttl
    ttl = timedelta(**{ttl_unit: ttl_number})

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

    failure = f"Could not obtain a token from {server_url}"
    try:
        status, reason, body = asyncio.run(fetch())
    except (ClientError, TimeoutError) as error:
        _fail(f"{failure}: {error}")
    if status >= 400:
        _fail(f"{failure}: {_describe_reply(status, reason, body, master_token)}")
    try:
        data = json.loads(body)
        token = data["token"]
    except ValueError, TypeError, KeyError:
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
        callback=lambda x: json.loads(x),
    ),
    src_url: str = typer.Option(
        None,
        help="[SINGLE-ENTRY-UPDATE] url of the data-source this update relates to, which the clients should approach",
    ),
    topics: List[str] = typer.Option(
        None,
        "--topic",
        "-t",
        help="[SINGLE-ENTRY-UPDATE] [List] topic (can several) for the published update (to be matched to client subscriptions)",
    ),
    data: str = typer.Option(
        None,
        help="[SINGLE-ENTRY-UPDATE] actual data to include in the update (if src_url is also supplied, it would be sent but not used)",
    ),
    src_config: str = typer.Option(
        "{}",
        help="[SINGLE-ENTRY-UPDATE] Fetching Config as JSON",
        callback=lambda x: json.loads(x),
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
    """
    from aiohttp import ClientResponse, ClientSession

    token = _secret_or_positional(
        token_positional, token, "--token", "OPAL_CLIENT_TOKEN"
    )
    if not entries and not src_url:
        typer.secho(
            "You must provide either multiple entries (-e / --entries) or a single entry update (--src_url)",
            fg="red",
        )
        return

    if not isinstance(entries, list):
        typer.secho("Bad input for --entires was ignored", fg="red")
        entries = []

    entries: List[DataSourceEntry]

    # single entry update (if used, we ignore the value of "entries")
    if src_url is not None:
        entries = [
            DataSourceEntry(
                url=src_url,
                data=(None if data is None else json.loads(data)),
                topics=topics,
                dst_path=dst_path,
                save_method=save_method,
                config=src_config,
            )
        ]

    server_url = f"{server_url}{server_route}"
    update = DataUpdate(entries=entries, reason=reason)

    async def publish_update():
        headers = {"content-type": "application/json"}
        if token is not None:
            headers.update({"Authorization": f"bearer {token}"})
        async with ClientSession(headers=headers, trust_env=True) as session:
            body = update.model_dump_json()
            res = await session.post(server_url, data=body)
            return res

    async def get_response_text(res: ClientResponse):
        return await res.text()

    typer.echo(f"Publishing event:")
    typer.secho(f"{str(update)}", fg="cyan")
    res = asyncio.run(publish_update())

    if res.status == 200:
        typer.secho("Event Published Successfully", fg="green")
    else:
        typer.secho("Event publishing failed with status-code - {res.status}", fg="red")
        text = asyncio.run(get_response_text(res))
        typer.echo(text)


def version():
    """Print the OPAL version."""
    from importlib.metadata import version

    typer.echo(version("opal_common"))


all_commands = [obtain_token, generate_secret, publish_data_update, version]
