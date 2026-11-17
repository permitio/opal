import os
from types import SimpleNamespace

from setuptools import find_packages, setup

here = os.path.abspath(os.path.dirname(__file__))
root = os.path.abspath(os.path.join(here, "../../"))
project_root = os.path.normpath(os.path.join(here, os.pardir))

print(project_root)


def get_package_metadata():
    metadata = {}
    with open(os.path.join(here, "../__packaging__.py")) as f:
        exec(f.read(), metadata)
    return SimpleNamespace(**metadata)


def get_relative_path(path):
    return os.path.join(here, os.path.pardir, path)


def get_long_description():
    readme_path = os.path.join(root, "README.md")

    with open(readme_path, "r", encoding="utf-8") as fh:
        return fh.read()


def get_install_requires():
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


about = get_package_metadata()
common_install_requires = get_install_requires()

setup(
    name="opal-common",
    version=about.__version__,
    author="Or Weis, Asaf Cohen",
    author_email="or@permit.io",
    description="OPAL is an administration layer for Open Policy Agent (OPA), detecting changes"
    + " to both policy and data and pushing live updates to your agents. opal-common contains"
    + " common code used by both opal-client and opal-server.",
    long_description_content_type="text/markdown",
    long_description=get_long_description(),
    url="https://github.com/permitio/opal",
    license=about.__license__,
    packages=find_packages(include=("opal_common*",)),
    classifiers=[
        "Operating System :: OS Independent",
        "License :: OSI Approved :: Apache Software License",
        "Programming Language :: Python",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Topic :: Internet :: WWW/HTTP :: HTTP Servers",
        "Topic :: Internet :: WWW/HTTP :: WSGI",
    ],
    # <3.14, not <3.13: the ceiling PR #924 added was justified by the CPython
    # concurrent.futures internals that opal-server's _DaemonThreadPoolExecutor
    # mirrors. That executor lives in opal-server, which keeps <3.13: CI runs
    # its tests on 3.11 and 3.12 only (its pygit2 pin had no cp313 wheel before
    # pygit2 1.21). This package depends on neither, and the CI 3.13 leg installs
    # it with pip, which enforces this field. (The executor guard was also
    # re-checked by hand on 3.13.14 in #960; that check is not CI-covered.)
    # 3.14 is untested, and the internals
    # that executor mirrors have already changed shape there, hence the cap.
    # >=3.11.4, the same in opal-client and opal-server: TarSafe extracts API
    # policy bundles with tarfile's data filter, which 3.11 has from 3.11.4.
    # TarSafe does not rely on that filter being sound (3.11.4-3.11.12 and
    # 3.12.0-3.12.10 can be led out of the folder through symlinks): it
    # refuses such bundles itself, on any patch release.
    python_requires=">=3.11.4,<3.14",
    install_requires=common_install_requires + about.get_install_requires(project_root),
)
