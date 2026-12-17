"""The text log format shortens a long logger name to fit its column.

Every sink still gets the record's full name.

loguru hands one record to every sink, so a name the formatter wrote back
into it reached the serialized output and each sink after the formatter's.
"""

import json
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger
from opal_common.logging_utils.formatter import Formatter

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

LONG_NAME = "fastapi_websocket_rpc.websocket_rpc_endpoint"
SHORT_NAME = "fastapi_websocket_rpc.websocket_rpc_e..."
DOTTED_NAME = "opal_server.scopes.some_rather_long_module.submodule"


@pytest.fixture
def sinks() -> Iterator[Callable[..., list[str]]]:
    """Adds sinks to the process's logger and removes them afterwards."""
    ids: list[int] = []

    def add(**kwargs: Any) -> list[str]:
        lines: list[str] = []
        ids.append(logger.add(lines.append, colorize=False, **kwargs))
        return lines

    yield add
    for sink_id in ids:
        logger.remove(sink_id)


def _log_as(name: str, message: str) -> None:
    logger.patch(lambda record: record.update(name=name)).info(message)


def _serialized_name(line: str) -> object:
    return json.loads(line)["record"]["name"]


def test_serialized_and_file_sinks_get_the_full_name(sinks: Callable[..., list[str]]) -> None:
    stream = sinks(format=Formatter("{name: <40}|{message}").format, serialize=True)
    file = sinks(serialize=True)

    _log_as(LONG_NAME, "both sinks")

    assert _serialized_name(stream[-1]) == LONG_NAME
    assert _serialized_name(file[-1]) == LONG_NAME


def test_a_sink_after_the_formatters_gets_the_full_name(sinks: Callable[..., list[str]]) -> None:
    sinks(format=Formatter("{name: <40}|{message}").format)
    plain = sinks(format="{name}|{message}")

    _log_as(LONG_NAME, "plain sink")

    assert plain[-1] == f"{LONG_NAME}|plain sink\n"


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        (LONG_NAME, SHORT_NAME),
        (DOTTED_NAME, "opal_server...submodule"),
        ("opal_server.short", "opal_server.short"),
    ],
)
def test_the_text_format_shows_the_shortened_name(
    sinks: Callable[..., list[str]], name: str, shown: str
) -> None:
    text = sinks(format=Formatter("{name: <40}|{message}").format)
    serialized = sinks(format=Formatter("{name}|{message}").format, serialize=True)

    _log_as(name, "text")

    assert text[-1] == f"{shown: <40}|text"
    assert json.loads(serialized[-1])["text"] == f"{shown}|text"


def test_a_format_without_the_name_is_unchanged(sinks: Callable[..., list[str]]) -> None:
    text = sinks(format=Formatter("{level}|{extra[name]}|{message}").format)

    logger.bind(name="bound").info("no logger name")

    assert text[-1] == "INFO|bound|no logger name"
