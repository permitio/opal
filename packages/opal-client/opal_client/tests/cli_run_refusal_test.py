"""``opal-client run`` refuses before it starts an engine on the settings a
worker refuses, and prints the refusal on stderr with any credential in it
masked, as OPAL's log masks it, then exits 1."""

import uvicorn
from opal_client import cli
from opal_common import corn_utils
from typer.testing import CliRunner

_TOKEN = "glpat-FAKE-CLI-0123456789"


def test_run_masks_a_credential_in_the_refusal(monkeypatch):
    """The refusal stands in for a check that repeats a URL with its
    credentials.

    Mutation: echoing the refusal as the check worded it prints the token.
    """
    starts = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: starts.append(args))
    monkeypatch.setattr(
        corn_utils, "run_gunicorn", lambda *args, **kwargs: starts.append(args)
    )
    monkeypatch.setattr(cli, "auth_settings_refusal", lambda key_settings: None)
    monkeypatch.setattr(
        cli,
        "public_key_refusal",
        lambda: f"Cannot start: https://oauth2:{_TOKEN}@git.example.com cannot",
    )

    result = CliRunner().invoke(cli.app, ["run"])

    assert result.exit_code == 1, result.output
    assert result.stderr == "Cannot start: https://***@git.example.com cannot\n"
    assert starts == []
