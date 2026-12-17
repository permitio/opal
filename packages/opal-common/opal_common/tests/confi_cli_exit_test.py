"""A Confi CLI exits as a command-line tool should.

That is, when one of its typer commands asks for help, gets a wrong option, aborts
or exits: with the exit code click gives, and a message instead of a traceback.

Confi builds the CLI's group with click and adds typer's commands to it;
typer carries its own copy of click, whose exceptions the group does not
handle. Each case runs the CLI in a new interpreter, which it exits.
"""

import subprocess
import sys
import textwrap

import pytest

_CLI = textwrap.dedent(
    """
    import typer
    from opal_common.confi import Confi, confi

    class Settings(Confi):
        CLI_EXIT_TEST_SETTING = confi.str(
            "CLI_EXIT_TEST_SETTING", "a", description="a setting"
        )

    app = typer.Typer()

    @app.command()
    def run(engine_type: str = typer.Option("uvicorn", help="the engine")):
        typer.echo(f"ran with {engine_type}")

    @app.command()
    def confirm():
        typer.confirm("Go on?", abort=True)

    @app.command()
    def stop():
        raise typer.Exit(3)

    Settings(prefix="OPAL_").cli(typer_app=app, help="test cli")
    """
)


def _cli(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # this interpreter, running the test's own CLI
        [sys.executable, "-c", _CLI, *args],
        check=False,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("args", [["--help"], ["run", "--help"]])
def test_help_exits_zero(args: list[str]) -> None:
    result = _cli(*args)

    assert result.returncode == 0, result.stderr
    assert "Usage:" in result.stdout
    assert "Traceback" not in result.stderr


def test_a_command_runs_with_its_option() -> None:
    result = _cli("run", "--engine-type", "gunicorn")

    assert result.returncode == 0, result.stderr
    assert "ran with gunicorn" in result.stdout


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["run", "--engine-type"], "requires an argument"),
        (["run", "--no-such-option"], "No such option"),
    ],
)
def test_a_usage_error_exits_two_with_its_message(args: list[str], message: str) -> None:
    result = _cli(*args)

    assert result.returncode == 2, result.stderr
    assert message in result.stderr
    assert "Traceback" not in result.stderr


def test_an_abort_exits_one() -> None:
    result = _cli("confirm", stdin="n\n")

    assert result.returncode == 1, result.stderr
    assert "Aborted" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_command_exit_code_is_the_process_exit_code() -> None:
    result = _cli("stop")

    assert result.returncode == 3, result.stderr
    assert "Traceback" not in result.stderr
