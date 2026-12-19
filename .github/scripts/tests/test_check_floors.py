"""Tests of .github/scripts/check_floors.py.

Each test runs the script in a throwaway copy of the repository that holds made-up OPAL packages
with one made-up dependency, ``dep``, in the versions 1.0 and 2.0. uv is the real one, with those
wheels as its only index, so the tests check what uv resolves and need no network. fetch-tool.sh is
a fake, and so is the build of the packages' wheels.
"""

import shutil
import zipfile
from pathlib import Path

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/check_floors.py"
PACKAGES = ("opal-common", "opal-client", "opal-server")
NEEDS_DEP_2 = "from dep import new_in_2\n"
DEP_2_ERROR = "ImportError: cannot import name 'new_in_2' from 'dep'"
KNOWN = "opal_common/sources/api_policy_source.py"
KNOWN_LINE = (
    "check-floors: known failure: opal_common.sources.api_policy_source: it imports opal_server, "
    "so it works only where opal-server is installed"
)

FAKE_FETCH_TOOL = r"""#!/usr/bin/env bash
set -euo pipefail
if [[ ${FAKE_FAILS:-} == fetch ]]; then
  echo "fetch-tool: downloading $1 failed" >&2
  exit 2
fi
echo "$PWD/bin/$1"
"""

# The fake uv copies the test's wheels for the build, which is the one "uv run", and passes every
# other command to the real uv.
FAKE_UV = r"""#!/usr/bin/env bash
set -euo pipefail
[[ -z ${GH_TOKEN-}${GITHUB_TOKEN-} ]] || { echo "uv got a token" >&2; exit 9; }
[[ $1 == run ]] || exec "$REAL_UV" "$@"
if [[ ${FAKE_FAILS:-} == build ]]; then
  echo "error: the build failed" >&2
  exit 2
fi
while [[ $1 != --out-dir ]]; do shift; done
cp -R -- "$FAKE_WHEELS" "$2"
"""


def write_wheel(
    directory: Path, project: str, version: str, files: dict[str, str], scripts: str = ""
) -> None:
    """Write a wheel with the given modules and console scripts, and no requirements."""
    name = project.replace("-", "_")
    info = f"{name}-{version}.dist-info"
    members = {
        **files,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {project}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": f"[console_scripts]\n{scripts}\n",
    }
    members[f"{info}/RECORD"] = "".join(f"{member},,\n" for member in (*members, f"{info}/RECORD"))
    directory.mkdir(exist_ok=True)
    with zipfile.ZipFile(directory / f"{name}-{version}-py3-none-any.whl", "w") as archive:
        for member, text in members.items():
            archive.writestr(member, text)


class Floors:
    """A throwaway repository with made-up OPAL packages, which a test changes before it runs.

    Attributes:
        files: The modules of the packages, by path.
        ranges: The range of ``dep`` that each package declares.
    """

    def __init__(self, repo: ThrowawayRepo, tmp_path: Path) -> None:
        self.repo = repo
        self.wheels = tmp_path / "wheels"
        self.links = tmp_path / "links"
        self.ranges = dict.fromkeys(PACKAGES, "dep>=1.0")
        self.files = {
            "opal_common/__init__.py": "",
            "opal_common/config.py": "import dep\n",
            "opal_common/sources/__init__.py": "",
            KNOWN: "import opal_server\n",
        }
        for package in ("opal_client", "opal_server"):
            self.files[f"{package}/__init__.py"] = "from opal_common import config\n"
            self.files[f"{package}/cli.py"] = "def cli():\n    print('usage')\n"
        repo.copy(SCRIPT, ".github/scripts/package_ranges.py")
        repo.write(".github/scripts/fetch-tool.sh", FAKE_FETCH_TOOL, executable=True)
        repo.write("bin/uv", FAKE_UV, executable=True)
        repo.write("pyproject.toml", f'[tool.uv]\nno-index = true\nfind-links = ["{self.links}"]\n')
        write_wheel(self.links, "dep", "1.0", {"dep.py": ""})
        write_wheel(self.links, "dep", "2.0", {"dep.py": "new_in_2 = True\n"})

    def run(self, *args: str, **env: str) -> ScriptRun:
        """Write the packages and run the script."""
        for project in PACKAGES:
            name = project.replace("-", "_")
            self.repo.write(
                f"packages/{project}/pyproject.toml",
                f'[project]\nname = "{project}"\n'
                f'dependencies = ["{self.ranges[project]}", "opal-common==0.0.0"]\n',
            )
            files = {path: text for path, text in self.files.items() if path.startswith(name)}
            scripts = f"{project} = {name}.cli:cli" if f"{name}/cli.py" in files else ""
            write_wheel(self.wheels, project, "0.0.0", files, scripts)
        uv = shutil.which("uv")
        assert uv is not None, "the dev group of pyproject.toml installs uv"
        return self.repo.run(
            SCRIPT, *args, env={"REAL_UV": uv, "FAKE_WHEELS": str(self.wheels), **env}
        )


@pytest.fixture
def floors(throwaway_repo: ThrowawayRepo, tmp_path: Path) -> Floors:
    return Floors(throwaway_repo, tmp_path)


def failures(result: ScriptRun, package: str) -> list[str]:
    """What the script says is wrong with a package, the first line of each."""
    prefix = f"check-floors: {package}: FAIL: "
    return [
        line.removeprefix(prefix) for line in result.stdout.splitlines() if line.startswith(prefix)
    ]


def verdict(result: ScriptRun) -> str:
    """The last line before the line that resumes workflow commands."""
    return result.stdout.splitlines()[-2]


def test_passes_when_everything_imports_and_runs_at_the_floors(floors: Floors) -> None:
    result = floors.run()

    assert result.returncode == 0, result.output
    assert result.stdout.splitlines()[1:-1] == [
        "check-floors: opal-common: 3 of 4 modules import",
        "check-floors: opal-client: 5 of 6 modules import, opal-client --help exits 0",
        "check-floors: opal-server: 6 of 6 modules import, opal-server --help exits 0",
        KNOWN_LINE,
        "check-floors: PASS",
    ]


def test_names_the_module_that_needs_a_newer_dependency(floors: Floors) -> None:
    floors.files["opal_server/api.py"] = f"import opal_common\n{NEEDS_DEP_2}"
    floors.files["opal_server/server.py"] = "from opal_server import api\n"

    result = floors.run()

    assert result.returncode == 1, result.output
    assert verdict(result) == "check-floors: FAIL"
    (cause,) = failures(result, "opal-server")
    assert cause.startswith(f"opal_server.api, line 2: {DEP_2_ERROR}")
    assert "stops the import of opal_server.api, opal_server.server\n" in result.stdout
    assert "6 of 8 modules import" in result.stdout
    assert "the versions: dep==1.0\n" in result.stdout
    assert failures(result, "opal-common") == failures(result, "opal-client") == []


def test_a_failed_import_leaves_no_module_that_seems_to_import(floors: Floors) -> None:
    """Module b needs a, which fails after it has loaded b."""
    floors.files["opal_server/a.py"] = f"from opal_server import b\n{NEEDS_DEP_2}"
    floors.files["opal_server/b.py"] = "from opal_server import a\n"

    result = floors.run()

    assert result.returncode == 1, result.output
    assert len(failures(result, "opal-server")) == 1
    assert "stops the import of opal_server.a, opal_server.b\n" in result.stdout


def test_a_higher_floor_in_another_package_does_not_hide_a_low_one(floors: Floors) -> None:
    floors.files["opal_common/config.py"] = NEEDS_DEP_2
    floors.ranges["opal-server"] = "dep>=2.0"

    result = floors.run()

    assert result.returncode == 1, result.output
    assert failures(result, "opal-common")[0].startswith(
        f"opal_common.config, line 1: {DEP_2_ERROR}"
    )
    assert failures(result, "opal-client")[0].startswith(
        f"opal_common.config, line 1: {DEP_2_ERROR}"
    )
    assert failures(result, "opal-server") == []


def test_a_command_line_that_fails(floors: Floors) -> None:
    floors.files["opal_client/cli.py"] = "def cli():\n    raise TypeError('a flag is not valid')\n"

    result = floors.run()

    assert result.returncode == 1, result.output
    assert failures(result, "opal-client") == ["opal-client --help exits 1:"]
    assert "TypeError: a flag is not valid" in result.stdout
    assert "5 of 6 modules import, opal-client --help exits 1" in result.stdout
    assert failures(result, "opal-server") == []


def test_a_module_that_ends_the_process(floors: Floors) -> None:
    floors.files["opal_server/cli.py"] = "import os\nos._exit(7)\n"

    result = floors.run()

    assert result.returncode == 1, result.output
    assert failures(result, "opal-server") == ["importing the modules stopped with exit code 7:"]


def test_a_package_that_installs_no_module(floors: Floors) -> None:
    floors.files = {k: v for k, v in floors.files.items() if not k.startswith("opal_server/")}

    result = floors.run()

    assert result.returncode == 1, result.output
    assert failures(result, "opal-server") == ["importing the modules stopped with exit code 1:"]
    assert "ModuleNotFoundError: no module of opal_server is installed" in result.stdout


def test_a_known_failure_that_is_not_needed_any_more(floors: Floors) -> None:
    floors.files[KNOWN] = ""

    result = floors.run()

    assert result.returncode == 1, result.output
    for package in ("opal-common", "opal-client"):
        (problem,) = failures(result, package)
        assert problem == (
            "opal_common.sources.api_policy_source does not fail any more: "
            f"take {package} out of its entry in KNOWN_FAILURES"
        )
    assert failures(result, "opal-server") == []


def test_a_known_failure_hides_no_other_error(floors: Floors) -> None:
    floors.files[KNOWN] = f"{NEEDS_DEP_2}import opal_server\n"

    result = floors.run()

    assert result.returncode == 1, result.output
    for package in PACKAGES:
        (cause,) = failures(result, package)
        assert cause.startswith(f"opal_common.sources.api_policy_source, line 1: {DEP_2_ERROR}")


def test_ranges_that_no_version_satisfies(floors: Floors) -> None:
    floors.ranges["opal-client"] = "dep>=3"

    result = floors.run()

    assert result.returncode == 2, result.output
    assert "check-floors: installing the floors of opal-client failed:" in result.stdout
    assert "dep>=3" in result.stdout
    assert verdict(result) == "check-floors: DID NOT RUN"


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ("fetch", "installing uv failed:\n    fetch-tool: downloading uv failed"),
        ("build", "building the wheels failed:\n    error: the build failed"),
    ],
)
def test_a_step_that_fails_before_the_check(floors: Floors, step: str, message: str) -> None:
    result = floors.run(FAKE_FAILS=step)

    assert result.returncode == 2
    assert message in result.stdout
    assert verdict(result) == "check-floors: DID NOT RUN"


def test_wrong_arguments(floors: Floors) -> None:
    result = floors.run("opal-common")

    assert result.returncode == 2
    assert "check-floors: usage: check_floors.py\n" in result.stdout


def test_stops_workflow_commands_and_hides_the_github_tokens(floors: Floors) -> None:
    floors.files["opal_common/config.py"] = (
        "import os\n"
        "if {'GH_TOKEN', 'GITHUB_TOKEN'} & set(os.environ):\n"
        "    raise RuntimeError('a token')\n"
    )

    result = floors.run(GH_TOKEN="gh-token", GITHUB_TOKEN="github-token")

    assert result.returncode == 0, result.output
    first, *_, last = result.stdout.splitlines()
    assert first.startswith("::stop-commands::")
    assert last == f"::{first.removeprefix('::stop-commands::')}::"
