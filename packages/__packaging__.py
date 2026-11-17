"""
OPAL - Open Policy Administration Layer

OPAL is an administration layer for Open Policy Agent (OPA). It automatically discovers
changes to your authorization policies and pushes live updates to your policy agents.

Project homepage: https://github.com/permitio/opal
"""

import os

VERSION = (0, 0, 0)  # Placeholder, to be set by CI/CD
VERSION_STRING = ".".join(map(str, VERSION))

__version__ = VERSION_STRING
__author__ = "Or Weis, Asaf Cohen"
__author_email__ = "or@permit.io"
__license__ = "Apache 2.0"
__copyright__ = "Copyright 2021 Or Weis and Asaf Cohen"


def get_install_requires(here):
    """Gets the contents of install_requires from text file.

    Getting the minimum requirements from a text file allows us to pre-
    install them in docker, speeding up our docker builds and better
    utilizing the docker layer cache.

    The requirements in requirements.txt are the ranges OPAL needs to
    run, not pinned versions. The file is named requirements.txt so that
    GitHub's dependency graph, and so Dependabot alerts, read it.
    """
    with open(os.path.join(here, "requirements.txt")) as fp:
        return [
            line.strip() for line in fp.read().splitlines() if not line.startswith("#")
        ]
