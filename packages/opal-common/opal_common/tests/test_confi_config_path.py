"""Confi reads a .env or settings.ini file from the folder OPAL_CONFIG_FILE_DIR names.

Or else it reads one from the working directory, and not from a folder above it.

For this release only, when the working directory holds no such file,
the file the earlier lookup found (in the installed opal_common
package's folder or a folder above it) is still read, with a startup
WARNING.
"""

import importlib
import os
import re
import subprocess
import sys
import textwrap
from typing import TYPE_CHECKING, cast

import pytest
from opal_common.confi.confi import build_config

if TYPE_CHECKING:
    from pathlib import Path

# The module: the package's name "confi" is the entry factory.
confi_module = importlib.import_module("opal_common.confi.confi")

# Unique key that is not present in the real environment, so decouple resolves
# it from the .env file we write rather than from os.environ.
_TEST_KEY = "OPAL_TEST_CONFI_ENV_FOLDER_KEY"
_FOLDER_SETTING = "OPAL_CONFIG_FILE_DIR"
_UNSET = "<not in any file>"


def _write_env_file(directory: Path, value: str) -> None:
    (directory / ".env").write_text(f"{_TEST_KEY}={value}\n")


def _write_ini_file(directory: Path, value: str) -> None:
    (directory / "settings.ini").write_text(f"[settings]\n{_TEST_KEY}={value}\n")


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FOLDER_SETTING, raising=False)
    monkeypatch.delenv(_TEST_KEY, raising=False)


@pytest.fixture(autouse=True)
def site_packages(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """The folder above a stand-in installed package, where the earlier lookup starts.

    It is not above tmp_path, and holds no settings file unless a test
    writes one.
    """
    folder = tmp_path_factory.mktemp("install") / "site-packages"
    (folder / "opal_common" / "confi").mkdir(parents=True)
    monkeypatch.setattr(confi_module, "PACKAGE_FOLDER", str(folder / "opal_common" / "confi"))
    return folder


@pytest.mark.parametrize("name", [".env", "settings.ini"])
def test_a_file_in_the_working_directory_left_unread_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """As in the OPAL images, which read settings from a folder the server cannot write.

    That folder is OPAL_CONFIG_FILE_DIR=/etc/opal, not the server's home: a file
    put in the home is not read, and the startup line says where it goes.
    """
    named = tmp_path / "etc-opal"
    named.mkdir()
    (named / ".env").write_text("")
    home = tmp_path / "home"
    home.mkdir()
    (home / name).write_text(f"{_TEST_KEY}=from_home\n")
    monkeypatch.setenv(_FOLDER_SETTING, str(named))
    monkeypatch.chdir(home)

    config = build_config()

    assert config(_TEST_KEY, default=_UNSET) == _UNSET
    level, message = config.describe()
    assert level == "WARNING"
    assert f"Read settings from {named / '.env'}" in message
    assert f"{home / name} is not read" in message
    assert f"{_FOLDER_SETTING} ({named})" in message


def test_no_warning_when_the_named_folder_is_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_named_folder")
    monkeypatch.setenv(_FOLDER_SETTING, str(tmp_path))
    monkeypatch.chdir(tmp_path)

    assert build_config().describe()[0] == "INFO"


def test_falls_back_to_current_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_cwd")
    monkeypatch.chdir(tmp_path)

    assert build_config()(_TEST_KEY) == "from_cwd"


def test_an_empty_setting_reads_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_cwd")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_FOLDER_SETTING, "")

    assert build_config()(_TEST_KEY) == "from_cwd"


def test_the_named_folder_wins_over_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    named_dir = tmp_path / "config_dir"
    named_dir.mkdir()
    _write_env_file(named_dir, "from_named_folder")

    cwd_dir = tmp_path / "cwd_dir"
    cwd_dir.mkdir()
    _write_env_file(cwd_dir, "from_cwd")

    monkeypatch.setenv(_FOLDER_SETTING, str(named_dir))
    monkeypatch.chdir(cwd_dir)

    assert build_config()(_TEST_KEY) == "from_named_folder"


def test_a_relative_folder_is_read_from_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "conf").mkdir()
    _write_env_file(tmp_path / "conf", "from_relative")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_FOLDER_SETTING, "conf")
    config = build_config()
    monkeypatch.chdir(tmp_path / "conf")

    assert config(_TEST_KEY) == "from_relative"


def test_a_file_above_the_working_directory_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_parent")
    (tmp_path / "app").mkdir()
    monkeypatch.chdir(tmp_path / "app")

    assert build_config()(_TEST_KEY, default=_UNSET) == _UNSET


def test_a_file_above_the_named_folder_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_parent")
    named = tmp_path / "conf"
    named.mkdir()
    (named / ".env").write_text("OPAL_SOME_OTHER_KEY=1\n")
    monkeypatch.setenv(_FOLDER_SETTING, str(named))

    assert build_config()(_TEST_KEY, default=_UNSET) == _UNSET


def test_settings_ini_is_read_instead_of_env_in_the_same_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_env")
    _write_ini_file(tmp_path, "from_ini")
    monkeypatch.setenv(_FOLDER_SETTING, str(tmp_path))

    assert build_config()(_TEST_KEY) == "from_ini"


def test_the_environment_wins_over_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_file")
    monkeypatch.setenv(_FOLDER_SETTING, str(tmp_path))
    monkeypatch.setenv(_TEST_KEY, "from_environment")

    assert build_config()(_TEST_KEY) == "from_environment"


def test_a_named_folder_that_does_not_exist_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing"
    monkeypatch.setenv(_FOLDER_SETTING, str(missing))

    with pytest.raises(
        ValueError, match=f"{_FOLDER_SETTING}.*{re.escape(str(missing))}.*not a folder"
    ):
        build_config()


def test_a_named_file_instead_of_a_folder_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_file")
    monkeypatch.setenv(_FOLDER_SETTING, str(tmp_path / ".env"))

    with pytest.raises(ValueError, match=f"{_FOLDER_SETTING}.*not a folder"):
        build_config()


def test_a_named_folder_without_a_settings_file_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FOLDER_SETTING, str(tmp_path))

    with pytest.raises(
        ValueError,
        match=f"{_FOLDER_SETTING}.*{re.escape(str(tmp_path))}.*no .env or settings.ini",
    ):
        build_config()


def test_the_description_names_the_file_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_file")
    monkeypatch.setenv(_FOLDER_SETTING, str(tmp_path))

    assert build_config().describe() == (
        "INFO",
        f"Read settings from {tmp_path / '.env'}; the environment overrides it",
    )


def test_the_description_names_settings_ini_when_both_files_are_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_env")
    _write_ini_file(tmp_path, "from_ini")
    monkeypatch.chdir(tmp_path)

    assert str(tmp_path / "settings.ini") in build_config().describe()[1]


def test_the_description_says_when_no_file_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env_file(tmp_path, "from_parent")
    (tmp_path / "app").mkdir()
    monkeypatch.chdir(tmp_path / "app")

    assert build_config().describe() == (
        "INFO",
        (
            f"No .env or settings.ini in {tmp_path / 'app'}: settings come from the "
            "environment and the defaults"
        ),
    )


# --- the earlier lookup, kept for this release ---------------------------------


@pytest.mark.parametrize("folder", [".", "opal_common", "opal_common/confi"])
def test_without_a_file_in_the_working_directory_the_earlier_file_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_packages: Path, folder: str
) -> None:
    _write_env_file(site_packages / folder, "from_earlier_lookup")
    (tmp_path / "app").mkdir()
    monkeypatch.chdir(tmp_path / "app")

    assert build_config()(_TEST_KEY) == "from_earlier_lookup"


def test_reading_the_earlier_file_is_a_warning_naming_both_ways_off_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_packages: Path
) -> None:
    _write_env_file(site_packages, "from_earlier_lookup")
    (tmp_path / "app").mkdir()
    monkeypatch.chdir(tmp_path / "app")

    level, message = build_config().describe()

    assert level == "WARNING"
    assert str(site_packages / ".env") in message
    assert str(tmp_path / "app") in message
    assert f"{_FOLDER_SETTING}={site_packages}" in message
    assert "later release" in message


def test_a_file_in_the_working_directory_wins_over_the_earlier_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_packages: Path
) -> None:
    _write_env_file(site_packages, "from_earlier_lookup")
    (tmp_path / "app").mkdir()
    _write_env_file(tmp_path / "app", "from_cwd")
    monkeypatch.chdir(tmp_path / "app")

    config = build_config()

    assert config(_TEST_KEY) == "from_cwd"
    assert config.describe()[0] == "INFO"


def test_the_named_folder_wins_over_the_earlier_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site_packages: Path
) -> None:
    _write_env_file(site_packages, "from_earlier_lookup")
    named = tmp_path / "conf"
    named.mkdir()
    (named / ".env").write_text("OPAL_SOME_OTHER_KEY=1\n")
    monkeypatch.setenv(_FOLDER_SETTING, str(named))

    assert build_config()(_TEST_KEY, default=_UNSET) == _UNSET


def _level_of(stderr: str, text: str) -> str:
    """The level of the one log line in stderr that holds text."""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", stderr)
    (line,) = [line for line in plain.splitlines() if text in line]
    match = re.search(r"\|\s*(DEBUG|INFO|WARNING|ERROR)\s*\|", line)
    assert match is not None, line
    # The pattern's one group is not optional: it is a str whenever the pattern matched.
    return cast("str", match.group(1))


def _run_python(
    script: str, cwd: Path, folder_setting: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs script in a new interpreter, as OPAL starts.

    The settings file is looked up when opal_common.confi is first imported.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in (_FOLDER_SETTING, _TEST_KEY) and not name.startswith("OPAL_")
    }
    if folder_setting is not None:
        env[_FOLDER_SETTING] = str(folder_setting)
    return subprocess.run(  # noqa: S603  # this interpreter, running the test's own code
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("where", ["named folder", "working directory"])
def test_a_confi_entry_reads_the_settings_file(tmp_path: Path, where: str) -> None:
    """Every Confi entry is read through build_config's config.

    It is not read through decouple's own, which looks next to the installed
    package and above.
    """
    folder = tmp_path / "conf"
    folder.mkdir()
    _write_env_file(folder, "from_file")
    script = """
        from opal_common.confi import Confi, confi

        class Settings(Confi):
            TEST_CONFI_ENV_FOLDER_KEY = confi.str(
                "TEST_CONFI_ENV_FOLDER_KEY", None, description="test"
            )

        print(Settings(prefix="OPAL_").TEST_CONFI_ENV_FOLDER_KEY)
    """
    if where == "named folder":
        result = _run_python(script, cwd=tmp_path, folder_setting=folder)
    else:
        result = _run_python(script, cwd=folder)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "from_file"


@pytest.mark.parametrize("with_file", [True, False], ids=["file", "no-file"])
def test_the_startup_log_says_which_settings_file_was_read(
    tmp_path: Path, *, with_file: bool
) -> None:
    if with_file:
        (tmp_path / ".env").write_text("OPAL_LOG_COLORIZE=false\n")
        expected = f"Read settings from {tmp_path / '.env'}"
    else:
        expected = f"No .env or settings.ini in {tmp_path}"
    script = """
        from opal_common.logger import configure_logs

        configure_logs()
        configure_logs()
    """

    result = _run_python(script, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stderr.count(expected) == 1, result.stderr
    assert _level_of(result.stderr, expected) == "INFO"


def test_the_startup_log_warns_when_the_earlier_file_is_read(tmp_path: Path) -> None:
    """As OPAL starts with the package installed under a folder that holds a .env.

    It starts from a working directory that holds none.
    """
    site_packages = tmp_path / "site-packages"
    (site_packages / "opal_common").mkdir(parents=True)
    _write_env_file(site_packages, "from_earlier_lookup")
    (tmp_path / "app").mkdir()
    script = f"""
        import importlib

        confi = importlib.import_module("opal_common.confi.confi")
        confi.PACKAGE_FOLDER = {str(site_packages / "opal_common")!r}
        confi.config = confi.build_config()

        from opal_common.logger import configure_logs

        configure_logs()
        configure_logs()
    """

    result = _run_python(script, cwd=tmp_path / "app")

    assert result.returncode == 0, result.stderr
    expected = f"Read settings from {site_packages / '.env'}, found"
    assert result.stderr.count(expected) == 1, result.stderr
    assert _level_of(result.stderr, expected) == "WARNING"
