"""A logged value cannot start a new log line, or send terminal escapes.

The patcher configure_logs installs escapes control characters in each record's
message and str extra values, for every sink.
"""

import json
import os
import subprocess
import sys
import textwrap
from typing import TYPE_CHECKING

import pytest
from loguru import logger
from opal_common.logger import _scrub_record_message
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from pathlib import Path

INJECTED = "2026-01-01 00:00:00 | opal_server.scopes.api | ERROR | injected line"

ESCAPES = {
    "\n": "\\n",
    "\r": "\\r",
    "\x00": "\\x00",
    "\x1b": "\\x1b",
    "\x7f": "\\x7f",
    "\x85": "\\x85",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
}


@pytest.mark.parametrize(("char", "escaped"), ESCAPES.items(), ids=list(map(repr, ESCAPES)))
def test_each_control_character_is_escaped(char: str, escaped: str) -> None:
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        patched.info("scope {scope_id}", scope_id=f"a{char}b", topic=f"t{char}")

    record = json.loads(logs.serialized[0])["record"]
    assert record["message"] == f"scope a{escaped}b"
    assert record["extra"] == {"scope_id": f"a{escaped}b", "topic": f"t{escaped}"}


def test_tabs_and_printable_text_are_kept() -> None:
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        patched.info("{text}", text="a\tb é א \\n")

    assert json.loads(logs.serialized[0])["record"]["message"] == "a\tb é א \\n"


def test_credentials_are_masked_before_the_newline_is_escaped() -> None:
    """The masking reads a newline as the end of a URL, as it would without the escaping."""
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        patched.info("{text}", text="https://user:FAKE-PASS@host/p\nnext")

    message = json.loads(logs.serialized[0])["record"]["message"]
    assert message == "https://***@host/p\\nnext"


def _fail() -> None:
    msg = "boom"
    raise ValueError(msg)


def test_the_traceback_keeps_its_lines() -> None:
    """Only the message and extra values are escaped.

    An exception is rendered after them, with its own lines.
    """
    patched = logger.patch(_scrub_record_message)
    with capture_logs() as logs:
        try:
            _fail()
        except ValueError:
            patched.exception("failed")

    assert "Traceback (most recent call last):\n" in logs.text[0]
    assert "ValueError: boom" in logs.text[0]


def test_a_value_logged_after_configure_logs_stays_on_one_line(tmp_path: Path) -> None:
    """As the server logs a scope id taken from a request path."""
    script = textwrap.dedent(
        f"""
        from loguru import logger
        from opal_common.logger import configure_logs

        configure_logs()
        logger.info("Refused to serve scope {{scope_id}}", scope_id={("x" + chr(10) + INJECTED)!r})
        """
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPAL_")}
    env["OPAL_LOG_COLORIZE"] = "false"
    result = subprocess.run(  # noqa: S603  # this interpreter, running the test's own script
        [sys.executable, "-c", script],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    lines = [line for line in output.splitlines() if "Refused to serve scope" in line]
    assert len(lines) == 1, output
    assert lines[0].endswith(f"Refused to serve scope x\\n{INJECTED}")
    assert not any(line.startswith("2026-01-01") for line in output.splitlines())
