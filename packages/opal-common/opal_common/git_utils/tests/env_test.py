"""The SSH environment of the policy repository's git (outside scopes mode).

The private key file is created readable by its owner only, before any
of the key is written. The git host's SSH key is trusted on first use:
ssh checks it against the server user's own known_hosts files (read,
never written) and against the server's record beside the key file,
records a host none of them names, and refuses a host whose key changed.
With GIT_SSH_KNOWN_HOSTS set, only the hosts and keys in that file are
taken, and nothing is recorded, with a key or without one. With neither,
the server gives ssh no options.
"""

import os
import shlex
import stat
from pathlib import Path

import pytest
from opal_common.config import opal_common_config
from opal_common.git_utils import env

_SSH_URL = "ssh://git@git.example.test/org/policy.git"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KEY_FILE", str(tmp_path / "keys" / "repo_key"))
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(env, "_SYSTEM_KNOWN_HOSTS", str(tmp_path / "no-system-file"))
    return home


def _ssh_argv(environment: dict[str, str]) -> list[str]:
    return shlex.split(environment["GIT_SSH_COMMAND"])


def _option(argv: list[str], name: str) -> str:
    values = [
        argv[i + 1].split("=", 1)[1]
        for i, arg in enumerate(argv)
        if arg == "-o" and argv[i + 1].startswith(f"{name}=")
    ]
    assert len(values) == 1, argv
    return values[0]


def test_the_key_file_is_never_readable_by_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not even before the key is in it whole.

    The file is made with mode 0600: with every later mode change a no-op,
    and no umask to narrow the mode it is made with, it still is 0600.
    """
    monkeypatch.setattr(env.os, "fchmod", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(env.os, "chmod", lambda *_args, **_kwargs: None)
    old = os.umask(0)
    try:
        path = env.save_ssh_key_to_pem_file("KEY_LINE_1_KEY_LINE_2")
    finally:
        os.umask(old)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "KEY\nLINE\n1\nKEY\nLINE\n2\n"


def test_a_key_file_left_readable_by_an_earlier_release_is_closed() -> None:
    key_file = Path(opal_common_config.GIT_SSH_KEY_FILE)
    key_file.parent.mkdir(parents=True)
    key_file.write_text("old key, longer than the new one\n")
    key_file.chmod(0o644)

    env.save_ssh_key_to_pem_file("new")

    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert key_file.read_text() == "new\n"


def test_host_keys_are_trusted_on_first_use_and_recorded_beside_the_key() -> None:
    argv = _ssh_argv(env.provide_git_ssh_environment(_SSH_URL, "KEY"))

    assert "StrictHostKeyChecking=no" not in " ".join(argv)
    assert _option(argv, "StrictHostKeyChecking") == "accept-new"
    record = Path(opal_common_config.GIT_SSH_KEY_FILE).parent / "opal_known_hosts"
    assert _option(argv, "UserKnownHostsFile") == str(record)
    assert _option(argv, "GlobalKnownHostsFile") == "/dev/null"
    assert _option(argv, "UpdateHostKeys") == "no"


def test_the_server_user_s_known_hosts_files_are_read_as_trusted(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image ships GitHub's keys in ~/.ssh/known_hosts.

    A host they name must have one of their keys.

    They are given to ssh as global files, which ssh never writes to.
    """
    user_file = isolated_home / ".ssh" / "known_hosts"
    user_file.parent.mkdir()
    user_file.write_text("github.com ssh-ed25519 AAAA\n")
    system_file = tmp_path / "ssh_known_hosts"
    system_file.write_text("")
    monkeypatch.setattr(env, "_SYSTEM_KNOWN_HOSTS", str(system_file))

    argv = _ssh_argv(env.provide_git_ssh_environment(_SSH_URL, "KEY"))

    assert _option(argv, "GlobalKnownHostsFile") == f"{user_file} {system_file}"


def test_a_known_hosts_setting_replaces_trust_on_first_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "known hosts dir" / "known_hosts"
    path.parent.mkdir()
    path.write_text("")
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(path))

    with pytest.raises(ValueError, match="whitespace"):
        env.provide_git_ssh_environment(_SSH_URL, "KEY")

    plain = tmp_path / "known_hosts"
    plain.write_text("")
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(plain))
    argv = _ssh_argv(env.provide_git_ssh_environment(_SSH_URL, "KEY"))

    assert _option(argv, "StrictHostKeyChecking") == "yes"
    assert _option(argv, "UserKnownHostsFile") == str(plain)
    assert _option(argv, "GlobalKnownHostsFile") == "/dev/null"


def test_a_known_hosts_setting_naming_no_readable_file_fails_with_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))

    with pytest.raises(ValueError, match="GIT_SSH_KNOWN_HOSTS"):
        env.provide_git_ssh_environment(_SSH_URL, "KEY")


def test_a_key_path_with_a_space_reaches_ssh_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_file = tmp_path / "with space" / "repo_key"
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KEY_FILE", str(key_file))
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(tmp_path / "kh"))
    (tmp_path / "kh").write_text("")

    argv = _ssh_argv(env.provide_git_ssh_environment(_SSH_URL, "KEY"))

    assert argv[argv.index("-i") + 1] == str(key_file)


def test_a_non_ssh_url_gets_no_ssh_environment() -> None:
    assert env.provide_git_ssh_environment("https://h/r.git", "KEY") == {}


def _known_hosts_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "known_hosts"
    path.write_text("git.example.test ssh-ed25519 AAAA\n")
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(path))
    return path


@pytest.mark.parametrize(
    "url", [_SSH_URL, "git@git.example.test:org/policy.git"], ids=["ssh", "scp"]
)
def test_without_a_key_a_known_hosts_setting_still_applies(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key in ~/.ssh or an agent's.

    ssh checks the host against the file, and finds its identities itself (no
    -i, no IdentitiesOnly).
    """
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    path = _known_hosts_file(tmp_path, monkeypatch)

    argv = _ssh_argv(env.provide_git_ssh_environment(url, None))

    assert argv[0] == "ssh"
    assert _option(argv, "StrictHostKeyChecking") == "yes"
    assert _option(argv, "UserKnownHostsFile") == str(path)
    assert _option(argv, "GlobalKnownHostsFile") == "/dev/null"
    assert "-i" not in argv
    assert not any(arg.startswith("IdentitiesOnly") for arg in argv), argv
    assert not Path(opal_common_config.GIT_SSH_KEY_FILE).exists()


def test_without_a_key_a_known_hosts_setting_naming_no_readable_file_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))

    with pytest.raises(ValueError, match="GIT_SSH_KNOWN_HOSTS"):
        env.provide_git_ssh_environment(_SSH_URL, None)
    with pytest.raises(ValueError, match="GIT_SSH_KNOWN_HOSTS"):
        env.validate_git_ssh_settings(_SSH_URL, None)


def test_without_a_key_or_a_known_hosts_setting_ssh_s_own_configuration_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No trust on first use without a key.

    ssh's own configuration checks the host (by default against
    ~/.ssh/known_hosts and /etc/ssh/ssh_known_hosts, refusing a host they do
    not name), which is stricter, and an operator's GIT_SSH_COMMAND,
    core.sshCommand or ~/.ssh/config stays in force.

    So the record's path is never used, and is not checked at start.
    """
    monkeypatch.setattr(
        opal_common_config, "GIT_SSH_KEY_FILE", str(tmp_path / "with space" / "key")
    )

    assert env.provide_git_ssh_environment(_SSH_URL, None) == {}
    env.validate_git_ssh_settings(_SSH_URL, None)
    with pytest.raises(ValueError, match="GIT_SSH_KEY_FILE"):
        env.validate_git_ssh_settings(_SSH_URL, "KEY")


@pytest.mark.parametrize("variable", ["GIT_SSH_COMMAND", "GIT_SSH"])
def test_without_a_key_a_known_hosts_setting_never_replaces_the_environment_s_ssh(
    variable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git runs the environment's GIT_SSH_COMMAND (or GIT_SSH) when it is given none.

    A command that would carry the known_hosts options would replace it, and
    the identity it names, so the server refuses, naming both, rather than
    drop either.
    """
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.setenv(variable, "ssh -i /keys/deploy_key")
    _known_hosts_file(tmp_path, monkeypatch)

    for check in (env.provide_git_ssh_environment, env.validate_git_ssh_settings):
        with pytest.raises(ValueError, match="OPAL_GIT_SSH_KNOWN_HOSTS") as refused:
            check(_SSH_URL, None)
        assert "OPAL_GIT_SSH_KNOWN_HOSTS" in str(refused.value)
        assert variable in str(refused.value)
    argv = _ssh_argv(env.provide_git_ssh_environment(_SSH_URL, "KEY"))
    assert "-i" in argv
