"""Capture loguru records both as emitted and as a deployed sink receives them.

For tests that pin the level of a log line.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from loguru import logger
from opal_common.tests.redaction_fixtures import without_log_patcher

if TYPE_CHECKING:
    from collections.abc import Generator

    from loguru import Message


@dataclass
class CapturedRecords:
    #: Every record at DEBUG and above.
    emitted: list[dict[str, Any]] = field(default_factory=list)
    #: What a sink at OPAL's default level (``LOG_LEVEL=INFO``) receives.
    deployed: list[dict[str, Any]] = field(default_factory=list)


def _record_of(message: Message) -> dict[str, Any]:
    # loguru types the record as a TypedDict; at runtime it is a plain dict.
    return cast("dict[str, Any]", message.record)


def starting_with(records: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    return [r for r in records if r["message"].startswith(prefix)]


@contextmanager
def capture_records() -> Generator[CapturedRecords]:
    """Adds a DEBUG sink and an INFO sink for the duration of the block.

    The INFO sink is a real loguru sink, so a record missing from
    ``deployed`` is one loguru itself would not hand to a sink at the
    deployed level. The global patcher is disabled (see
    ``without_log_patcher``) so messages are what the call site emits.
    """
    captured = CapturedRecords()
    with without_log_patcher():
        sink_ids = [
            logger.add(lambda m: captured.emitted.append(_record_of(m)), level="DEBUG"),
            logger.add(lambda m: captured.deployed.append(_record_of(m)), level="INFO"),
        ]
        try:
            yield captured
        finally:
            for sink_id in sink_ids:
                logger.remove(sink_id)
