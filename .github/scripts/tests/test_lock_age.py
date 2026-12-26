"""Tests of .github/scripts/lock_age.py.

Each test writes a pyproject.toml and two locks of made-up releases, the base's and the one to
check, and runs the script on them at a fixed time.
"""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "lock_age.py"
ROOT = Path(__file__).resolve().parents[3]
NOW = "2026-12-25T12:00:00Z"
OLD = "2026-12-01T00:00:00Z"
YOUNG = "2026-12-22T00:00:00Z"


def release(name: str, version: str, *uploads: str | None) -> str:
    """A release of uv.lock from PyPI: an sdist, then a wheel for each upload time after it.

    Each wheel has a URL of its own, by its place, so a release with one more upload time holds
    the same files and one more.
    """

    def file(filename: str, upload: str | None) -> str:
        when = f', upload-time = "{upload}"' if upload is not None else ""
        return f'{{ url = "https://files.example/{filename}", size = 1{when} }}'

    sdist, *wheels = uploads
    wheel_lines = "".join(
        f"    {file(f'{name}-{version}-{place}.whl', upload)},\n"
        for place, upload in enumerate(wheels)
    )
    return (
        f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        f"sdist = {file(f'{name}-{version}.tar.gz', sdist)}\n"
        f"wheels = [\n{wheel_lines}]\n\n"
    )


WORKSPACE = (
    '[[package]]\nname = "opal-common"\nversion = "0.0.0"\n'
    'source = { editable = "packages/opal-common" }\n\n'
)


class LockAge:
    """A directory with a pyproject.toml and two locks, and the script run on them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.pyproject('exclude-newer = "7 days"\n')
        self.base()

    def pyproject(self, uv: str) -> None:
        (self.root / "pyproject.toml").write_text(f"[tool.uv]\n{uv}")

    def base(self, *releases: str) -> None:
        (self.root / "base.lock").write_text("version = 1\n\n" + WORKSPACE + "".join(releases))

    def run(self, *releases: str, now: str = NOW) -> subprocess.CompletedProcess[str]:
        (self.root / "uv.lock").write_text("version = 1\n\n" + WORKSPACE + "".join(releases))
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--now", now, "base.lock", "uv.lock"],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


@pytest.fixture
def lock_age(tmp_path: Path) -> LockAge:
    return LockAge(tmp_path)


def test_releases_older_than_the_cooldown_pass(lock_age: LockAge) -> None:
    result = lock_age.run(release("anyio", "4.14.2", OLD, OLD))

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == (
        "lock_age: 1 releases added or given new files, each older than its cutoff\n"
    )


def test_a_release_with_a_file_younger_than_the_cooldown_fails(lock_age: LockAge) -> None:
    """A wheel uploaded after the release counts as well: uv's cutoff applies to each file."""
    result = lock_age.run(release("starlette", "1.11.0", OLD, YOUNG))

    assert result.returncode == 1
    assert (
        "lock_age: starlette 1.11.0: a file was uploaded 2026-12-22T00:00:00+00:00, after the "
        "cutoff 2026-12-18T12:00:00+00:00\n"
    ) in result.stdout
    assert "exclude-newer-package" in result.stdout.splitlines()[-1]


def test_a_release_the_base_holds_with_the_same_files_is_not_checked(lock_age: LockAge) -> None:
    """Its files were checked when they came in."""
    young = release("starlette", "1.11.0", YOUNG, YOUNG)
    lock_age.base(young)

    result = lock_age.run(young, release("anyio", "4.14.2", OLD))

    assert result.returncode == 0, result.stdout
    assert "1 releases added" in result.stdout


@pytest.mark.parametrize(
    ("upload", "problem"),
    [
        pytest.param(
            YOUNG,
            "lock_age: starlette 1.11.0: a file was uploaded 2026-12-22T00:00:00+00:00, after the "
            "cutoff 2026-12-18T12:00:00+00:00\n",
            id="a young file",
        ),
        pytest.param(
            None,
            "lock_age: starlette 1.11.0: uv.lock has no upload time for 1 of its files, such as "
            "https://files.example/starlette-1.11.0-1.whl, so its age is not known\n",
            id="a file without an upload time",
        ),
    ],
)
def test_a_file_the_lock_adds_to_a_release_the_base_holds_is_checked(
    lock_age: LockAge, upload: str | None, problem: str
) -> None:
    """PyPI takes new files for a release it has, such as a wheel for a newer Python."""
    lock_age.base(release("starlette", "1.11.0", OLD, OLD))

    result = lock_age.run(release("starlette", "1.11.0", OLD, OLD, upload))

    assert result.returncode == 1, result.stdout
    assert problem in result.stdout


def test_an_old_file_the_lock_adds_to_a_release_the_base_holds_passes(lock_age: LockAge) -> None:
    lock_age.base(release("starlette", "1.11.0", OLD))

    result = lock_age.run(release("starlette", "1.11.0", OLD, OLD))

    assert result.returncode == 0, result.stdout
    assert result.stdout == (
        "lock_age: 1 releases added or given new files, each older than its cutoff\n"
    )


def test_a_new_version_of_a_locked_package_is_checked(lock_age: LockAge) -> None:
    lock_age.base(release("starlette", "1.10.0", OLD))

    result = lock_age.run(release("starlette", "1.11.0", YOUNG))

    assert result.returncode == 1
    assert "starlette 1.11.0" in result.stdout


def test_the_cooldown_is_counted_back_from_now(lock_age: LockAge) -> None:
    """The same lock passes once the cooldown has passed."""
    young = release("starlette", "1.11.0", YOUNG)

    assert lock_age.run(young, now="2026-12-28T23:59:59Z").returncode == 1
    assert lock_age.run(young, now="2026-12-29T00:00:00Z").returncode == 0


@pytest.mark.parametrize(
    ("setting", "passes"),
    [
        pytest.param('"2026-12-23T00:00:00Z"', True, id="a time after the upload"),
        pytest.param('"2026-12-21T00:00:00Z"', False, id="a time before the upload"),
        pytest.param("false", True, id="no cutoff"),
        pytest.param('"1 day"', True, id="a shorter duration"),
    ],
)
def test_a_package_of_exclude_newer_package_has_its_own_cutoff(
    lock_age: LockAge, setting: str, *, passes: bool
) -> None:
    """The written exception for a fix that cannot wait; the name is matched as uv matches it."""
    lock_age.pyproject(
        f'exclude-newer = "7 days"\nexclude-newer-package = {{ StarLette = {setting} }}\n'
    )

    result = lock_age.run(release("starlette", "1.11.0", YOUNG))

    assert (result.returncode == 0) is passes, result.stdout


@pytest.mark.parametrize(
    "setting",
    [
        '"1 week"',
        '"168 hours"',
        '"7d"',
        '"1w"',
        '"6 days 24 hours"',
        '"6d, 23h 59m 60s"',
        '"6 days 1440 mins"',
        '"7 days ago"',
        '"P7D"',
        '"P1W"',
        '"PT168H"',
        '"2026-12-18T12:00:00Z"',
    ],
)
def test_exclude_newer_takes_the_forms_uv_takes(lock_age: LockAge, setting: str) -> None:
    lock_age.pyproject(f"exclude-newer = {setting}\n")

    assert lock_age.run(release("a", "1", "2026-12-18T11:59:59Z")).returncode == 0
    assert lock_age.run(release("a", "1", "2026-12-18T12:00:01Z")).returncode == 1


def test_a_date_is_the_start_of_that_day_in_utc(lock_age: LockAge) -> None:
    """A date's cutoff in uv, the end of that day in the system's zone, is later in every zone."""
    lock_age.pyproject('exclude-newer = "2026-12-18"\n')

    assert lock_age.run(release("a", "1", "2026-12-17T23:59:59Z")).returncode == 0
    assert lock_age.run(release("a", "1", "2026-12-18T00:00:01Z")).returncode == 1


def test_a_file_without_an_upload_time_fails(lock_age: LockAge) -> None:
    result = lock_age.run(release("anyio", "4.14.2", OLD, None))

    assert result.returncode == 1
    assert "anyio 4.14.2: uv.lock has no upload time for 1 of its files" in result.stdout


def test_packages_of_the_workspace_are_not_checked(lock_age: LockAge) -> None:
    lock_age.base()

    result = lock_age.run()

    assert result.returncode == 0, result.stdout
    assert "0 releases added" in result.stdout


@pytest.mark.parametrize(
    ("uv", "error"),
    [
        pytest.param("", "sets no exclude-newer under [tool.uv]", id="no cooldown"),
        pytest.param('exclude-newer = "7 fortnights"\n', "is not an RFC 3339 time", id="unit"),
        pytest.param('exclude-newer = "P"\n', "is not an RFC 3339 time", id="empty duration"),
        pytest.param('exclude-newer = "ago"\n', "is not an RFC 3339 time", id="no unit"),
        pytest.param('exclude-newer = "1 month"\n', "is not an RFC 3339 time", id="months"),
        pytest.param('exclude-newer = "5 ms"\n', "is not an RFC 3339 time", id="milliseconds"),
        pytest.param(
            'exclude-newer = "2 days 1 week"\n', "is not an RFC 3339 time", id="smaller unit first"
        ),
        pytest.param('exclude-newer = "1.5 days"\n', "is not an RFC 3339 time", id="fraction"),
        pytest.param(
            'exclude-newer = "9999999999 weeks"\n', "is not an RFC 3339 time", id="too long"
        ),
        pytest.param('exclude-newer = "2026-02-30"\n', "is not an RFC 3339 time", id="no such day"),
        pytest.param("exclude-newer = 7\n", "is not an RFC 3339 time", id="number"),
    ],
)
def test_a_cutoff_it_cannot_read_stops_it(lock_age: LockAge, uv: str, error: str) -> None:
    lock_age.pyproject(uv)

    result = lock_age.run(release("anyio", "4.14.2", OLD))

    assert result.returncode == 2
    assert error in result.stderr


def test_a_lock_it_cannot_read_stops_it(lock_age: LockAge) -> None:
    (lock_age.root / "base.lock").write_text("[[package]\n")

    result = lock_age.run(release("anyio", "4.14.2", OLD))

    assert result.returncode == 2
    assert result.stderr.startswith("lock_age: ")


def test_the_repository_sets_a_cooldown_it_can_read() -> None:
    """The check runs against the lock of the base, so the repository's lock passes on itself."""
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "uv.lock", "uv.lock"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == (
        "lock_age: 0 releases added or given new files, each older than its cutoff\n"
    )
