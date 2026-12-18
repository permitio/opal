"""Checks the credential files that git and the images' build context leave out.

.gitignore keeps environment files, private keys (OpenSSH's included), certificate
bundles, Terraform state and credentials files out of git, and .dockerignore keeps them
out of the build context the images are built from (context: . in CI and the release).
git itself decides what .gitignore ignores here, in a throwaway repository that holds the
repository's .gitignore and nothing else, so no global or local exclude file of the machine
counts. What .dockerignore leaves out follows Docker's matching rules (in_build_context),
since a docker build is too heavy for these tests.
"""

import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from conftest import ThrowawayRepo

ROOT = Path(__file__).resolve().parents[3]

# The one tracked file that a credential rule matches: public CA certificates without a key, which
# opal-common's trust-store test reads.
CERTIFICATE_FIXTURE = "packages/opal-common/opal_common/tests/emudhra_compromised_cas.pem"

# Credential files, at the root and deeper, that git must not pick up.
IGNORED_BY_GIT = [
    ".env",
    ".env.local",
    "docker/.env.production",
    "x.pem",
    "packages/opal-common/opal_common/tests/another_fixture.pem",
    "x.key",
    "packages/opal-server/server.key",
    "x.p12",
    "x.pfx",
    "terraform.tfstate",
    "infra/terraform.tfstate.backup",
    "credentials",
    "credentials.json",
    "packages/opal-client/credentials.yaml",
    # OpenSSH key files, which carry no extension: ssh-keygen's default names and <name>_rsa.
    "id_rsa",
    "id_rsa.pub",
    "id_dsa",
    "docker/id_ecdsa",
    "packages/opal-server/id_ed25519",
    "opal_rsa",
    "docker/opal_ecdsa",
    "packages/opal-client/opal_ed25519",
]

# What git must still see: the example environment file, Python modules whose names start with
# "credentials", and the certificate fixture.
KEPT_BY_GIT = [
    ".env.example",
    "docker/.env.example",
    "credentials.py",
    "packages/opal-common/opal_common/credentials_store.py",
    CERTIFICATE_FIXTURE,
]

# Credential files that the build context must leave out, at the root and deeper.
OUT_OF_BUILD_CONTEXT = [
    ".env",
    ".env.local",
    "packages/opal-server/.env",
    "x.pem",
    "packages/opal-client/opal_client/client.key",
    "x.key",
    "x.p12",
    "packages/opal-common/x.pfx",
    "terraform.tfstate",
    "infra/terraform.tfstate.backup",
    "credentials",
    "credentials.json",
    "packages/opal-server/credentials.yaml",
    "id_rsa",
    "id_dsa",
    "packages/opal-server/id_ecdsa",
    "packages/opal-common/id_ed25519.pub",
    "opal_rsa",
    "packages/opal-client/opal_ecdsa",
    "packages/opal-server/opal_ed25519",
    # A test module stays out with the rest of the tests, even named like a credentials module.
    "packages/opal-server/opal_server/tests/credentials_helpers.py",
]

# What a local build leaves in a checkout, which the build context must leave out too: pip
# packages a build/lib left by an earlier build whole, modules since deleted included.
LOCAL_BUILD_LEFTOVERS = [
    "packages/opal-common/build/lib/opal_common/config.py",
    "packages/opal-server/build/lib/opal_server/credentials_store.py",
    "packages/opal-client/dist/opal_client-0.10.0-py3-none-any.whl",
    "packages/opal-server/opal_server.egg-info/PKG-INFO",
    "packages/opal-common/opal_common/__pycache__/config.cpython-314.pyc",
    ".venv/bin/python",
]

# What the images build from, among it a Python module whose name starts with "credentials", and
# the lock and the workspace's pyproject.toml that docker/Dockerfile exports the requirements from.
IN_BUILD_CONTEXT = [
    "packages/opal-common/opal_common/credentials_store.py",
    "packages/opal-server/opal_server/server.py",
    "uv.lock",
    "pyproject.toml",
]


@pytest.fixture
def git_repo(throwaway_repo: ThrowawayRepo) -> Path:
    """Returns a repository that holds the repository's .gitignore and no other exclude file."""
    throwaway_repo.copy(".gitignore")
    git(throwaway_repo.root, throwaway_repo.home, "init", "--quiet")
    return throwaway_repo.root


def git(repo: Path, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs git in a repository without the machine's git configuration.

    Without it, the global ignore file and core.excludesFile of the machine count too.
    """
    git_path = shutil.which("git")
    assert git_path is not None, "git is not on PATH"
    return subprocess.run(
        [git_path, *args],
        cwd=repo,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def ignored_by_git(repo: Path, home: Path, path: str) -> bool:
    """Returns whether git ignores a path, tracked or not, by the repository's rules."""
    completed = git(repo, home, "check-ignore", "--no-index", "--quiet", path)
    if completed.returncode not in (0, 1):
        message = f"git check-ignore {path} failed: {completed.stderr}"
        raise RuntimeError(message)
    return completed.returncode == 0


def dockerignore_rules() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def in_build_context(path: str) -> bool:
    """Whether Docker keeps a path of the checkout in the build context.

    Docker reads .dockerignore so: the last rule that matches the path, or one of its parent
    directories, decides; a rule that starts with "!" keeps what it matches; "**" matches any
    number of directories, none included, and "*" matches within one name.
    """
    candidates = [PurePosixPath(path), *PurePosixPath(path).parents[:-1]]
    kept = True
    for rule in dockerignore_rules():
        pattern = rule.removeprefix("!").rstrip("/")
        if any(candidate.full_match(pattern) for candidate in candidates):
            kept = rule.startswith("!")
    return kept


@pytest.mark.parametrize("path", IGNORED_BY_GIT)
def test_git_ignores_credential_files(
    git_repo: Path, throwaway_repo: ThrowawayRepo, path: str
) -> None:
    assert ignored_by_git(git_repo, throwaway_repo.home, path)


@pytest.mark.parametrize("path", KEPT_BY_GIT)
def test_git_keeps_the_env_example_credentials_modules_and_the_fixture(
    git_repo: Path, throwaway_repo: ThrowawayRepo, path: str
) -> None:
    assert not ignored_by_git(git_repo, throwaway_repo.home, path)


def test_git_ignores_no_tracked_file(tmp_path: Path) -> None:
    """Checks that no tracked file is one that .gitignore matches."""
    completed = git(
        ROOT,
        tmp_path,
        "ls-files",
        "--cached",
        "--ignored",
        "--exclude-per-directory=.gitignore",
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""


@pytest.mark.parametrize("path", OUT_OF_BUILD_CONTEXT)
def test_the_build_context_leaves_out_credential_files(path: str) -> None:
    assert not in_build_context(path)


@pytest.mark.parametrize("path", IN_BUILD_CONTEXT)
def test_the_build_context_keeps_the_packages_modules(path: str) -> None:
    assert in_build_context(path)


@pytest.mark.parametrize("path", LOCAL_BUILD_LEFTOVERS)
def test_the_build_context_leaves_out_local_build_leftovers(path: str) -> None:
    assert not in_build_context(path)
