"""How ``OPAL_AUTH_REVOKED_TOKEN_IDS`` is read, by the server and the client.

The setting lists token ids (a token's jti or sub) to refuse. A value
read wrongly revokes nothing and says nothing, so it takes exactly two
forms, comma-separated ids or a JSON list of strings, and anything else
stops the server or the client at startup.
"""

import json
from typing import cast

from opal_common.logger import logger
from opal_common.start_refusal import refuse_to_start

SETTING = "OPAL_AUTH_REVOKED_TOKEN_IDS"
# What no token id holds, and what a value in another form would leave in one.
_NOT_IN_AN_ID = set(" \t\r\n;,[]{}'\"")


def parse_revoked_token_ids(value: str) -> list[str]:
    """The token ids ``value`` lists.

    Comma-separated (``a1, b2``) or a JSON list of strings (``["a1", "b2"]``);
    empty for an empty value or list.

    Raises:
        ValueError: ``value`` is in neither form, or an id is empty or holds
            whitespace, a quote, a bracket, a comma or a semicolon. The
            message names the setting, not the ids.
    """
    value = value.strip()
    if value.startswith("["):
        try:
            loaded = json.loads(value)
        except ValueError as err:
            msg = f"{SETTING} starts with '[' but is not a JSON list"
            raise ValueError(msg) from err
        if not isinstance(loaded, list) or not all(isinstance(i, str) for i in loaded):
            msg = f"{SETTING} as JSON must be a list of strings"
            raise ValueError(msg)
        # Every item was just checked to be a str.
        ids = cast("list[str]", loaded)
    else:
        ids = [part.strip() for part in value.split(",")]
        ids = [part for part in ids if part]
    for token_id in ids:
        if not token_id or _NOT_IN_AN_ID & set(token_id):
            msg = (
                f"{SETTING} holds an id that is empty or has whitespace, a quote, "
                "a bracket, a comma or a semicolon: write the ids comma-separated "
                '(a1, b2) or as a JSON list (["a1", "b2"])'
            )
            raise ValueError(msg)
    return ids


def revoked_token_ids_refusal(value: str) -> str | None:
    """Why ``value`` may not start a server or a client, or None when it may.

    As ``read_revoked_token_ids`` refuses it, without its log lines: asked
    before a worker exists.
    """
    try:
        parse_revoked_token_ids(value)
    except ValueError as error:
        return f"Cannot start: {error}"
    return None


def read_revoked_token_ids(value: str) -> list[str]:
    """The token ids ``value`` lists, read as ``parse_revoked_token_ids`` reads them.

    With an INFO line saying how many there are (not which).

    Raises:
        StartRefusedError: ``value`` is in neither form the setting takes; an
            ERROR names the setting first.
    """
    try:
        ids = parse_revoked_token_ids(value)
    except ValueError as error:
        refuse_to_start(f"Cannot start: {error}")
    if ids:
        logger.info("{count} token ids are revoked ({setting})", count=len(ids), setting=SETTING)
    return ids
