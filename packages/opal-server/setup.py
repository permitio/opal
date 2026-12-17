import os
import shutil
from types import SimpleNamespace

from setuptools import find_packages, setup
from setuptools.command.sdist import sdist

here = os.path.abspath(os.path.dirname(__file__))

# The files the three packages share, which the repository keeps outside this folder. The sdist
# carries them beside setup.py, under these names, so that it builds on its own.
SHARED_FILES = {
    "__packaging__.py": os.path.join(here, os.pardir, "__packaging__.py"),
    "base-requirements.txt": os.path.join(here, os.pardir, "requirements.txt"),
    "README.md": os.path.join(here, os.pardir, os.pardir, "README.md"),
}


def shared_file(name):
    """A shared file: beside setup.py in an sdist, else where the repository
    keeps it."""
    beside = os.path.join(here, name)
    return beside if os.path.exists(beside) else SHARED_FILES[name]


class SdistWithSharedFiles(sdist):
    """The sdist, with this package's requirements.txt and the shared files
    beside setup.py."""

    def make_release_tree(self, base_dir, files):
        super().make_release_tree(base_dir, files)
        for name in SHARED_FILES:
            shutil.copyfile(shared_file(name), os.path.join(base_dir, name))
        shutil.copyfile(
            os.path.join(here, "requirements.txt"),
            os.path.join(base_dir, "requirements.txt"),
        )


def get_package_metadata():
    metadata = {}
    with open(shared_file("__packaging__.py")) as f:
        exec(f.read(), metadata)
    return SimpleNamespace(**metadata)


def get_long_description():
    with open(shared_file("README.md"), "r", encoding="utf-8") as fh:
        return fh.read()


def read_requirements(path):
    """The requirements in a requirements file, for install_requires.

    The files hold the ranges OPAL needs to run, not pinned versions;
    the images install docker/lock/requirements.txt, compiled from them. They are
    named requirements.txt so that GitHub's dependency graph, and so
    Dependabot alerts, read them.
    """
    with open(path) as fp:
        return [
            line.strip() for line in fp.read().splitlines() if not line.startswith("#")
        ]


def get_install_requires():
    """This package's requirements and the ones the three packages share."""
    return read_requirements(
        os.path.join(here, "requirements.txt")
    ) + read_requirements(shared_file("base-requirements.txt"))


about = get_package_metadata()
server_install_requires = get_install_requires() + [
    "opal-common=={}".format(about.__version__)
]


setup(
    name="opal-server",
    version=about.__version__,
    author="Or Weis, Asaf Cohen",
    author_email="or@permit.io",
    description="OPAL is an administration layer for Open Policy Agent (OPA), detecting changes"
    + " to both policy and data and pushing live updates to your agents. The opal-server creates"
    + " a pub/sub channel clients can subscribe to (i.e: acts as coordinator). The server also"
    + " tracks a git repository (via webhook) for updates to policy (or static data) and accepts"
    + " continuous data update notifications via REST api, which are then pushed to clients.",
    long_description_content_type="text/markdown",
    long_description=get_long_description(),
    url="https://github.com/permitio/opal",
    license_expression=about.__license__,
    packages=find_packages(include=("opal_server*",), exclude=("*.tests", "*.tests.*")),
    classifiers=[
        "Operating System :: OS Independent",
        "Programming Language :: Python",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
        "Programming Language :: Python :: 3.14",
        "Topic :: Internet :: WWW/HTTP :: HTTP Servers",
        "Topic :: Internet :: WWW/HTTP :: WSGI",
    ],
    # No upper limit: on a Python above one, pip installs an older OPAL release without a word.
    python_requires=">=3.14",
    install_requires=server_install_requires,
    cmdclass={"sdist": SdistWithSharedFiles},
    entry_points={
        "console_scripts": ["opal-server = opal_server.cli:cli"],
    },
)
