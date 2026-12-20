#!/usr/bin/env python3
"""Check that the OPAL packages run on the oldest dependencies they declare.

``check_floors.py`` installs opal-common, opal-client and opal-server, each in an environment of its
own, with every dependency of its pyproject.toml at the lowest version the range admits. There it
imports every module that the wheels hold, which leaves out the tests, and runs
``opal-client --help`` and ``opal-server --help``. Code that needs a newer version of a dependency
than the range asks for fails here: raise the floor of the range. It finds what stops an import or
the command line; a call that only a newer version takes, made later, is not found.

Each package is checked on its own, not on the floor tree of vuln.sh, which resolves the three
together: there, a higher floor in one package's file hides one that is too low in another's.
opal-client and opal-server install opal-common, so its ranges are resolved with theirs. uv takes
only direct requirements at their floor (lowest-direct), and a wheel's own requirements are not, so
the ranges are passed by themselves (package_ranges.py) and the wheels follow with --no-deps.

It takes no argument and runs the same way on any clone. It needs the network: it downloads uv with
fetch-tool.sh, and the dependencies from PyPI, from wheels only. Everything it prints is inside a
stop-commands block, so that no tool output can issue a workflow command, and what it runs does not
see GH_TOKEN and GITHUB_TOKEN.

Exit codes: 0 when everything imports and runs; 1 when a module or a command fails, or when an entry
of KNOWN_FAILURES is not needed; 2 when the check did not run, such as when no versions satisfy the
ranges.
"""

import dataclasses
import importlib
import json
import os
import secrets
import subprocess
import sys
import sysconfig
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[2]
# Each package, with the packages of this repository that its installation brings.
INSTALLS = {
    "opal-common": ("opal-common",),
    "opal-client": ("opal-common", "opal-client"),
    "opal-server": ("opal-common", "opal-server"),
}
COMMANDS = ("opal-client", "opal-server")
IMPORT_MODULES = "--import-modules"
# How much of a failed command's output to print: its last lines hold the error.
OUTPUT_LINES = 15


@dataclasses.dataclass(frozen=True)
class KnownFailure:
    """A module that does not import at the floors, for a reason that no floor changes.

    Attributes:
        module: The module.
        packages: The packages in whose installation it fails.
        error: The error it fails with; another error fails the check.
        reason: Why it is left as it is.
    """

    module: str
    packages: frozenset[str]
    error: str
    reason: str


# An entry fails the check once its module imports in one of the installations it names.
KNOWN_FAILURES = (
    KnownFailure(
        module="opal_common.sources.api_policy_source",
        packages=frozenset({"opal-common", "opal-client"}),
        error="ModuleNotFoundError: No module named 'opal_server'",
        reason="it imports opal_server, so it works only where opal-server is installed",
    ),
)


class NotRunError(Exception):
    """The check did not run, for the reason in the message."""


@dataclasses.dataclass(frozen=True)
class ImportFailure:
    """A module that did not import.

    Attributes:
        module: The module.
        origin: The module and line of the OPAL packages that raised the error, which is another
            module when this one imports it.
        error: The error's type and message.
    """

    module: str
    origin: str
    error: str


def modules_of(package: str) -> list[str]:
    """Every module of an installed import package, read from its files, so none is imported.

    Raises:
        ModuleNotFoundError: The package is not installed.
    """
    site_packages = Path(sysconfig.get_path("purelib"))
    modules = []
    for path in sorted((site_packages / package).rglob("*.py")):
        parts = path.relative_to(site_packages).with_suffix("").parts
        modules.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    if not modules:
        message = f"no module of {package} is installed"
        raise ModuleNotFoundError(message)
    return modules


def import_failure(module: str, error: BaseException, packages: Sequence[str]) -> ImportFailure:
    """Describe the error that the import of a module raised."""
    origin = module
    for frame, line in traceback.walk_tb(error.__traceback__):
        name = str(frame.f_globals.get("__name__", ""))
        if name.partition(".")[0] in packages:
            origin = f"{name}, line {line}"
    return ImportFailure(module, origin, f"{type(error).__name__}: {error}")


def import_modules(result: Path, packages: Sequence[str]) -> None:
    """Import every module of the import packages and write what failed to a file, as JSON.

    It runs in the environment under test.
    """
    modules = [module for package in packages for module in modules_of(package)]
    failures = []
    for module in modules:
        loaded = set(sys.modules)
        try:
            importlib.import_module(module)
        except (Exception, SystemExit) as error:  # noqa: BLE001  # whatever stops it is reported
            failures.append(dataclasses.asdict(import_failure(module, error, packages)))
            # The modules that the failed import left loaded would make a later import fail on a
            # circular import, which hides the error that matters.
            for name in set(sys.modules) - loaded:
                if name.partition(".")[0] in packages:
                    del sys.modules[name]
    result.write_text(json.dumps({"modules": len(modules), "failures": failures}))


def last_lines(done: subprocess.CompletedProcess[str]) -> str:
    """The end of what a command printed, indented."""
    lines = (done.stdout + done.stderr).strip().splitlines()[-OUTPUT_LINES:]
    return "".join(f"\n    {line}" for line in lines)


def run(
    command: Sequence[str | Path], *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run a command and capture what it prints."""
    return subprocess.run(  # noqa: S603  # no shell; each value is one argv entry
        command, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )


def prepare(what: str, command: Sequence[str | Path]) -> str:
    """Run a command that the check needs, in the repository, and return what it prints.

    Raises:
        NotRunError: The command failed.
    """
    env = {k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "GITHUB_TOKEN"}}
    done = run(command, cwd=ROOT, env=env)
    if done.returncode != 0:
        message = f"{what} failed:{last_lines(done)}"
        raise NotRunError(message)
    return done.stdout


def install(package: str, uv: str, wheels: Path, venv: Path) -> None:
    """Install a package in a new environment, with the dependencies it declares at their floor."""
    python = venv / "bin" / "python"
    ranges = prepare(
        f"reading the dependency ranges of {package}",
        [
            sys.executable,
            ".github/scripts/package_ranges.py",
            *(f"packages/{name}/pyproject.toml" for name in INSTALLS[package]),
        ],
    ).splitlines()
    prepare(
        f"creating the environment of {package}", [uv, "venv", "--python", sys.executable, venv]
    )
    pip_install = [uv, "pip", "install", "--python", python]
    prepare(
        f"installing the floors of {package}",
        [*pip_install, "--no-build", "--resolution", "lowest-direct", *ranges],
    )
    names = [name.replace("-", "_") for name in INSTALLS[package]]
    prepare(
        f"installing {package}",
        [*pip_install, "--no-deps", *(w for name in names for w in wheels.glob(f"{name}-*.whl"))],
    )


def import_problems(package: str, failures: Sequence[ImportFailure]) -> list[str]:
    """What is wrong with the imports in a package's environment, one entry a cause."""
    known = {entry.module: entry for entry in KNOWN_FAILURES if package in entry.packages}
    failed = {failure.module for failure in failures}
    causes: dict[str, list[str]] = {}
    for failure in failures:
        entry = known.get(failure.module)
        if entry is None or entry.error != failure.error:
            causes.setdefault(f"{failure.origin}: {failure.error}", []).append(failure.module)
    return [
        f"{cause}\n    stops the import of {', '.join(modules)}"
        for cause, modules in causes.items()
    ] + [
        f"{module} does not fail any more: take {package} out of its entry in KNOWN_FAILURES"
        for module in known
        if module not in failed
    ]


def check(package: str, uv: str, wheels: Path, directory: Path) -> tuple[list[str], str]:
    """Check one package at its floors.

    Returns:
        What is wrong, and a line that says what was checked.
    """
    venv = directory / package
    install(package, uv, wheels, venv)
    # The packages' settings come from OPAL_* variables, and from files in the working directory.
    # opal_client.main and opal_server.main refuse to be imported without keys or this setting.
    env = {"PATH": os.environ["PATH"], "HOME": str(venv), "OPAL_AUTH_DISABLED": "true"}
    result = venv / "imports.json"
    imported = [name.replace("-", "_") for name in INSTALLS[package]]
    python = venv / "bin" / "python"
    done = run([python, "-I", __file__, IMPORT_MODULES, result, *imported], cwd=venv, env=env)
    if not result.exists():
        stopped = f"importing the modules stopped with exit code {done.returncode}"
        return [f"{stopped}:{last_lines(done)}"], "the modules were not all tried"
    report = json.loads(result.read_text())
    failures = [ImportFailure(**failure) for failure in report["failures"]]
    problems = import_problems(package, failures)
    summary = f"{report['modules'] - len(failures)} of {report['modules']} modules import"
    if package in COMMANDS:
        done = run([venv / "bin" / package, "--help"], cwd=venv, env=env)
        summary += f", {package} --help exits {done.returncode}"
        if done.returncode != 0:
            problems.append(f"{package} --help exits {done.returncode}:{last_lines(done)}")
    if problems:
        versions = prepare("listing the versions", [uv, "pip", "freeze", "--python", python])
        summary += f"; the versions: {' '.join(v for v in versions.splitlines() if '==' in v)}"
    return problems, summary


def check_all(directory: Path) -> bool:
    """Check every package, print what is wrong, and say whether nothing is."""
    uv = prepare("installing uv", [".github/scripts/fetch-tool.sh", "uv"]).strip()
    wheels = directory / "wheels"
    release = ["--isolated", "--frozen", "--only-group", "release", "--python", sys.executable]
    build = ["--all-packages", "--wheel", "--no-build-isolation", "--out-dir", wheels]
    prepare("building the wheels", [uv, "run", *release, uv, "build", *build])
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda name: check(name, uv, wheels, directory), INSTALLS))
    for package, (problems, summary) in zip(INSTALLS, results, strict=True):
        for problem in problems:
            sys.stdout.write(f"check-floors: {package}: FAIL: {problem}\n")
        sys.stdout.write(f"check-floors: {package}: {summary}\n")
    for entry in KNOWN_FAILURES:
        sys.stdout.write(f"check-floors: known failure: {entry.module}: {entry.reason}\n")
    return not any(problems for problems, _ in results)


def main(argv: Sequence[str]) -> int:
    """Run the check and return its exit code."""
    if argv[:1] == [IMPORT_MODULES]:
        import_modules(Path(argv[1]), argv[2:])
        return 0
    if argv:
        sys.stdout.write("check-floors: usage: check_floors.py\n")
        return 2
    token = secrets.token_hex(16)
    sys.stdout.write(f"::stop-commands::{token}\n")
    try:
        with tempfile.TemporaryDirectory(prefix="check-floors.") as directory:
            passed = check_all(Path(directory))
    except NotRunError as error:
        sys.stdout.write(f"check-floors: {error}\ncheck-floors: DID NOT RUN\n")
        return 2
    else:
        sys.stdout.write(f"check-floors: {'PASS' if passed else 'FAIL'}\n")
        return 0 if passed else 1
    finally:
        sys.stdout.write(f"::{token}::\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
