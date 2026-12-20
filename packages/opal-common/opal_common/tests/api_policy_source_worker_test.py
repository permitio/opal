"""An API policy source leaves the worker's event loop free, and stops when it is told to.

The leader worker runs the source beside its requests and its clients'
connections, and waits for the source to stop before it ends.
"""

import asyncio
import io
import tarfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from opal_common.sources.api_policy_source import ApiPolicySource

#: Seconds a step that should take a moment gets on a slow machine.
MOMENT = 10


def _bundle(package: str) -> bytes:
    out = io.BytesIO()
    policy = f"package {package}\n".encode()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo("policy.rego")
        info.size = len(policy)
        tar.addfile(info, io.BytesIO(policy))
    return out.getvalue()


class _BundleServer:
    """Serves ``self.bundle`` once ``self.answers`` is set; ``self.asked`` says a request came."""

    def __init__(self) -> None:
        self.bundle = _bundle("v1")
        self.asked = asyncio.Event()
        self.answers = asyncio.Event()
        self.answers.set()

    async def handle(self, _request: web.Request) -> web.Response:
        self.asked.set()
        await self.answers.wait()
        return web.Response(body=self.bundle)


@asynccontextmanager
async def _source(bundles: _BundleServer, tmp_path: Path) -> AsyncGenerator[ApiPolicySource]:
    """A source of ``bundles`` that checks for a new one once it has loaded the first."""
    app = web.Application()
    app.router.add_get("/bundle.tar.gz", bundles.handle)
    async with TestServer(app) as server:
        source = ApiPolicySource(
            remote_source_url=str(server.make_url("")).rstrip("/"),
            local_clone_path=str(tmp_path / "clone"),
            polling_interval=3600,
            policy_bundle_path=str(tmp_path / "bundle.tar.gz"),
        )
        try:
            yield source
        finally:
            bundles.answers.set()
            # Again and again: a poll that outlives one cancel would keep a failed test's loop open.
            while source._polling_task is not None and not source._polling_task.done():
                source._polling_task.cancel()
                await asyncio.sleep(0.05)


async def _ends(task: asyncio.Task[None]) -> bool:
    """Whether ``task`` ends in a moment; wait_for would cancel it, and so hide that it does not."""
    done, _ = await asyncio.wait({task}, timeout=MOMENT)
    return bool(done)


@pytest.mark.asyncio
async def test_a_stop_during_a_download_ends_the_source(tmp_path: Path) -> None:
    """Mutation: retried as a failed download, the cancelled poll goes on, and the stop waits."""
    bundles = _BundleServer()
    async with _source(bundles, tmp_path) as source:
        await source.get_initial_policy_state_from_remote()
        bundles.asked.clear()
        bundles.answers.clear()
        source._start_polling_task(source.check_for_changes)
        await asyncio.wait_for(bundles.asked.wait(), MOMENT)

        stop = asyncio.create_task(source.stop())

        assert await _ends(stop)
        assert not bundles.answers.is_set()
