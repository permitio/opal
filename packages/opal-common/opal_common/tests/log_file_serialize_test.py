"""OPAL_LOG_FILE_SERIALIZE decides whether the log file gets JSON lines or the text format.

The setting is read from the environment as OPAL reads it at startup.

Each case runs in a new interpreter: the settings are read when
opal_common.config is first imported, and configure_logs replaces the
process's loguru sinks.
"""

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

_SCRIPT = """
from loguru import logger
from opal_common.logger import configure_logs

configure_logs()
logger.info("written to the file")
"""


def _log_file_lines(tmp_path: Path, serialize: str | None) -> str:
    log_file = tmp_path / "opal.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPAL_")}
    env.update(OPAL_LOG_TO_FILE="true", OPAL_LOG_FILE_PATH=str(log_file))
    if serialize is not None:
        env["OPAL_LOG_FILE_SERIALIZE"] = serialize
    result = subprocess.run(  # noqa: S603  # this interpreter, running the test's own script
        [sys.executable, "-c", _SCRIPT],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = log_file.read_text().splitlines()
    (line,) = [line for line in lines if "written to the file" in line]
    return line


def _is_json(line: str) -> bool:
    try:
        json.loads(line)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize("serialize", ["false", "False", "0"])
def test_serialize_off_writes_text_lines(tmp_path: Path, serialize: str) -> None:
    line = _log_file_lines(tmp_path, serialize)

    assert not _is_json(line), line


@pytest.mark.parametrize("serialize", ["true", None], ids=["true", "unset"])
def test_serialize_on_or_unset_writes_json_lines(tmp_path: Path, serialize: str | None) -> None:
    line = _log_file_lines(tmp_path, serialize)

    assert json.loads(line)["record"]["message"] == "written to the file"
