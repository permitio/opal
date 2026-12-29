"""The argv OPAL builds must be accepted by the REAL opa binary.

Asserting that ``get_cli_options_dict()`` returns strings is necessary but not
sufficient: these enums are ``str`` mixins, so a broken value satisfies both
``isinstance(v, str)`` and ``v == "off"``. The only assertion that cannot be
fooled is handing the argv to ``opa`` and seeing whether it parses.

This is the check that would have caught the inline-OPA regression directly.
How an enum member renders in an f-string has changed with the Python version
before (``Enum.__format__`` in 3.11), so it runs on every leg of the CI unit matrix.

The binary is located from, in order:
  OPAL_TEST_OPA_BINARY, OPAL_INLINE_OPA_EXEC_PATH, then ``opa`` on PATH.
If none is present the tests SKIP with that reason rather than passing: a
missing instrument is not evidence that the argv is correct.
"""

import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

import pytest
from opal_client.engine.options import (
    AuthenticationScheme,
    AuthorizationScheme,
    LogLevel,
    OpaServerOptions,
)
from opal_client.engine.runner import OpaRunner
from opal_common.tests.keyless_start import free_port

# How long opa may take to exit at a bad flag, or to listen with good ones: only a hang runs out.
START_SECONDS = 30


def _find_opa() -> str | None:
    for env_var in ("OPAL_TEST_OPA_BINARY", "OPAL_INLINE_OPA_EXEC_PATH"):
        candidate = os.environ.get(env_var)
        if (
            candidate is not None
            and candidate != ""
            and Path(candidate).is_file()
            and os.access(candidate, os.X_OK)
        ):
            return candidate
    return shutil.which("opa")


OPA_BINARY = _find_opa()

requires_opa = pytest.mark.skipif(
    OPA_BINARY is None,
    reason=(
        "no opa binary found - set OPAL_TEST_OPA_BINARY, OPAL_INLINE_OPA_EXEC_PATH, "
        "or put `opa` on PATH. Skipped rather than passed: without the binary this "
        "asserts nothing about whether OPA accepts the flags."
    ),
)


def _listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def _run_opa(args: Iterable[str]) -> str:
    """Start opa with these args and return what it printed.

    It listens on a free port of its own instead of the ``--addr`` in ``args``. A flag error
    makes opa exit at once. With good flags it listens, which it does only once it has taken
    every flag, and is killed then.
    """
    assert OPA_BINARY is not None, "run only by tests marked requires_opa"
    port = free_port()
    argv = [f"--addr=127.0.0.1:{port}" if a.startswith("--addr=") else a for a in args]
    proc = subprocess.Popen(
        [OPA_BINARY, *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + START_SECONDS
        while proc.poll() is None and not _listening(port):
            assert time.monotonic() < deadline, (
                f"opa neither exited nor listened in {START_SECONDS} s: {argv}"
            )
            time.sleep(0.05)
    finally:
        proc.kill()
        out, _ = proc.communicate()
    return out or ""


def _argv_for(options: OpaServerOptions) -> list[str]:
    """The production argv builder, not a replica of it."""
    return OpaRunner(options=options).get_arguments()


OPTION_CASES = {
    # the default production path: INLINE_OPA_CONFIG resolves to this
    "all_defaults": OpaServerOptions.model_validate({}),
    "constructed_empty": OpaServerOptions(),
    "explicit_log_level_str": OpaServerOptions(log_level="debug"),
    "explicit_log_level_enum": OpaServerOptions(log_level=LogLevel.debug),
    "explicit_authn_enum": OpaServerOptions(authentication=AuthenticationScheme.off),
    "explicit_authz_enum": OpaServerOptions(authorization=AuthorizationScheme.off),
    "explicit_authz_basic": OpaServerOptions(authorization=AuthorizationScheme.basic),
}


@requires_opa
@pytest.mark.parametrize("name", sorted(OPTION_CASES))
def test_real_opa_accepts_generated_argv(name: str) -> None:
    """Opa must not reject any flag OPAL generates."""
    argv = _argv_for(OPTION_CASES[name])

    output = _run_opa(argv)

    assert "invalid argument" not in output, (
        f"\nopa rejected a flag OPAL generated (case: {name}, python "
        f"{sys.version_info.major}.{sys.version_info.minor}).\n"
        f"  argv: {argv}\n"
        f"  opa:  {output.strip().splitlines()[0] if output.strip() else '<no output>'}\n\n"
        "An enum member surviving model_dump() renders as 'ClassName.member' in "
        "the f-string runner.py builds argv with."
    )


@requires_opa
def test_real_opa_rejects_the_regression_argv() -> None:
    """The control: prove the probe can actually tell the two apart.

    Without this, a probe that never detects anything would make every test
    above pass vacuously.
    """
    broken = [
        "run",
        "--server",
        "--addr=127.0.0.1:8181",
        "--authentication=AuthenticationScheme.off",
        "--authorization=AuthorizationScheme.off",
        "--log-level=LogLevel.info",
    ]

    output = _run_opa(broken)

    assert "invalid argument" in output, (
        "the probe did not detect a known-bad argv, so the assertions above "
        f"prove nothing. opa said: {output.strip()[:200]!r}"
    )
