"""A single-scope refresh published without a scope_id: the warning names the
missing key and the keys it had, not their values (clients may publish on
the topic too)."""

import pytest
from opal_common.tests.log_capture import capture_records
from opal_server.config import opal_server_config
from opal_server.scopes import task as scopes_task_module


class _Service:
    def __init__(self) -> None:
        self.synced = []

    async def sync_scope(self, **kwargs):
        self.synced.append(kwargs)


@pytest.mark.asyncio
async def test_a_refresh_with_no_scope_id_names_the_missing_key_not_the_values():
    task = scopes_task_module.ScopesPolicyWatcherTask.__new__(
        scopes_task_module.ScopesPolicyWatcherTask
    )
    scopes_task_module.BasePolicyWatcherTask.__init__(task, None)
    task._service = _Service()

    with capture_records() as logs:
        await task.trigger(
            opal_server_config.POLICY_REPO_WEBHOOK_TOPIC,
            {"scope": "s1", "token": "s3cr3t-value"},
        )

    lines = [r for r in logs.emitted if "invalid keyword args" in r["message"]]
    assert [(r["level"].name, r["message"]) for r in lines] == [
        (
            "WARNING",
            "Got invalid keyword args for single scope refresh: missing "
            "'scope_id', got keys ['scope', 'token']",
        )
    ]
    assert "s3cr3t-value" not in str([r["message"] for r in logs.emitted])
    assert task._service.synced == []
