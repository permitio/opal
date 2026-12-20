"""OPA's ``system.*`` modules.

A full policy bundle leaves them in place, and removes every other module the bundle no longer
has: which is which follows each module's package declaration only.

From 1.23.3 on OPA refuses them on its Policy API, unless its configuration allows their package.
For the health check policy, ``system.opal``, the client allows it in the OPA it starts, and that
one only. A module of the policy repository in such a package fails the policy update, and the log
says which module it is and what to do. A client that starts on such a repository is not ready,
unless it loaded a backup.
"""

import contextlib
import json
import re
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Any

import aiofiles
import httpx
import pytest
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_client.engine.options import OpaServerOptions
from opal_client.engine.runner import OpaRunner
from opal_client.policy.updater import PolicyUpdater
from opal_client.policy_store.opa_client import OpaClient
from opal_client.tests.inline_engine_exposure_test import _real_opa
from opal_client.tests.opa_argv_real_binary_test import OPA_BINARY, requires_opa
from opal_common.schemas.policy import DeletedFiles, PolicyBundle, RegoModule
from opal_common.schemas.store import StoreTransaction, TransactionType
from opal_common.tests.keyless_start import free_port
from opal_common.tests.log_capture import capture_records

APP_MODULE_WITH_A_SYSTEM_LINE = """# owned by team-a
package app.my_policy  # rules for the app

banner := `
package system.authz
`
"""

SYSTEM_MODULE = "# OPA's authorization policy\npackage system.authz\n\nallow := true\n"

APP = "package app\n\nallow := true\n"
MASK = 'package system.log\n\nimport rego.v1\n\nmask contains "/input/password"\n'
ALLOW_HEALTH = "server.apis.policy.allowed_packages={system.opal}"


def _opa_protects_packages() -> bool:
    if OPA_BINARY is None:
        return False
    version = subprocess.run(
        [OPA_BINARY, "version"], capture_output=True, text=True, timeout=10, check=True
    )
    found = re.search(r"^Version: (\d+)\.(\d+)\.(\d+)", version.stdout, re.MULTILINE)
    return found is not None and tuple(int(part) for part in found.groups()) >= (1, 23, 3)


requires_protecting_opa = pytest.mark.skipif(
    not _opa_protects_packages(),
    reason="needs an opa binary of 1.23.3 or later (see opa_argv_real_binary_test.py), the first "
    "that protects the system packages",
)


def _stored(modules: dict[str, str]) -> dict[str, list[dict[str, str]]]:
    """OPA's GET /v1/policies answer for these modules."""
    return {"result": [{"id": mid, "raw": raw} for mid, raw in modules.items()]}


def test_a_module_that_only_mentions_a_system_package_can_be_removed() -> None:
    stored = _stored({"app.rego": APP_MODULE_WITH_A_SYSTEM_LINE})

    removable = OpaClient._extract_modules_from_policies_json(stored)

    assert removable == {"app.rego": APP_MODULE_WITH_A_SYSTEM_LINE}


def test_a_system_module_is_kept() -> None:
    stored = _stored({"authz.rego": SYSTEM_MODULE, "app.rego": "package app\n"})

    removable = OpaClient._extract_modules_from_policies_json(stored)

    assert removable == {"app.rego": "package app\n"}


@contextlib.contextmanager
def _opa(
    options: OpaServerOptions | None = None, *, data_updater_enabled: bool = True
) -> Generator[OpaClient]:
    """A client of the real opa, started as the client starts it."""
    port = free_port()
    with _real_opa(options or OpaServerOptions(), port):
        yield OpaClient(f"http://127.0.0.1:{port}", data_updater_enabled=data_updater_enabled)


def _errors(records: list[dict[str, Any]]) -> list[str]:
    return [record["message"] for record in records if record["level"].name == "ERROR"]


def _health_policy() -> str:
    path = opal_client_config.OPA_HEALTH_CHECK_POLICY_PATH
    return (Path(__file__).parents[1] / path).read_text()


async def _report_updates(client: OpaClient) -> None:
    """Writes the health check policy as the client does: at its start and after each update."""
    path = opal_client_config.OPA_HEALTH_CHECK_POLICY_PATH
    await client.init_healthcheck_policy(path, _health_policy())
    for kind in (TransactionType.policy, TransactionType.data):
        await client.log_transaction(
            StoreTransaction(id="1", actions=["set"], transaction_type=kind, success=True)
        )


@requires_opa
@pytest.mark.asyncio
async def test_the_inline_opa_answers_the_health_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", True)

    with _opa() as client, capture_records() as records:
        await _report_updates(client)
        health = await client.get_data("/system/opal")

    assert isinstance(health, dict)
    assert (health["ready"], health["healthy"]) == (True, True)
    assert _errors(records.emitted) == []


@requires_protecting_opa
@pytest.mark.asyncio
@pytest.mark.parametrize("package", ["system", "system.authz", "system.log", "system.opalx"])
async def test_the_inline_opa_protects_the_other_system_packages(
    monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", True)

    with _opa() as client:
        response = await client.set_policy("a.rego", f"package {package}\n")

    assert response is not None
    assert response.status_code == 400


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_refused_health_policy_is_one_error_that_names_the_opa_setting() -> None:
    """An OPA that the client did not start, so that it could not allow the package."""
    with _opa() as client, capture_records() as records:
        await _report_updates(client)

    (error,) = _errors(records.emitted)
    assert "data.system.opal" in error
    assert 'add "system.opal" to server.apis.policy.allowed_packages' in error
    assert "policy API access to protected packages is not allowed" in error


@pytest.mark.parametrize("enabled", [True, False])
def test_the_health_package_is_allowed_only_with_the_health_policy_on(
    monkeypatch: pytest.MonkeyPatch, *, enabled: bool
) -> None:
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", enabled)
    monkeypatch.delenv("OPA_RUN_SET", raising=False)

    environment = OpaRunner().get_environment()

    assert environment.get("OPA_RUN_SET") == (ALLOW_HEALTH if enabled else None)


@requires_opa
@pytest.mark.asyncio
async def test_the_settings_in_opa_run_set_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    """OPA reads them from this variable, unless its command line has a --set."""
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", True)
    monkeypatch.setenv("OPA_RUN_SET", "default_decision=/app/allow,labels.team=a")

    with _opa() as client:
        await client.set_policy("app.rego", APP)
        await _report_updates(client)
        ready = await client.get_data("/system/opal/ready")
        await client.set_policy("label.rego", "package label\n\nteam := opa.runtime().config\n")
        config = await client.get_data("/label/team")

    assert ready is True
    assert isinstance(config, dict)
    assert config["default_decision"] == "/app/allow"
    assert config["labels"]["team"] == "a"


@pytest.mark.parametrize("given_in", ["config_file", "OPA_RUN_CONFIG_FILE", "OPA_RUN_SET"])
def test_an_allowed_packages_list_of_the_operator_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, given_in: str
) -> None:
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", True)
    monkeypatch.delenv("OPA_RUN_SET", raising=False)
    config_file = tmp_path / "opa.yaml"
    config_file.write_text("server: {apis: {policy: {allowed_packages: [system.log]}}}\n")
    options = OpaServerOptions()
    given = None
    if given_in == "config_file":
        options = OpaServerOptions(config_file=str(config_file))
    elif given_in == "OPA_RUN_CONFIG_FILE":
        monkeypatch.setenv(given_in, str(config_file))
    else:
        given = "server.apis.policy.allowed_packages={system.log}"
        monkeypatch.setenv(given_in, given)

    assert OpaRunner(options).get_environment().get("OPA_RUN_SET") == given


def test_a_config_file_without_the_list_leaves_the_health_package_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(opal_client_config, "OPA_HEALTH_CHECK_POLICY_ENABLED", True)
    monkeypatch.delenv("OPA_RUN_SET", raising=False)
    config_file = tmp_path / "opa.yaml"
    config_file.write_text("labels: {team: a}\n")

    for path in (config_file, tmp_path / "missing.yaml"):
        environment = OpaRunner(OpaServerOptions(config_file=str(path))).get_environment()
        assert environment["OPA_RUN_SET"] == ALLOW_HEALTH


def _bundle(
    commit: str,
    modules: dict[str, str],
    *,
    since: str | None = None,
    deleted: tuple[str, ...] = (),
) -> PolicyBundle:
    return PolicyBundle(
        manifest=[*modules, *deleted],
        hash=commit,
        old_hash=since,
        data_modules=[],
        policy_modules=[
            RegoModule(path=path, package_name=raw.split()[1], rego=raw)
            for path, raw in modules.items()
        ],
        deleted_files=DeletedFiles(policy_modules=[Path(path) for path in deleted]),
    )


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_refused_module_fails_the_update_and_is_named_with_what_to_do() -> None:
    with _opa() as client:
        with capture_records() as records, pytest.raises(RuntimeError, match="Giving up"):
            await client.set_policies(_bundle("1", {"app.rego": APP, "logs/mask.rego": MASK}))
        stored = await client.get_policies()
        # the next commit takes the module out of the repository
        await client.set_policies(
            _bundle("2", {"app.rego": APP}, since="1", deleted=("logs/mask.rego",))
        )
        version = await client.get_policy_version()

    (error,) = _errors(records.emitted)
    assert "logs/mask.rego (package system.log)" in error
    assert '"files" in OPAL_INLINE_OPA_CONFIG' in error
    assert "OPAL_POLICY_STORE_POLICY_PATHS_TO_IGNORE" in error
    assert 'add "system.log" to server.apis.policy.allowed_packages' in error
    assert stored == {"app.rego": APP}
    assert version == "2"


class _Repository:
    """The policy fetcher: answers with the policy repository's modules, as the server does."""

    policy_endpoint_url = "http://opal-server.example.com/policy"

    def __init__(self, modules: dict[str, str]) -> None:
        self.modules = modules

    async def fetch_policy_bundle(
        self, _directories: list[str], base_hash: str | None = None
    ) -> PolicyBundle:
        return _bundle(f"after-{base_hash}", self.modules)


def _policy_updater(
    monkeypatch: pytest.MonkeyPatch, store: OpaClient, repository: _Repository
) -> PolicyUpdater:
    updater = PolicyUpdater(
        token="client-token", pubsub_url="ws://127.0.0.1:1/ws", policy_store=store
    )
    monkeypatch.setattr(updater, "_policy_fetcher", repository)
    return updater


async def _answers(client: OpalClient) -> tuple[int, int]:
    """The status of the client's /ready and /healthy."""
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://opal-client") as api:
        return (await api.get("/ready")).status_code, (await api.get("/healthy")).status_code


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_client_that_starts_on_a_refused_module_is_ready_once_the_module_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _Repository({"app.rego": APP, "mask.rego": MASK})

    with _opa(data_updater_enabled=False) as store:
        updater = _policy_updater(monkeypatch, store, repository)
        client = OpalClient(policy_store=store, policy_updater=updater, data_updater=False)
        with pytest.raises(RuntimeError, match="Giving up"):
            await updater.update_policy(None, force_full_update=True)
        refused = await _answers(client)
        allowed = await store.get_data("/app/allow")
        repository.modules = {"app.rego": APP}
        await updater.update_policy(None, force_full_update=True)
        without_the_module = await _answers(client)

    assert allowed is True
    assert refused == (503, 503)
    assert without_the_module == (200, 200)


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_client_with_a_backup_is_ready_without_the_refused_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Offline mode: the loaded backup makes it ready, and the log names the missing module."""
    backup = tmp_path / "opa.json"
    backup.write_text(json.dumps({"policies": {"app.rego": APP}, "data": {}}))

    with _opa(data_updater_enabled=False) as store:
        updater = _policy_updater(
            monkeypatch, store, _Repository({"app.rego": APP, "mask.rego": MASK})
        )
        client = OpalClient(
            policy_store=store,
            policy_updater=updater,
            data_updater=False,
            offline_mode_enabled=True,
            store_backup_path=str(backup),
        )
        await client.load_store_from_backup()
        with capture_records() as records, pytest.raises(RuntimeError, match="Giving up"):
            await updater.update_policy(None, force_full_update=True)
        answers = await _answers(client)
        mask = await store.get_data("/system/log/mask")

    assert answers == (200, 200)
    assert mask == {}
    named = [
        error for error in _errors(records.emitted) if "mask.rego (package system.log)" in error
    ]
    assert len(named) == 1


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_refused_module_of_a_backup_is_named_too(tmp_path: Path) -> None:
    """A backup leaves out ``system.*``, and not the package ``system`` itself."""
    backup = tmp_path / "opa.json"
    backup.write_text(json.dumps({"policies": {"main.rego": "package system\n"}, "data": {}}))

    with _opa() as client, capture_records() as records:
        async with aiofiles.open(backup) as reader:
            with pytest.raises(RuntimeError, match="Giving up"):
                await client.full_import(reader)

    (error,) = _errors(records.emitted)
    assert "main.rego (package system)" in error


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_module_loaded_at_startup_and_ignored_in_the_repository_stays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Also once the repository deletes a file of the same id, which OPA would refuse as well."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mask.rego").write_text(MASK)
    monkeypatch.setattr(opal_client_config, "POLICY_STORE_POLICY_PATHS_TO_IGNORE", ["mask.rego"])

    with _opa(OpaServerOptions(files=["mask.rego"])) as client:
        changed = MASK.replace("password", "token")
        await client.set_policies(_bundle("1", {"app.rego": APP, "mask.rego": changed}))
        monkeypatch.setattr(opal_client_config, "POLICY_STORE_POLICY_PATHS_TO_IGNORE", [])
        await client.set_policies(_bundle("2", {}, since="1", deleted=("mask.rego",)))
        version = await client.get_policy_version()
        mask = await client.get_data("/system/log/mask")

    assert version == "2"
    assert mask == ["/input/password"]


@requires_protecting_opa
@pytest.mark.asyncio
async def test_a_module_whose_package_opa_allows_follows_the_repository(tmp_path: Path) -> None:
    config_file = tmp_path / "opa.yaml"
    config_file.write_text("server: {apis: {policy: {allowed_packages: [system.log]}}}\n")

    with _opa(OpaServerOptions(config_file=str(config_file))) as client:
        masks = []
        for bundle in (
            _bundle("1", {"app.rego": APP, "mask.rego": MASK}),
            _bundle("2", {"mask.rego": MASK.replace("password", "token")}, since="1"),
            _bundle("3", {}, since="2", deleted=("mask.rego",)),
        ):
            await client.set_policies(bundle)
            masks.append(await client.get_data("/system/log/mask"))

    assert masks == [["/input/password"], ["/input/token"], {}]


@requires_opa
@pytest.mark.asyncio
async def test_a_library_is_deleted_after_the_module_that_calls_it() -> None:
    """OPA refuses (400) to delete it before, and the bundle names it first."""
    library = "package lib\n\nimport rego.v1\n\ndouble(x) := x * 2\n"
    user = "package app\n\nfour := data.lib.double(2)\n"

    with _opa() as client:
        await client.set_policies(_bundle("1", {"lib.rego": library, "app.rego": user}))
        await client.set_policies(_bundle("2", {}, since="1", deleted=("lib.rego", "app.rego")))
        stored = await client.get_policies()

    assert stored == {}
