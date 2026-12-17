# ruff: noqa: INP001  # pytest imports these modules from their directory, not a package.
"""The server clones a scope's repository with git, without a checkout.

The clone's directory holds only its .git directory.
"""

from typing import TYPE_CHECKING

from helpers import compose, gitea_repo_url, list_seeded_repos, wait_until
from invariants import BASE_DIR_IN_CONTAINER, source_id

if TYPE_CHECKING:
    from helpers import OpalServerClient


def test_a_scope_clone_holds_only_its_git_dir(opal: OpalServerClient) -> None:
    url = gitea_repo_url(list_seeded_repos(1)[0])
    opal.put_scope("backend-probe", url)
    assert wait_until(
        lambda: opal.get_scope_policy("backend-probe").status_code == 200,
        timeout=300,
    ), "the probe scope never served"

    clone = f"{BASE_DIR_IN_CONTAINER}/{source_id(url)}"
    entries = compose("exec", "-T", "opal_server", "ls", "-A", clone).stdout.split()

    assert entries == [".git"], f"not a clone made with git: {entries}"
