# ruff: noqa: INP001  # pytest imports these modules from their directory, not a package.
import os
import time
from typing import TYPE_CHECKING

import pytest
import requests
from helpers import compose, gitea_repo_url, list_seeded_repos

if TYPE_CHECKING:
    from helpers import OpalServerClient


@pytest.mark.timeout(2400)
# The mid-test --force-recreate resets container-local /proc PIDs, so the
# fixture's before/after pid comparison spans two container generations —
# same exemption every force-recreating test in test_boot_states.py carries.
@pytest.mark.allow_worker_restart
def test_boot_loads_all_scopes(opal: OpalServerClient, repo_count: int) -> None:
    """Measure how long a fresh boot takes to *serve* all scope repos.

    On master boot-sync is serial and slow (the ~20-min problem at scale). PR1
    records the baseline (loose target, so it passes here as a baseline
    recorder); PR4 (boot parallelism) is what makes this a hard gate.

    Carry-forward for PR4: run with a tight ``BOOT_TARGET_SECONDS`` (the plan:
    120s @ 50 scopes) so the assertion actually gates the parallel-boot fix —
    with the default loose target it always passes and only records a number.

    We measure a **deterministic cold boot**: ``--force-recreate`` gives the
    container a fresh filesystem (opal_server mounts no volume at ``/opal``), so
    ``preload_scopes`` must cold-clone all N repos from the Redis scope store —
    exactly the fresh-pod scenario PR4 parallelizes. A plain ``restart`` would
    instead leave a run-dependent mix of complete on-disk clones (fast warm
    re-discover) and clones killed mid-flight by the restart (cold re-clone),
    making ``elapsed`` non-deterministic and a poor basis for PR4's tight gate.

    Completion is keyed on every scope's bundle being *served*
    (``GET /scopes/{id}/policy`` == 200), not on the ``repo_locks`` cache count:
    ``repo_locks`` is set at fetch *start*, so stopping the clock on it would end
    before the final clone finishes and undercount the boot-sync window this gate
    exists to measure.
    """
    n = repo_count
    repos = list_seeded_repos(n)
    scope_ids = [f"boot-{i}" for i in range(n)]
    for scope_id, name in zip(scope_ids, repos, strict=False):
        opal.put_scope(scope_id, gitea_repo_url(name))

    # Start the clock at the recreate, not after wait_healthy: preload_scopes()
    # runs in gunicorn's `when_ready` (before workers accept traffic), so by the
    # time /healthcheck answers, boot-sync may already be partly done — starting
    # the clock later would undercount it. --force-recreate wipes the container FS
    # so the scopes (still in Redis) are all cold-cloned by preload, a
    # deterministic fresh-boot measurement. --no-deps leaves redis/postgres/gitea
    # untouched.
    start = time.time()
    compose("up", "-d", "--no-deps", "--force-recreate", "opal_server")
    opal.wait_healthy(timeout=600)

    # Poll until every scope serves its bundle. Re-check only the not-yet-served
    # ones so the work drains as scopes come online; a not-yet-cloned scope
    # returns a non-200 quickly (it does not block), so this stays cheap.
    served = set()
    poll_deadline = time.time() + 1800
    while time.time() < poll_deadline:
        for scope_id in scope_ids:
            if scope_id in served:
                continue
            try:
                if opal.get_scope_policy(scope_id).status_code == 200:
                    served.add(scope_id)
            except requests.RequestException:
                pass
        if len(served) == n:
            break
        time.sleep(2)
    elapsed = time.time() - start

    boot_target_seconds = int(os.environ.get("BOOT_TARGET_SECONDS", "2000"))
    print(  # noqa: T201  # the boot time this test records
        f"boot served {len(served)}/{n} scopes in {elapsed:.1f}s (target {boot_target_seconds}s)"
    )
    assert len(served) == n, f"only {len(served)}/{n} scopes served after boot"
    assert elapsed < boot_target_seconds, f"boot too slow: {elapsed:.1f}s"
