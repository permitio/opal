"""capture_logs records what a call site emits.

It does so even after ``configure_logs`` has installed its masking patcher.
"""

from typing import TYPE_CHECKING

import pytest
from loguru import logger
from opal_common.logger import _scrub_record_message
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from loguru import Record

FAKE_KEY = "FAKE-KEY-123"

# loguru keeps its global patcher on the logger's core, which its type stubs leave out.
_core = logger._core  # ty: ignore[missing-attribute]  # not in loguru's stubs


@pytest.fixture
def restore_patcher() -> Iterator[None]:
    previous = _core.patcher
    try:
        yield
    finally:
        _core.patcher = previous


@pytest.mark.usefixtures("restore_patcher")
@pytest.mark.parametrize("installed", [_scrub_record_message, None])
def test_capture_logs_bypasses_and_restores_the_global_patcher(
    installed: Callable[[Record], None] | None,
) -> None:
    _core.patcher = installed

    with capture_logs() as logs:
        logger.info("sent {header}", header=f"Bearer {FAKE_KEY}")

    # the call site's own output, which the installed patcher would have masked
    assert FAKE_KEY in "\n".join(logs.text)
    assert FAKE_KEY in "\n".join(logs.serialized)
    assert _core.patcher is installed
