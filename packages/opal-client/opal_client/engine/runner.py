import asyncio
import contextlib
import ipaddress
import json
import os
import re
import shutil
import signal
import ssl
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Coroutine
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self, override
from urllib.parse import urlsplit

import aiohttp
from opal_client.config import EngineLogFormat, opal_client_config
from opal_client.engine.logger import log_engine_output_opa, log_engine_output_simple
from opal_client.engine.options import (
    AuthenticationScheme,
    AuthorizationScheme,
    CedarServerOptions,
    LogLevel,
    OpaServerOptions,
)
from opal_common.http_utils import redact_sensitive_text, redact_url, redact_url_in_text
from opal_common.logger import logger
from opal_common.logging_utils.errors import describe_error
from tenacity import retry, wait_exponential

if TYPE_CHECKING:
    from types import TracebackType

    from opal_client.utils import SslContextKwargs
    from tenacity import RetryCallState

AsyncCallback = Callable[[], Awaitable[object]]

# A started engine is checked until it is healthy or ends: the waits between the checks
# double up to the longest one, and one ERROR says so when it is late.
_FIRST_HEALTH_CHECK_WAIT_SECONDS = 0.05
_LONGEST_HEALTH_CHECK_WAIT_SECONDS = 0.25
_LATE_ENGINE_SECONDS = 60

# An engine that ends with an error code is started again after a wait, which doubles up to
# the longest one. An engine that ran for longer than that is started again at once.
_LONGEST_RESTART_WAIT_SECONDS = 10
# So is one that a signal ended, or that ended with code 0. When it ends so again and again
# before it is healthy, each start after the second one waits this long.
_RESTART_WAIT_AFTER_SIGNALS_SECONDS = 0.5

# An engine that is stopped has this long to end before it is killed. OPA gives the requests it is
# answering up to 10 seconds, but a client that is stopped has to end within gunicorn's graceful
# timeout, and may have waited for the last updates first: see _LONGEST_LAST_WRITES_SECONDS in
# client.py. An engine that outlives its client runs on with no one to stop it.
_LONGEST_STOP_SECONDS = 8

# How long the client reads on after the engine ended. A process that the engine started, and that
# still runs, can hold the output open for good.
_LAST_OUTPUT_SECONDS = 1

# How much of an engine's error output the WARNING of its exit shows.
_MAX_ERROR_LINES = 10
_MAX_ERROR_LINE_LENGTH = 1000

# The Cedar agent's log lines are "<time> <level> <module> - <message>".
_CEDAR_LINE_BELOW_ERROR_RE = re.compile(r"\S+ +(TRACE|DEBUG|INFO|WARN) ")
# The first line of an error that OPA, the Cedar agent or their runtimes print.
_ERROR_START_RE = re.compile(r"(?i:error|fatal error|panic): |thread .* panicked at |\S+ +ERROR ")
# In a line of JSON: an escape to keep, or a new line in a string with the rest of that string.
_JSON_ESCAPE_OR_NEXT_LINES_RE = re.compile(r'(\\[^n])|\\n(?:[^"\\]|\\.)*')

# cedar-agent takes its auth token as the argument after ``-a``/``--authentication``.
_CREDENTIAL_VALUE_FLAGS = frozenset({"-a", "--authentication"})
_CREDENTIAL_FLAG_NAME_RE = re.compile(r"token|secret|password|passphrase", re.IGNORECASE)


def redact_engine_arguments(arguments: list[str]) -> list[str]:
    """Mask credential values in an engine command line, for logging only.

    Masks the argument after ``-a``/``--authentication`` or after any flag
    whose name matches ``_CREDENTIAL_FLAG_NAME_RE``, and the value of such a flag
    in ``--flag=value`` form. ``--authentication=<scheme>`` (OPA's form, whose
    value is a scheme name and not a credential) is left as is.
    """
    redacted = []
    mask_next = False
    for arg in arguments:
        if mask_next:
            redacted.append("***")
            mask_next = False
            continue
        flag, sep, _ = arg.partition("=")
        is_flag = flag.startswith("-")
        if is_flag and sep and _CREDENTIAL_FLAG_NAME_RE.search(flag):
            redacted.append(f"{flag}=***")
            continue
        redacted.append(arg)
        mask_next = (
            is_flag
            and not sep
            and (arg in _CREDENTIAL_VALUE_FLAGS or _CREDENTIAL_FLAG_NAME_RE.search(arg) is not None)
        )
    return redacted


# A variable whose name is one of these words, or ends in _<word> (case aside),
# is taken for a credential.
_SECRET_NAME_WORDS = (
    "KEY",
    "APIKEY",
    "TOKEN",
    "SECRET",
    "SECRETS",
    "CREDENTIAL",
    "CREDENTIALS",
    "JWT",
    "DSN",
    "CONNECTION_STRING",
)
# ...and so is one that ends in one of these, whatever comes before (PGPASSWORD)
_SECRET_NAME_ENDINGS = ("PASSWORD", "PASSWORDS", "PASSWD", "PASSPHRASE", "WEBHOOK_URL")
# ...or in _<suffix> ("PWD" alone is the working directory)
_SECRET_NAME_SUFFIXES = (
    "PW",
    "PAT",
    "AUTH",
    "PASS",
    "PWD",
    "KEYS",
    "TOKENS",
    "KEY_PEM",
    "SECRET_VALUE",
)
# ...or that starts with this (SECRET_KEY_BASE)
_SECRET_NAME_PREFIX = "SECRET_"  # noqa: S105  # a name prefix, not a secret
# ...and so are these names, which commonly hold credentials
_SECRET_NAMES = frozenset({"AUTHORIZATION", "DATABASE_URL", "REDIS_URI", "REDIS_URL"})
# A value in which the log redaction masks a URL's credential is a credential,
# except in the proxy variables, which OPA needs to reach its services.
_PROXY_NAMES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})


def _looks_like_a_secret(name: str, value: str) -> bool:
    upper = name.upper()
    if upper in _SECRET_NAMES:
        return True
    if any(upper == word or upper.endswith(f"_{word}") for word in _SECRET_NAME_WORDS):
        return True
    if upper.endswith(_SECRET_NAME_ENDINGS):
        return True
    if any(upper.endswith(f"_{suffix}") for suffix in _SECRET_NAME_SUFFIXES):
        return True
    if upper.startswith(_SECRET_NAME_PREFIX):
        return True
    return upper not in _PROXY_NAMES and redact_url_in_text(value) != value


def _withheld_from_engine(name: str, value: str) -> bool:
    return name.startswith("OPAL_") or _looks_like_a_secret(name, value)


def engine_environment() -> dict[str, str]:
    """The environment the inline policy engine runs with.

    It is the client's own environment without the OPAL_* variables, which
    hold OPAL's settings and credentials (``OPAL_CLIENT_TOKEN``,
    ``OPAL_POLICY_STORE_AUTH_TOKEN``...), and without the variables that
    look like credentials, case aside:

    - a name that is, or ends in ``_`` and, KEY, APIKEY, TOKEN, SECRET(S),
      CREDENTIAL(S), JWT, DSN or CONNECTION_STRING (``PDP_API_KEY``,
      ``AWS_SECRET_ACCESS_KEY``, ``SENTRY_DSN``);
    - a name that ends in PASSWORD(S), PASSWD, PASSPHRASE or WEBHOOK_URL,
      whatever comes before (``PGPASSWORD``, ``SLACK_WEBHOOK_URL``);
    - a name that ends in _PW, _PAT, _AUTH, _PASS, _PWD, _KEYS, _TOKENS,
      _KEY_PEM or _SECRET_VALUE (``LDAP_BIND_PW``);
    - a name that starts with SECRET_ (``SECRET_KEY_BASE``);
    - AUTHORIZATION, DATABASE_URL, REDIS_URI and REDIS_URL;
    - a value holding a URL that carries a credential, as the log redaction
      (``redact_url_in_text``) finds it: userinfo (``scheme://user:password@``,
      ``scheme://token@``, ``user:password@host:path``) or a credential-named
      parameter (``?token=``, ``&sig=``, ``;password=``...), except in
      HTTP_PROXY, HTTPS_PROXY, ALL_PROXY and NO_PROXY, which OPA needs to
      reach its services.

    OPA exposes its environment to policies (``opa.runtime().env``) and so
    to anyone who may query it. A name listed in
    OPAL_INLINE_ENGINE_ENV_PASSTHROUGH is kept anyway, and so is everything
    else (``PATH``, proxies, ``GO*``, ``AWS_ACCESS_KEY_ID``, the path in
    ``PGPASSFILE``...).
    """
    passthrough = set(opal_client_config.INLINE_ENGINE_ENV_PASSTHROUGH)
    return {
        name: value
        for name, value in os.environ.items()
        if name in passthrough or not _withheld_from_engine(name, value)
    }


def _log_withheld_secret_names(environment: dict[str, str]) -> None:
    withheld = sorted(
        name for name in os.environ if name not in environment and not name.startswith("OPAL_")
    )
    if withheld:
        logger.info(
            "The inline policy engine runs without these variables, which look like "
            "credentials: {names}. List any it needs in "
            "OPAL_INLINE_ENGINE_ENV_PASSTHROUGH.",
            names=", ".join(withheld),
        )


def listens_beyond_loopback(addr: str) -> bool:
    """Whether an engine listening address can be reached from other hosts.

    Takes the forms OPA and the Cedar agent accept: ``[host]:port``, with an
    optional ``http://``/``https://`` scheme, or ``unix://<path>``. An empty
    host means every interface. A host name other than ``localhost`` counts
    as reachable, and so does an address that cannot be parsed.
    """
    scheme, sep, rest = addr.partition("://")
    if not sep:
        scheme, rest = "", addr
    if scheme == "unix":
        return False
    try:
        host = urlsplit(f"//{rest}").hostname
    except ValueError:
        return True
    if host is None or not host:
        return True
    if host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _listening_port(addr: str, default: int) -> int:
    rest = addr.partition("://")[2] or addr
    try:
        return urlsplit(f"//{rest}").port or default
    except ValueError:
        return default


def _policy_store_ssl_kwargs() -> SslContextKwargs:
    """The ``ssl`` argument of a request to OPA, from the settings OpaClient's requests use."""
    config = opal_client_config
    if not config.POLICY_STORE_TLS_CA:
        return {}
    context = ssl.create_default_context(cafile=config.POLICY_STORE_TLS_CA)
    cert, key = config.POLICY_STORE_TLS_CLIENT_CERT, config.POLICY_STORE_TLS_CLIENT_KEY
    if cert and key:
        context.load_cert_chain(certfile=cert, keyfile=key)
    return {"ssl": context}


class EngineStartRefusedError(Exception):
    """A healthy engine is not safe to use (see check_started_engine)."""


class _EngineExitError(Exception):
    """The engine ended by itself, with this return code. The exit is logged already."""

    def __init__(self, return_code: int) -> None:
        super().__init__(return_code)
        self.return_code = return_code


def _is_log_line_below_error(line: str) -> bool:
    if line.startswith("{"):
        try:
            # the input of a query, which OPA can log, may hold a longer integer than int() takes
            level = json.loads(line, parse_int=str).get("level")
        except RecursionError:
            return True  # only the input or the result of a query nests so deep
        except ValueError:
            return False
        return level not in ("error", "fatal", "panic")
    return _CEDAR_LINE_BELOW_ERROR_RE.match(line) is not None


class _EngineErrors:
    """What one run of the engine printed that may say why it ended, for one log line.

    It leaves out the engine's log below the level error, and each indented
    line: the source line a Rego error quotes, which may hold a token, a flag
    in the usage text, a stack frame. In a log line, which is JSON, that source
    line follows the error in the message, so only the first line of a string
    is kept.
    """

    def __init__(self) -> None:
        self._lines: list[str] = []

    def add(self, output: bytes) -> None:
        line = output.decode(errors="replace").rstrip()
        if not line or line[0].isspace() or _is_log_line_below_error(line):
            return
        if len(self._lines) == _MAX_ERROR_LINES:
            if not line.startswith("{") and _ERROR_START_RE.match(line) is None:
                return  # the rest of an error shown already, such as a stack trace
            self._lines.clear()
        if line.startswith("{"):
            line = _JSON_ESCAPE_OR_NEXT_LINES_RE.sub(r"\1", line)
        self._lines.append(line[:_MAX_ERROR_LINE_LENGTH])

    @override
    def __str__(self) -> str:
        return redact_sensitive_text(" | ".join(self._lines))


_wait_after_error = wait_exponential(multiplier=0.5, max=_LONGEST_RESTART_WAIT_SECONDS)


def _wait_before_restart(retry_state: RetryCallState) -> float:
    """The seconds until an engine that could not be run, or soon ended, is started again."""
    error = retry_state.outcome.exception() if retry_state.outcome is not None else None
    if not isinstance(error, _EngineExitError) or error.return_code > 0:
        return _wait_after_error(retry_state)
    return 0 if retry_state.attempt_number == 1 else _RESTART_WAIT_AFTER_SIGNALS_SECONDS


def _log_failed_run(retry_state: RetryCallState) -> None:
    """Logs why the engine could not be run, unless its exit is logged already."""
    error = retry_state.outcome.exception() if retry_state.outcome is not None else None
    if error is None or isinstance(error, _EngineExitError):
        return
    logger.error(
        "Could not run the policy engine: {err}. Trying again in {wait:.1f} seconds",
        err=describe_error(error),
        wait=retry_state.upcoming_sleep,
    )


def _signal_engine(process: asyncio.subprocess.Process, number: signal.Signals) -> None:
    """Signals each process of the engine, such as a start script and the OPA that it runs."""
    # None is left, or, on macOS, only such as have just ended
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, number)


class PolicyEngineRunner(ABC):
    """Runs the policy engine in a supervised subprocess.

    - if the process fails, the runner will restart the process.
    - The runner can register callbacks on the lifecycle of OPA,
    making it easy to keep the policy engine cache hydrated (up-to-date).
    - The runner can pipe the logs of the process into OPAL logger.
    """

    def __init__(
        self,
        piped_logs_format: EngineLogFormat = EngineLogFormat.NONE,
    ) -> None:
        self._process: asyncio.subprocess.Process | None = None
        # Set while no engine is being started, runs or is being stopped
        self._no_engine = asyncio.Event()
        self._no_engine.set()
        self._should_stop: asyncio.Event | None = None
        self._run_task: asyncio.Task[None] | None = None
        # the tasks the runner starts and does not wait for, kept until done
        self._background_tasks: set[asyncio.Task[object]] = set()
        # those of them that wait until a started engine is healthy
        self._health_checks: set[asyncio.Task[object]] = set()
        self._on_process_initial_start_callbacks: list[AsyncCallback] = []
        self._on_process_restart_callbacks: list[AsyncCallback] = []
        self._before_process_restart_callbacks: list[Callable[[], None]] = []
        self._process_was_never_up_before = True
        self._piped_logs_format = piped_logs_format
        # Event that signals when the engine process is fully up **and** healthy.
        # It will be awaited by context-managers (__aenter__) so callers only
        # proceed once the underlying policy engine is ready to accept
        # requests.
        self._engine_ready: asyncio.Event = asyncio.Event()
        # The last engine that was healthy
        self._healthy_process: asyncio.subprocess.Process | None = None
        # Set when the runner is stopped, also before its engine was ready.
        self._engine_stopped: asyncio.Event = asyncio.Event()
        self._engine_errors = _EngineErrors()
        # Why the last health check that failed did
        self._last_check_failure = ""

    @abstractmethod
    def get_executable_path(self) -> str:
        """The path of the policy engine's executable."""
        raise NotImplementedError

    @abstractmethod
    def get_arguments(self) -> list[str]:
        """The command line arguments the policy engine runs with."""
        raise NotImplementedError

    def get_environment(self) -> dict[str, str]:
        """The environment the engine process runs with (see engine_environment)."""
        return engine_environment()

    async def check_started_engine(self) -> None:  # noqa: B027  # an optional hook, a no-op here
        """Checks that an engine that reports healthy is safe to use.

        After any other error than the one below, the health of the engine is
        checked again, and then this.

        Raises:
            EngineStartRefusedError: if it is not; the runner then logs an ERROR,
                stops the engine and starts nothing that depends on it.
        """

    @abstractmethod
    async def health_check(self) -> bool:
        """Performs a health check on the policy engine.

        Returns:
            bool: True if the engine is healthy and ready to accept requests, False otherwise.
        """
        raise NotImplementedError

    async def __aenter__(self) -> Self:
        # Launch the supervised engine process.
        self.start()

        # Wait until the engine process signals it is healthy and ready.
        # The signal is set from within the runner loop once a successful
        # health-check completes, unless the runner is stopped first, as when
        # check_started_engine refuses the engine.
        ready = asyncio.ensure_future(self._engine_ready.wait())
        stopped = asyncio.ensure_future(self._engine_stopped.wait())
        try:
            await asyncio.wait({ready, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
            stopped.cancel()

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    def start(self) -> None:
        """Starts the runner task, and launches the OPA subprocess."""
        # Make sure the ready flag is cleared before launching a fresh
        # engine instance so that callers do not receive a stale ready
        # signal from a previous run.
        self._engine_ready.clear()
        self._engine_stopped.clear()
        logger.info("Launching engine runner")
        self._run_task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stops the runner task, and returns once the engine has ended."""
        should_stop = self._init_events()
        if not should_stop.is_set():
            logger.info("Stopping policy engine runner")
            should_stop.set()
            # the check that refuses an engine stops the runner itself
            for health_check in self._health_checks - {asyncio.current_task()}:
                health_check.cancel()

        if self._run_task is not None:
            await asyncio.shield(self._run_task)
        self._run_task = None
        self._engine_stopped.set()

    async def wait_until_done(self) -> None:
        """Waits until the engine runner task is complete.

        this is great when using engine runner as a context manager.
        """
        if self._run_task is not None:
            await asyncio.shield(self._run_task)

    async def _run(self) -> None:
        should_stop = self._init_events()
        stopped = asyncio.create_task(should_stop.wait())
        while not should_stop.is_set():
            run = self._start_background_task(self._run_process_until_terminated())
            await asyncio.wait({run, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if run.done():
                await run
                continue
            await self._no_engine.wait()
            run.cancel()  # it waits to start the engine again, unless it is done
            await asyncio.wait({run})

    async def pipe_logs(self) -> None:
        """Reads the engine's output until it ends.

        Each line is logged in the runner's format (none logs nothing), and the
        errors are kept for the log line of the engine's exit.
        """
        process = self._process
        if process is None or process.stdout is None or process.stderr is None:
            msg = "The logs of a policy engine started with piped output only can be piped"
            raise RuntimeError(msg)
        self._engine_panicked = False

        async def _pipe_logs_stream(stream: asyncio.StreamReader) -> None:
            line = b""
            while True:
                try:
                    line += await stream.readuntil(b"\n")
                except asyncio.exceptions.IncompleteReadError as e:
                    line += e.partial
                except asyncio.exceptions.LimitOverrunError as e:
                    # No new line yet but buffer limit exceeded, read what's available and try again
                    line += await stream.readexactly(e.consumed)
                    continue

                if not line:
                    break  # EOF, process terminated

                panic_detected = await self._take_log_line(line)
                if not self._engine_panicked and panic_detected:
                    self._engine_panicked = True
                    # Terminate to prevent Engine from hanging,
                    # but keep streaming logs til it actually dies (for full stack trace etc.)
                    logger.info("Stopping policy engine")
                    if process.returncode is None:
                        _signal_engine(process, signal.SIGTERM)

                line = b""

        await asyncio.gather(
            *[
                _pipe_logs_stream(process.stdout),
                _pipe_logs_stream(process.stderr),
            ]
        )
        if self._engine_panicked:
            logger.error("restart policy engine due to a detected panic")

    async def _take_log_line(self, line: bytes) -> bool:
        """Keeps the errors in a line of the engine's output, and logs it in the runner's format.

        No line may end the reading, since the engine stops answering once its output is full.

        Returns:
            True if the engine panicked.
        """
        try:
            self._engine_errors.add(line)
            # a panic restarts the engine only in the formats that log its output
            return self._piped_logs_format != EngineLogFormat.NONE and await self.handle_log_line(
                line
            )
        except Exception as e:  # noqa: BLE001  # whatever it is, the next line is read
            logger.error(  # noqa: TRY400  # one line for each line of the engine
                "Could not handle a line of the policy engine's output: {err}",
                err=describe_error(e),
            )
            return False

    async def handle_log_line(self, line: bytes) -> bool:
        """Handles a single line of log from the engine process.

        returns True if the engine panicked.
        """
        raise NotImplementedError

    @retry(wait=_wait_before_restart, before_sleep=_log_failed_run)
    async def _run_process_until_terminated(self) -> None:
        """This function runs the policy engine as a subprocess.

        it returns only when the process terminates, and runs it again after a
        wait when it could not be started, or soon ended with an error or before
        it was healthy.
        """
        executable_path = self.get_executable_path()
        arguments = self.get_arguments()
        environment = self.get_environment()
        _log_withheld_secret_names(environment)
        logged_arguments = " ".join(redact_engine_arguments(arguments))
        self._tell_that_the_engine_is_gone()
        logger.info("Running policy engine inline: {} {}", executable_path, logged_arguments)
        self._no_engine.clear()
        try:
            process = await self._start_process(executable_path, arguments, environment)
            self._process = process
            self._engine_errors = _EngineErrors()
            started_at = time.monotonic()
            if not self._init_events().is_set():
                self._start_health_check(process)
            await self._wait_for_engine_end(process)
        finally:
            self._no_engine.set()

        return_code = process.returncode
        if return_code is None:
            logger.error(
                "The policy engine still runs after its SIGKILL, as process {pid}", pid=process.pid
            )
            return
        if self._init_events().is_set():
            logger.info("Policy engine exited with return code: {}", return_code)
            return
        errors = str(self._engine_errors) if return_code > 0 else ""
        logger.warning(
            "Policy engine exited with return code: {code}{errors}",
            code=return_code,
            errors=f". Its errors: {errors}" if errors else "",
        )
        self._tell_that_the_engine_is_gone()  # now, as it may start again only after a wait
        if time.monotonic() - started_at >= _LONGEST_RESTART_WAIT_SECONDS:
            return
        if return_code > 0 or self._healthy_process is not process:
            raise _EngineExitError(return_code)

    async def _start_process(
        self, executable_path: str, arguments: list[str], environment: dict[str, str]
    ) -> asyncio.subprocess.Process:
        """Starts the engine as the leader of a process group, with its output piped."""
        return await asyncio.create_subprocess_exec(
            executable_path,
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=environment,
        )

    async def _wait_for_engine_end(self, process: asyncio.subprocess.Process) -> None:
        """Reads the engine's output until the engine ends, and ends it once the runner is stopped.

        No process that the engine started runs on either, also when this raises or is cancelled.
        """
        ended = asyncio.create_task(process.wait())
        output = asyncio.create_task(self.pipe_logs())
        stopped = asyncio.create_task(self._init_events().wait())
        try:
            await asyncio.wait({ended, output, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if output.done():
                output.result()  # an engine whose output is not read would hang
                await asyncio.wait({ended, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if ended.done():
                await asyncio.wait({output}, timeout=_LAST_OUTPUT_SECONDS)
            if not ended.done() or not output.done():
                logger.info("Stopping policy engine")
                _signal_engine(process, signal.SIGTERM)
                _, running = await asyncio.wait({ended, output}, timeout=_LONGEST_STOP_SECONDS)
                if running:
                    logger.warning(
                        "The policy engine, or a process that it started, did not end within "
                        "{seconds} seconds of its SIGTERM: killing it",
                        seconds=_LONGEST_STOP_SECONDS,
                    )
        finally:
            _signal_engine(process, signal.SIGKILL)
            # not the task above, which the end of the event loop cancels too
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=_LONGEST_STOP_SECONDS)
            for task in (ended, output, stopped):
                task.cancel()
            await asyncio.wait({ended, output, stopped})

    def _start_health_check(self, process: asyncio.subprocess.Process) -> None:
        # After the process is up, we also want to make sure the
        # engine reports as healthy before we continue. We run the health
        # check in the background and set an event, so __aenter__ can await it.
        async def _set_ready_when_healthy() -> None:
            try:
                await self._wait_for_engine_health(process)
            except EngineStartRefusedError as e:
                logger.error(  # noqa: TRY400  # a refusal, whose message says it all
                    "Stopping the policy engine: {reason}", reason=str(e)
                )
                await self.stop()
            except Exception as e:  # noqa: BLE001  # logged; the engine is checked again at its next start
                logger.error(  # noqa: TRY400  # repeats at each restart of the engine: one line per start
                    "Engine failed health check: {err}", err=e
                )
            else:
                self._healthy_process = process
                self._engine_ready.set()
                # Now that the engine is confirmed healthy, run the
                # lifecycle callbacks (initial start or rehydration).
                await self._run_start_callbacks()

        health_check = self._start_background_task(_set_ready_when_healthy())
        self._health_checks.add(health_check)
        health_check.add_done_callback(self._health_checks.discard)

    def register_process_initial_start_callbacks(self, callbacks: list[AsyncCallback]) -> None:
        """Register a callback to run when OPA is started the first time."""
        self._on_process_initial_start_callbacks.extend(callbacks)

    def register_process_restart_callbacks(self, callbacks: list[AsyncCallback]) -> None:
        """Register a callback to run when OPA is restarted.

        i.e: OPA was already up, then got terminated, and now is up again.

        this is most often used to keep OPA's cache (policy and data)
        up-to-date, since OPA is started without policy or data. With
        empty cache, OPA cannot evaluate authorization queries
        correctly.
        """
        self._on_process_restart_callbacks.extend(callbacks)

    def register_before_process_restart_callbacks(
        self, callbacks: list[Callable[[], None]]
    ) -> None:
        """Register a function to call before an engine that was up is started again.

        It is called when the engine has ended by itself, and at each new start.
        The new engine is empty until the restart callbacks refill it. The
        functions are not async, so they are done before it can answer.
        """
        self._before_process_restart_callbacks.extend(callbacks)

    def _tell_that_the_engine_is_gone(self) -> None:
        if not self._process_was_never_up_before:
            for callback in self._before_process_restart_callbacks:
                callback()

    async def _run_start_callbacks(self) -> None:
        """Runs callbacks once a started engine is healthy."""
        if self._process_was_never_up_before:
            # no need to rehydrate the first time
            self._process_was_never_up_before = False
            logger.info("Running policy engine initial start callbacks")
            self._start_background_task(
                self._run_callbacks(self._on_process_initial_start_callbacks)
            )
        else:
            logger.info("Running policy engine rehydration callbacks")
            self._start_background_task(self._run_callbacks(self._on_process_restart_callbacks))

    def _start_background_task(
        self, coroutine: Coroutine[Any, Any, object]
    ) -> asyncio.Task[object]:
        """Runs the coroutine in a task the runner keeps a reference to until it is done."""
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _wait_for_engine_health(self, process: asyncio.subprocess.Process) -> None:
        """Checks the engine that runs as ``process`` until it is healthy and safe to use.

        Raises:
            RuntimeError: if the engine ended first. Its next start is checked anew.
            EngineStartRefusedError: if the engine is not safe to use.
        """
        wait = _FIRST_HEALTH_CHECK_WAIT_SECONDS
        late_at = time.monotonic() + _LATE_ENGINE_SECONDS
        is_late = False
        logger.debug("Checking policy engine health...")
        while not await self._is_healthy_and_safe():
            if not is_late and time.monotonic() >= late_at:
                is_late = True
                logger.error(
                    "The policy engine is not healthy after {seconds} seconds, and gets no "
                    "policy or data until it is. Checking on, for as long as it runs.{failure}",
                    seconds=_LATE_ENGINE_SECONDS,
                    failure=f" The last check: {self._last_check_failure}"
                    if self._last_check_failure
                    else "",
                )
            await asyncio.sleep(wait)
            wait = min(wait * 2, _LONGEST_HEALTH_CHECK_WAIT_SECONDS)
            if process.returncode is not None:
                msg = "it ended before it was healthy"
                raise RuntimeError(msg)
        logger.info("Policy engine is healthy and ready")

    async def _is_healthy_and_safe(self) -> bool:
        if not await self.health_check():
            return False
        try:
            await self.check_started_engine()
        except EngineStartRefusedError:
            raise
        except Exception as e:  # noqa: BLE001  # it did not tell whether the engine is safe to use
            self._last_check_failure = describe_error(e)
            return False
        return True

    async def _run_callbacks(self, callbacks: list[AsyncCallback]) -> list[object]:
        return await asyncio.gather(*(callback() for callback in callbacks))

    def _init_events(self) -> asyncio.Event:
        if self._should_stop is None:
            self._should_stop = asyncio.Event()
        return self._should_stop


class OpaRunner(PolicyEngineRunner):
    """Runs OPA in a supervised subprocess."""

    PANIC_DETECTION_SUBSTRINGS: ClassVar[list[bytes]] = [b"go/src/runtime/panic.go"]
    # the package of engine/healthcheck/opal.rego
    _ALLOW_HEALTH_CHECK_POLICY = "server.apis.policy.allowed_packages={system.opal}"

    def __init__(
        self,
        options: OpaServerOptions | None = None,
        piped_logs_format: EngineLogFormat = EngineLogFormat.NONE,
    ) -> None:
        super().__init__(piped_logs_format)
        self._options = options or OpaServerOptions()
        self._warn_if_open_to_others()

    def _warn_if_open_to_others(self) -> None:
        """Logs a WARNING when OPA will serve anyone who can reach it.

        OPA checks callers only with ``authorization=basic`` (a
        ``system.authz`` policy) or, where it serves TLS, with
        ``authentication=tls`` (client certificates). It serves plain HTTP
        without a certificate and its key, and on an ``http://`` address.
        ``authentication=token`` alone checks nothing.
        """
        options = self._options
        if options.authorization == AuthorizationScheme.basic:
            return
        checks_certificates = (
            options.authentication == AuthenticationScheme.tls
            and bool(options.tls_cert_file)
            and bool(options.tls_private_key_file)
        )
        open_addresses = [
            addr
            for addr in options.addr.split(",")
            if listens_beyond_loopback(addr)
            and (not checks_certificates or addr.lower().startswith("http://"))
        ]
        if not open_addresses:
            return
        logger.warning(
            "Inline OPA listens on {addr} with authorization off, so it accepts "
            "requests from anyone who can reach it: they can read and change its "
            "policies and data. If only this host queries OPA, set "
            'OPAL_INLINE_OPA_CONFIG\'s "addr" to "127.0.0.1:{port}". Otherwise turn on '
            'OPA\'s token check: "authentication": "token", "authorization": "basic" '
            'and a system.authz policy in "files" in OPAL_INLINE_OPA_CONFIG, and the '
            "same token in OPAL_POLICY_STORE_AUTH_TOKEN with "
            "OPAL_POLICY_STORE_AUTH_TYPE=token (see the OPA runner parameters docs).",
            addr=", ".join(open_addresses),
            port=_listening_port(open_addresses[0], 8181),
        )

    @override
    async def handle_log_line(self, line: bytes) -> bool:
        await log_engine_output_opa(line, self._piped_logs_format)
        return any(substr in line for substr in self.PANIC_DETECTION_SUBSTRINGS)

    @override
    async def health_check(self) -> bool:
        """Performs a health check on the OPA server by calling its health endpoint."""
        health_url = f"{opal_client_config.POLICY_STORE_URL}/health"
        try:
            timeout_seconds = opal_client_config.POLICY_STORE_CONN_RETRY.wait_time
            timeout = aiohttp.ClientTimeout(total=timeout_seconds)
            async with (
                aiohttp.ClientSession(trust_env=True, timeout=timeout) as session,
                session.get(health_url, **_policy_store_ssl_kwargs()) as response,
            ):
                if response.status == HTTPStatus.OK:
                    return True
                failure = f"answered {response.status}"
        except Exception as e:  # noqa: BLE001  # any failure means not healthy
            failure = describe_error(e)
        self._last_check_failure = f"{redact_url(health_url)}: {failure}"
        logger.debug("OPA health check failed: {}", self._last_check_failure)
        return False

    @override
    def get_executable_path(self) -> str:
        if opal_client_config.INLINE_OPA_EXEC_PATH:
            return opal_client_config.INLINE_OPA_EXEC_PATH
        logger.warning(
            "OPA executable path not set, looking for 'opa' binary in system PATH. "
            "It is recommended to set the INLINE_OPA_EXEC_PATH configuration."
        )
        path = shutil.which("opa")
        if path is None:
            msg = "OPA executable not found in PATH"
            raise FileNotFoundError(msg)
        return path

    @override
    def get_arguments(self) -> list[str]:
        args = ["run", "--server"]
        opts = self._options.get_cli_options_dict()

        # Check if v0 compatibility mode should be enabled
        # Either the top-level OPAL_OPA_V0_COMPAT setting or the inline OPA config v0_compatible
        # setting
        v0_compatible_enabled = opal_client_config.OPA_V0_COMPAT or self._options.v0_compatible

        # If v0 compatibility is enabled, add the --v0-compatible flag
        if v0_compatible_enabled:
            args.append("--v0-compatible")

        if self._piped_logs_format == EngineLogFormat.NONE:
            # Below this level OPA writes lines for each request, which nobody would see.
            opts["--log-level"] = LogLevel.error.value

        args.extend(f"{k}={v}" for k, v in opts.items())
        if self._options.files is not None:
            args.extend(self._options.files)

        return args

    @override
    def get_environment(self) -> dict[str, str]:
        """The engine's environment, with the setting that lets OPA take the health check policy.

        From 1.23.3 on, OPA refuses a module in a ``system`` package on its Policy API unless its
        configuration allows the package: whoever may write policies could otherwise replace
        OPA's own authorization policy. OPA reads the setting from OPA_RUN_SET, next to the
        operator's own there, which a ``--set`` argument would turn off.
        """
        environment = super().get_environment()
        if (
            opal_client_config.OPA_HEALTH_CHECK_POLICY_ENABLED
            and not self._operator_allows_packages(environment)
        ):
            settings = environment.get("OPA_RUN_SET")
            environment["OPA_RUN_SET"] = ",".join(
                filter(None, [settings, self._ALLOW_HEALTH_CHECK_POLICY])
            )
        return environment

    def _operator_allows_packages(self, environment: dict[str, str]) -> bool:
        """Whether OPA is given a list of allowed packages already, which another would replace."""
        if "allowed_packages" in environment.get("OPA_RUN_SET", ""):
            return True
        config_file = self._options.config_file or environment.get("OPA_RUN_CONFIG_FILE", "")
        if not config_file:
            return False
        try:
            return "allowed_packages" in Path(config_file).read_text(errors="replace")
        except OSError:
            return False  # OPA does not start without the file, and says so

    @staticmethod
    def setup_opa_runner(
        options: OpaServerOptions | None = None,
        piped_logs_format: EngineLogFormat = EngineLogFormat.NONE,
        initial_start_callbacks: list[AsyncCallback] | None = None,
        rehydration_callbacks: list[AsyncCallback] | None = None,
    ) -> OpaRunner:
        """Factory for OpaRunner, accept optional callbacks to run in certain lifecycle events.

        Initial Start Callbacks:
            The first time we start the engine, we might want to do certain actions (like launch
            tasks) that are dependent on the policy store being up (such as PolicyUpdater,
            DataUpdater).

        Rehydration Callbacks:
            when the engine restarts, its cache is clean, and it does not have the state necessary
            to handle authorization queries. therefore it is necessary that we rehydrate the
            cache with fresh state fetched from the server.
        """
        opa_runner = OpaRunner(options=options, piped_logs_format=piped_logs_format)
        if initial_start_callbacks is not None:
            opa_runner.register_process_initial_start_callbacks(initial_start_callbacks)
        if rehydration_callbacks is not None:
            opa_runner.register_process_restart_callbacks(rehydration_callbacks)
        return opa_runner


class CedarRunner(PolicyEngineRunner):
    """Runs the Cedar agent in a supervised subprocess."""

    def __init__(
        self,
        options: CedarServerOptions | None = None,
        piped_logs_format: EngineLogFormat = EngineLogFormat.NONE,
    ) -> None:
        super().__init__(piped_logs_format)
        self._options = options or CedarServerOptions()
        self._warn_if_open_to_others()

    def _warn_if_open_to_others(self) -> None:
        """Logs a WARNING when the Cedar agent will serve anyone who can reach it."""
        options = self._options
        if options.authentication == AuthenticationScheme.token:
            return
        if not listens_beyond_loopback(options.addr):
            return
        logger.warning(
            "Inline Cedar agent listens on {addr} with authentication off, so it "
            "accepts requests from anyone who can reach it: they can read and change "
            "its policies and data. If only this host queries it, set "
            'OPAL_INLINE_CEDAR_CONFIG\'s "addr" to "127.0.0.1:{port}". Otherwise set '
            '"authentication": "token" and "authentication_token" there, and the same '
            "token in OPAL_POLICY_STORE_AUTH_TOKEN with OPAL_POLICY_STORE_AUTH_TYPE=token.",
            addr=options.addr,
            port=_listening_port(options.addr, 8180),
        )

    @override
    def get_executable_path(self) -> str:
        if opal_client_config.INLINE_CEDAR_EXEC_PATH:
            return opal_client_config.INLINE_CEDAR_EXEC_PATH
        logger.warning(
            "Cedar executable path not set, looking for 'cedar-agent' binary in system PATH. "
            "It is recommended to set the INLINE_CEDAR_EXEC_PATH configuration."
        )
        path = shutil.which("cedar-agent")
        if path is None:
            msg = "Cedar agent executable not found in PATH"
            raise FileNotFoundError(msg)
        return path

    @override
    def get_arguments(self) -> list[str]:
        return list(self._options.get_args())

    @override
    def get_environment(self) -> dict[str, str]:
        return {**engine_environment(), **self._options.get_env()}

    @override
    async def check_started_engine(self) -> None:
        """With token authentication, checks that the agent enforces it.

        The token reaches cedar-agent in CEDAR_AGENT_AUTHENTICATION. An
        agent older than 0.1.4 does not read it, and one up to 0.2.2 drops
        it when another CEDAR_AGENT_* variable does not parse; either way it
        would serve anyone. A request without the token must be refused.
        """
        if not self._options.get_env():
            return
        url = f"{opal_client_config.POLICY_STORE_URL}/v1/policies"
        timeout = aiohttp.ClientTimeout(total=opal_client_config.POLICY_STORE_CONN_RETRY.wait_time)
        try:
            async with (
                aiohttp.ClientSession(trust_env=True, timeout=timeout) as session,
                session.get(url) as response,
            ):
                status = response.status
        except Exception as e:
            msg = (
                f"could not check that cedar-agent requires its token at "
                f"{redact_url(url)}: {describe_error(e)}"
            )
            raise RuntimeError(msg) from e
        if status in (401, 403):
            return
        msg = (
            f"cedar-agent answered {status} to a request without its token at "
            f"{redact_url(url)}, so it does not enforce the token given in "
            "CEDAR_AGENT_AUTHENTICATION. cedar-agent reads that variable from 0.1.4 on; up to "
            "0.2.2 it ignores every CEDAR_AGENT_* variable when one of them does not parse, and "
            "0.3.0 does not start then."
        )
        raise EngineStartRefusedError(msg)

    @override
    async def health_check(self) -> bool:
        """Performs a health check on the Cedar agent by calling its health endpoint."""
        health_url = f"{opal_client_config.POLICY_STORE_URL}/v1/"
        try:
            timeout_seconds = opal_client_config.POLICY_STORE_CONN_RETRY.wait_time
            timeout = aiohttp.ClientTimeout(total=timeout_seconds)
            async with (
                aiohttp.ClientSession(trust_env=True, timeout=timeout) as session,
                session.get(health_url) as response,
            ):
                if response.status in [200, 204]:
                    return True
                failure = f"answered {response.status}"
        except Exception as e:  # noqa: BLE001  # any failure means not healthy
            failure = describe_error(e)
        self._last_check_failure = f"{redact_url(health_url)}: {failure}"
        logger.debug("Cedar health check failed: {}", self._last_check_failure)
        return False

    @staticmethod
    def setup_cedar_runner(
        options: CedarServerOptions | None = None,
        piped_logs_format: EngineLogFormat = EngineLogFormat.NONE,
        initial_start_callbacks: list[AsyncCallback] | None = None,
        rehydration_callbacks: list[AsyncCallback] | None = None,
    ) -> CedarRunner:
        """Factory for CedarRunner, accept optional callbacks to run in certain lifecycle events.

        Initial Start Callbacks:
            The first time we start the engine, we might want to do certain actions (like launch
            tasks) that are dependent on the policy store being up (such as PolicyUpdater,
            DataUpdater).

        Rehydration Callbacks:
            when the engine restarts, its cache is clean and it does not have the state necessary
            to handle authorization queries. therefore it is necessary that we rehydrate the
            cache with fresh state fetched from the server.
        """
        cedar_runner = CedarRunner(options=options, piped_logs_format=piped_logs_format)

        if initial_start_callbacks is not None:
            cedar_runner.register_process_initial_start_callbacks(initial_start_callbacks)

        if rehydration_callbacks is not None:
            cedar_runner.register_process_restart_callbacks(rehydration_callbacks)

        return cedar_runner

    @override
    async def handle_log_line(self, line: bytes) -> bool:
        await log_engine_output_simple(line)

        return False
