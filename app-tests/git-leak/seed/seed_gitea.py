# ruff: noqa: INP001  # the seed image runs this file by its path.
"""Seed a Gitea instance with N policy repos for the OPAL git-leak test bed.

Idempotent: re-running creates only the missing repos. Each repo gets a
single commit containing a minimal OPA policy tree.

Env:
  GITEA_URL            e.g. http://gitea:3000
  GITEA_ADMIN_USER     admin username (created out-of-band by compose)
  GITEA_ADMIN_PASSWORD admin password
  REPO_COUNT           how many repos to ensure exist (default 50)
"""

import os
import sys
import time
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit, urlunsplit

import requests
from git import Actor, GitError, Repo

POLICY_REGO = """package example

default allow = false

allow {
    input.user == "admin"
}
"""

DATA_JSON = '{"roles": {"admin": ["read", "write"]}}\n'

# Reserved repos seeded in addition to the numeric ``policy-repo-NNNN`` set.
# These sit outside the range the boot/leak tests enumerate (so no test ever
# clones them) and back the resilience offline-hang test's "healthy" probe,
# which must force a fresh clone through the saturated executor rather than
# reuse a surviving on-disk clone. Keep in sync with ``HEALTHY_PROBE_REPO`` in
# ``helpers.py``.
RESERVED_REPOS = ("policy-repo-healthy-probe",)


def _wait_for_gitea(base_url: str, timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(f"{base_url}/api/v1/version", timeout=5).status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    msg = f"Gitea not reachable at {base_url} within {timeout}s"
    raise RuntimeError(msg)


def _ensure_token(base_url: str, user: str, password: str) -> str:
    name = "seed-token"
    resp = requests.post(
        f"{base_url}/api/v1/users/{user}/tokens",
        auth=(user, password),
        json={"name": name, "scopes": ["write:repository", "write:user"]},
        timeout=10,
    )
    if resp.status_code == 201:
        # Gitea answers the new token's secret as a str.
        return cast("str", resp.json()["sha1"])
    # token already exists -> delete then recreate (Gitea won't reveal an existing secret)
    requests.delete(
        f"{base_url}/api/v1/users/{user}/tokens/{name}",
        auth=(user, password),
        timeout=10,
    )
    resp = requests.post(
        f"{base_url}/api/v1/users/{user}/tokens",
        auth=(user, password),
        json={"name": name, "scopes": ["write:repository", "write:user"]},
        timeout=10,
    )
    resp.raise_for_status()
    return cast("str", resp.json()["sha1"])


def _ensure_repo(base_url: str, token: str, user: str, name: str) -> None:
    headers = {"Authorization": f"token {token}"}
    exists = requests.get(f"{base_url}/api/v1/repos/{user}/{name}", headers=headers, timeout=10)
    if exists.status_code == 200:
        return
    created = requests.post(
        f"{base_url}/api/v1/user/repos",
        headers=headers,
        json={"name": name, "private": False, "auto_init": False},
        timeout=10,
    )
    created.raise_for_status()


def _data_json_for(name: str) -> str:
    """Per-repo DISTINCT policy data.

    Every repo used to get byte-identical content, and the commit is made with a
    fixed author/message, so a repo's sha depended only on the wall-clock second
    it was pushed in — 20 repos pushed in a loop routinely share one. Two repos
    with the same sha serve byte-identical bundles, which silently breaks any
    test that distinguishes repos by served content: the precondition of
    ``test_scope_repoint_releases_old_repo_cache`` ("the scope switched to
    serving repo_b") can then never become true, and the gate burns its 300s poll
    and fails without ever reaching the cache-drain assertion it exists for.
    Embedding the repo name makes the tree — and therefore the sha — unique.
    """
    return DATA_JSON.replace("}}", f'}}, "repo": "{name}"}}')


def _push_policy(base_url: str, token: str, user: str, name: str, workdir: Path) -> None:
    repo_dir = workdir / name
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "example.rego").write_text(POLICY_REGO)
    (repo_dir / "data.json").write_text(_data_json_for(name))

    repo = Repo.init(repo_dir, initial_branch="main")
    repo.index.add(["example.rego", "data.json"])
    author = Actor("seed", "seed@example.com")
    repo.index.commit("seed policy", author=author, committer=author)

    # Inject credentials scheme-agnostically (works for http and https) rather
    # than string-replacing "http://", which would silently drop the creds if
    # GITEA_URL were ever https and produce an opaque auth failure.
    parts = urlsplit(base_url)
    push_url = urlunsplit(
        (parts.scheme, f"{user}:{token}@{parts.netloc}", f"/{user}/{name}.git", "", "")
    )
    origin = repo.create_remote("origin", push_url)
    origin.push(refspec="main:main")


def main() -> int:
    base_url = os.environ["GITEA_URL"].rstrip("/")
    user = os.environ["GITEA_ADMIN_USER"]
    password = os.environ["GITEA_ADMIN_PASSWORD"]
    count = int(os.environ.get("REPO_COUNT", "50"))

    _wait_for_gitea(base_url)
    token = _ensure_token(base_url, user, password)

    workdir = Path("/tmp/seed-work")  # noqa: S108  # the seed container's own scratch directory
    failures = []
    # the numeric set the boot/leak tests enumerate, plus the reserved repos
    # (e.g. the resilience offline-hang test's never-cloned healthy probe)
    names = [f"policy-repo-{i:04d}" for i in range(count)] + list(RESERVED_REPOS)
    for name in names:
        # Isolate per-repo failures: one bad push must not abort the loop and
        # leave an indeterminate subset seeded. Collect failures and exit
        # non-zero with a count so the harness sees a real seed error (and
        # `docker compose wait seed` surfaces it) instead of a later, confusing
        # load-gate timeout.
        try:
            _ensure_repo(base_url, token, user, name)
            # only push if the repo is empty (freshly created)
            head = requests.get(
                f"{base_url}/api/v1/repos/{user}/{name}/branches/main",
                headers={"Authorization": f"token {token}"},
                timeout=10,
            )
            if head.status_code != 200:
                _push_policy(base_url, token, user, name, workdir)
            print(f"seeded {name}", flush=True)  # noqa: T201  # the seed container's output
        # What Gitea's API, git (GitPython raises ValueError on push output it cannot read)
        # and the disk raise for one repo: report it, don't abort the loop.
        except (requests.RequestException, GitError, OSError, ValueError) as exc:
            failures.append((name, repr(exc)))
            print(f"FAILED {name}: {exc!r}", flush=True)  # noqa: T201  # see above

    total = len(names)
    if failures:
        print(  # noqa: T201  # the seed container's output
            f"ERROR: seeded {total - len(failures)}/{total} repos; "
            f"{len(failures)} failed (e.g. {failures[:3]})",
            flush=True,
        )
        return 1

    print(f"DONE: ensured {total} repos", flush=True)  # noqa: T201  # the seed container's output
    return 0


if __name__ == "__main__":
    sys.exit(main())
