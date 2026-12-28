"""Counts what some packages do while a test runs, to tell how that grows without a clock."""

import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import CodeType, ModuleType

_TOOL = sys.monitoring.PROFILER_ID
_INSTRUCTION = sys.monitoring.events.INSTRUCTION


class Work:
    """The bytecode instructions that ran so far: a scan runs some for each item it looks at."""

    def __init__(self) -> None:
        self.steps = 0


@contextmanager
def counted_work(*packages: ModuleType) -> Generator[Work]:
    """Counts the instructions that run in the files of ``packages``, for as long as it is open."""
    folders = tuple(str(Path(str(package.__file__)).parent) for package in packages)
    work = Work()

    def count(code: CodeType, _offset: int) -> None:
        if code.co_filename.startswith(folders):
            work.steps += 1

    sys.monitoring.use_tool_id(_TOOL, "counted_work")
    try:
        sys.monitoring.register_callback(_TOOL, _INSTRUCTION, count)
        sys.monitoring.set_events(_TOOL, _INSTRUCTION)
        yield work
    finally:
        sys.monitoring.set_events(_TOOL, sys.monitoring.events.NO_EVENTS)
        sys.monitoring.register_callback(_TOOL, _INSTRUCTION, None)
        sys.monitoring.free_tool_id(_TOOL)
