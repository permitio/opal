"""The policy store backup is written to disk.

OpalClient.backup_store exports the policy store into a temporary file
beside the backup (aiofiles' NamedTemporaryFile with delete=False), then
moves it over the backup. It logs a failure instead of raising, so a backup
that is never written shows only in the logs. aiofiles before 23.2.0 failed
there on Python 3.12 and later: its NamedTemporaryFile read the ``delete``
attribute that Python 3.12 took off the standard library's wrapper.
"""

import json
from typing import TYPE_CHECKING, override

import pytest
from opal_client.client import OpalClient
from opal_client.policy_store.base_policy_store_client import BasePolicyStoreClient
from opal_common.tests.redaction_fixtures import capture_logs

if TYPE_CHECKING:
    from pathlib import Path

    from aiofiles.threadpool.text import AsyncTextIOWrapper

EXPORT = {"policies": {"rbac.rego": "package rbac"}, "data": {"users": ["alice"]}}


class ExportingStore(BasePolicyStoreClient):
    @override
    async def full_export(self, writer: AsyncTextIOWrapper) -> None:
        await writer.write(json.dumps(EXPORT))  # ty: ignore[missing-attribute]  # aiofiles adds write at runtime and has no stubs here


@pytest.mark.asyncio
async def test_backup_store_writes_the_export_to_the_backup_path(tmp_path: Path) -> None:
    backup = tmp_path / "backup" / "opa_backup.json"
    client = OpalClient(
        policy_store=ExportingStore(),
        data_updater=False,  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it
        policy_updater=False,  # ty: ignore[invalid-argument-type]  # False: no updater; client.py's annotation lacks it
        inline_opa_enabled=False,
        store_backup_path=str(backup),
    )

    with capture_logs() as logs:
        await client.backup_store()

    assert not [line for line in logs.text if "failed to backup" in line]
    assert json.loads(backup.read_text()) == EXPORT
    assert sorted(path.name for path in backup.parent.iterdir()) == [backup.name]
