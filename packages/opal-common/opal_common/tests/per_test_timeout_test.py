"""Every test runs under a per-test timeout.

So a hung test fails the run with the stack of every thread instead of hanging
it until the CI job's own timeout.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

PYPROJECT = Path(__file__).resolve().parents[4] / "pyproject.toml"


def test_the_suite_sets_a_timeout_with_the_thread_method(request: pytest.FixtureRequest) -> None:
    assert float(request.config.getini("timeout")) > 0
    assert request.config.getini("timeout_method") == "thread"


def test_a_hung_test_fails_with_the_stack_it_hung_in(tmp_path: Path) -> None:
    hung = tmp_path / "hung_test.py"
    hung.write_text(
        textwrap.dedent(
            """
            import threading

            def test_waits_forever():
                threading.Event().wait()
            """
        )
    )

    result = subprocess.run(  # this interpreter, running pytest on the test's file
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(PYPROJECT),
            "--rootdir",
            str(tmp_path),
            "-p",
            "no:cacheprovider",
            # the real per-test timeout is what is tested; the hung test hangs past any timeout
            "-o",
            "timeout=1",
            str(hung),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "Timeout" in output, output
    assert "test_waits_forever" in output, output
