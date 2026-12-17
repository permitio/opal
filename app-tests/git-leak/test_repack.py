# ruff: noqa: INP001  # pytest imports these modules from their directory, not a package.
"""Scope clone repack: repeated pushes must not pile up pack files.

Each scope fetch writes a pack file of its own (git runs with
fetch.unpackLimit=1 and no automatic maintenance), and nothing else merges
them, so without the repack a scope clone's objects/pack dir holds one pack
per fetch that brought something, forever.
"""

import os
import re
import time
from typing import TYPE_CHECKING, cast

import pytest
from helpers import RepoMutator, compose, gitea_repo_url, wait_until
from invariants import BASE_DIR_IN_CONTAINER, source_id

if TYPE_CHECKING:
    from pathlib import Path

    from helpers import GiteaAdmin, OpalServerClient

# The gate's bound. opal_server runs with it for this test only (see
# OPAL_TEST_REPACK_PACK_LIMIT in docker-compose.yml): 55 pushes against the
# code default of 50 would cost more than the two container recreates.
PACK_LIMIT = 5
PUSHES = PACK_LIMIT + 5

# The limit opal_server actually runs with, default PACK_LIMIT. Set it to 0
# (repacking off) to watch the gate fail: this branch with the limit at 0
# never repacks, which for this gate is exactly origin/master's behaviour.
_SERVER_LIMIT_ENV = "REPACK_GATE_SERVER_LIMIT"
_COMPOSE_LIMIT_ENV = "OPAL_TEST_REPACK_PACK_LIMIT"

_REPO = "mutation-repack"
_SCOPE = "repack"

# GitPolicyFetcher._repack_due_clone's INFO line.
_REPACK_LOG = re.compile(
    r"Repacked scope clone (?P<path>\S+) \(.*?\) in (?P<seconds>[\d.]+)s: "
    r"(?P<packs_before>\d+) packs \((?P<bytes_before>\d+) bytes\) -> "
    r"(?P<packs_after>\d+) \((?P<bytes_after>\d+) bytes\)"
)


def _pack_dir_names(sid: str) -> list[str]:
    """The names in the clone's pack dir.

    A missing dir FAILS the gate (compose raises): read as "no packs", a
    clone this test cannot see (the host-side source id not matching the
    server's, say) would pass it.
    """
    pack_dir = f"{BASE_DIR_IN_CONTAINER}/{sid}/.git/objects/pack"
    out = compose(
        "exec",
        "-T",
        "opal_server",
        "sh",
        "-c",
        f'[ -d "{pack_dir}" ] || {{ echo "no pack dir {pack_dir}" >&2; exit 3; }}; '
        f'ls -1A "{pack_dir}"',
    ).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def _pack_count_within_the_limit(sid: str) -> int:
    """The clone's ``pack-*.pack`` count, once it is at most PACK_LIMIT.

    The served hash moves as soon as the fetch lands, while the repack
    runs at the end of the sync pass that fetched, so a read can catch
    the new pack next to the old ones (limit + 1) until the repack is
    over. Without the repack it grows by one per fetch, and stays.
    """
    counts: list[int] = []

    def _within_the_limit() -> bool:
        packs = [n for n in _pack_dir_names(sid) if re.fullmatch(r"pack-.*\.pack", n)]
        counts.append(len(packs))
        return len(packs) <= PACK_LIMIT

    assert wait_until(_within_the_limit, timeout=60, interval=0.5), (
        f"the clone of {sid} still holds {counts[-1]} packs, over {PACK_LIMIT}: "
        "no repack merged them"
    )
    return counts[-1]


def _repack_log_entries(sid: str) -> list[dict[str, str]]:
    logs = compose("logs", "--no-log-prefix", "opal_server").stdout
    return [m.groupdict() for m in _REPACK_LOG.finditer(logs) if sid in m.group("path")]


def _served_hash(opal: OpalServerClient) -> str | None:
    # The bundle's hash is a str, when it has one.
    return cast("str | None", opal.get_scope_policy(_SCOPE).json().get("hash"))


def _recreate_opal_server(opal: OpalServerClient) -> float:
    started = time.monotonic()
    compose("up", "-d", "--no-deps", "--force-recreate", "opal_server")
    opal.wait_healthy()
    return time.monotonic() - started


@pytest.mark.timeout(1200)
@pytest.mark.allow_worker_restart
@pytest.mark.parametrize("refresh", ["all", "scope"])
def test_pushes_keep_pack_count_bounded(
    opal: OpalServerClient, gitea_admin: GiteaAdmin, tmp_path: Path, refresh: str
) -> None:
    """Push PUSHES commits, refreshing after each.

    The clone must come back to at most PACK_LIMIT packs each time, and the
    scope must serve the last push.

    Both ways a repack runs: ``all`` refreshes every scope (a sync pass,
    which repacks at its end), ``scope`` refreshes this one scope (outside
    any pass, so the refresh repacks right after its own sync).

    And the bound must have been EARNED: the count starts at the clone's own
    pack, builds up to the limit and drops back, and the server logged at
    least one repack of this clone that ended at one pack. Without those, a
    clone whose fetches stop writing packs (or that this test is not looking
    at) would pass the bound vacuously, here and on origin/master alike.
    """
    server_limit = os.environ.get(_SERVER_LIMIT_ENV, str(PACK_LIMIT))
    previous_limit = os.environ.get(_COMPOSE_LIMIT_ENV)
    sid = source_id(gitea_repo_url(_REPO))
    os.environ[_COMPOSE_LIMIT_ENV] = server_limit
    try:
        up_seconds = _recreate_opal_server(opal)
        print(  # noqa: T201  # the gate's measurements
            f"\n[repack gate] refresh {refresh}, limit {server_limit}: up in {up_seconds:.1f}s"
        )

        gitea_admin.create_repo(_REPO)
        opal.put_scope(_SCOPE, gitea_repo_url(_REPO))
        assert wait_until(lambda: opal.get_scope_policy(_SCOPE).status_code == 200, timeout=300), (
            "scope never served its first clone"
        )

        counts = [_pack_count_within_the_limit(sid)]
        mutator = RepoMutator(_REPO, tmp_path)
        loop_started = time.monotonic()
        for push in range(1, PUSHES + 1):
            sha = mutator.push_file("data.json", f'{{"push": {push}}}\n')
            if refresh == "all":
                opal.refresh_all()
            else:
                opal.refresh_scope(_SCOPE)
            assert wait_until(
                lambda sha=sha: _served_hash(opal) == sha, timeout=120, interval=0.5
            ), f"push {push} ({sha}) never served after a refresh"
            counts.append(_pack_count_within_the_limit(sid))
        loop_seconds = time.monotonic() - loop_started
        print(  # noqa: T201  # the gate's measurements
            f"[repack gate] {PUSHES} pushes in {loop_seconds:.1f}s; pack count "
            f"after the clone and after each refresh: {counts} (max {max(counts)})"
        )
        repacks = _repack_log_entries(sid)
        for entry in repacks:
            print(  # noqa: T201  # the gate's measurements
                f"[repack gate] repack: {entry['seconds']}s, "
                f"{entry['packs_before']} packs ({entry['bytes_before']} bytes) -> "
                f"{entry['packs_after']} ({entry['bytes_after']} bytes)"
            )

        bundle = opal.get_scope_policy(_SCOPE).json()
        assert bundle["hash"] == sha, "the scope does not serve the last push"
        assert [m["data"] for m in bundle["data_modules"]] == [f'{{"push": {PUSHES}}}\n'], (
            "the served bundle does not hold the last push's data.json"
        )
        assert counts[0] >= 1, f"the clone of {sid} holds no pack: {counts}"
        peak = counts.index(max(counts))
        assert max(counts) >= PACK_LIMIT - 1, (
            f"the pack count never built up to the limit and dropped: {counts} "
            "(are the fetches still writing packs?)"
        )
        assert min(counts[peak:]) < max(counts), (
            f"the pack count never built up to the limit and dropped: {counts} "
            "(are the fetches still writing packs?)"
        )
        assert repacks, f"the server log has no repack of {sid}"
        assert all(
            e["packs_after"] == "1" and int(e["packs_before"]) >= PACK_LIMIT for e in repacks
        ), f"a repack of {sid} did not merge the limit's packs into one: {repacks}"
    finally:
        # The default limit comes back FIRST: a failure in the cleanup below
        # (the server down, say) must not leave every later gate running at
        # this test's limit.
        if previous_limit is None:
            os.environ.pop(_COMPOSE_LIMIT_ENV, None)
        else:
            os.environ[_COMPOSE_LIMIT_ENV] = previous_limit
        try:
            try:
                # Before the recreate, as opal_multiworker does: a scope still
                # in the store would have the restored server clone it again.
                opal.delete_scope(_SCOPE)
            finally:
                down_seconds = _recreate_opal_server(opal)
                print(f"[repack gate] opal_server restored in {down_seconds:.1f}s")  # noqa: T201  # the gate's measurements
        finally:
            gitea_admin.delete_repo(_REPO)
