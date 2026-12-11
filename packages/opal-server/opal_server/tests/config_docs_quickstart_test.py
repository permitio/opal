"""The configuration reference's Essential Configuration starts a server and a
client as written.

The page opens with it ("Let's get OPAL running!"): a reader copies the
`export` lines of its OPAL Server block and of its OPAL Client block and runs
`opal-server run` and `opal-client run`. Each runs in a new interpreter with
only those settings, from an empty working directory (no settings file), and
the engine is replaced by the import of the app it would serve, so the refusals
of `run` and those of building the server or the client both count, and
nothing listens.
"""

import os
import re
import shlex
from pathlib import Path
from typing import Dict, List

import pytest
from opal_common.tests.keyless_start import run
from opal_server import config as server_config_module

_MDX = (
    Path(server_config_module.__file__).parents[3]
    / "documentation"
    / "docs"
    / "getting-started"
    / "configuration.mdx"
)
_STARTS = "THE ENGINE WOULD START"


def _cli(package: str) -> List[str]:
    """`<package>'s CLI run`, with uvicorn.run importing the app instead of
    serving it."""
    return [
        "-c",
        "import importlib, uvicorn\n"
        "def engine(app_path, **options):\n"
        "    importlib.import_module(app_path.split(':')[0])\n"
        f"    print({_STARTS!r})\n"
        "uvicorn.run = engine\n"
        f"from {package}.cli import cli\n"
        "cli()\n",
        "run",
    ]


def _block(heading: str) -> Dict[str, str]:
    """The settings the bash block under ``heading`` in Essential
    Configuration exports."""
    if not _MDX.exists():
        pytest.fail(f"{_MDX} is missing: the configuration reference moved")
    essential = re.search(
        r"^### Essential Configuration\n(.*?)^### ", _MDX.read_text(), re.M | re.S
    )
    assert essential, f"{_MDX.name} has no Essential Configuration section"
    block = re.search(
        rf"^#### {re.escape(heading)}\n```bash\n(.*?)^```",
        essential.group(1),
        re.M | re.S,
    )
    assert block, f"Essential Configuration has no bash block under {heading}"
    exports = {}
    for token in shlex.split(block.group(1), comments=True):
        assignment = re.fullmatch(r"(OPAL_\w+)=(.*)", token, re.S)
        if assignment:
            exports[assignment.group(1)] = assignment.group(2)
    assert exports, f"the {heading} block exports no OPAL_ setting"
    return exports


def _environment(settings: Dict[str, str]) -> Dict[str, str]:
    """This process's environment with no OPAL_ setting but ``settings``."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OPAL_")
    }
    env.update(settings)
    return env


@pytest.mark.parametrize(
    "heading, package",
    [("OPAL Server", "opal_server"), ("OPAL Client", "opal_client")],
    ids=["server", "client"],
)
def test_the_essential_configuration_starts(tmp_path, heading, package):
    result = run(_cli(package), _environment(_block(heading)), tmp_path)

    assert result.returncode == 0, result.stderr
    assert _STARTS in result.stdout, result.stderr
    assert "Cannot start" not in result.stderr
