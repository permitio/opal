# opal_common.confi.confi imports this module, so Confi is imported for type checkers
# only: the annotations stay strings.
from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast, override

import click
import typer
from opal_common.http_utils import redact_sensitive_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from click.types import OptionHelpExtra
    from opal_common.confi.confi import Confi
    from opal_common.confi.types import ConfiEntry
    from typer._click.core import Command as TyperClickCommand
    from typer.core import TyperGroup
    from typer.main import Typer

#: Where a context keeps the text of each option that the command line gives, by name.
_OPTION_TEXTS = "opal_common.confi.option_texts"


class SettingOption(click.Option):
    """A setting's option, which keeps the text that the command line gives it."""

    @override
    def handle_parse_result(
        self, ctx: click.Context, opts: Mapping[str, Any], args: list[str]
    ) -> tuple[Any, list[str]]:
        """Keep the option's text in the context, then read it as click does.

        An empty text of a boolean counts as not given, as an empty variable
        does: click would read it as false.
        """
        if self.type.name == click.BOOL.name and not opts.get(self.name, "").strip():
            opts = {name: text for name, text in opts.items() if name != self.name}
        if self.name in opts:
            ctx.meta.setdefault(_OPTION_TEXTS, {})[self.name] = opts[self.name]
        return super().handle_parse_result(ctx, opts, args)

    @override
    def get_help_extra(self, ctx: click.Context) -> OptionHelpExtra:
        """What ``--help`` shows after the option's text, its default without credentials.

        For a default that is computed, or is not text, click shows the
        setting's value: the environment may have set it.
        """
        extra = super().get_help_extra(ctx)
        if "default" in extra:
            extra["default"] = redact_sensitive_text(extra["default"])
        return extra


def create_click_cli(
    confi_entries: dict[str, ConfiEntry], callback: Callable[..., None]
) -> click.Group:
    """A click group with an option for each entry, which runs ``callback``.

    Args:
        confi_entries: The entries to make options of, by name.
        callback: Called with the click context and the options' values.

    Returns:
        The click group.
    """
    cli = callback
    # click reads eager options first: a key is read after its format, in any order of the two.
    read_by_others = {
        name
        for entry in confi_entries.values()
        if entry.delay is not None
        for name in entry.delay.reads
    }
    for name, entry in confi_entries.items():
        option_kwargs = entry.get_cli_option_kwargs()
        option_kwargs["is_eager"] = name in read_by_others
        # make the key fit cmd-style (i.e. kebab-case)
        adjusted_key = entry.key.lower().replace("_", "-")
        keys = [f"--{adjusted_key}", entry.key]
        # add flag if given (i.e '-t' option)
        if entry.flags is not None:
            keys.extend(entry.flags)
        # use lower case as the key, and as is (no prefix, and no case altering) as the name
        # see https://click.palletsprojects.com/en/7.x/options/#name-your-options
        cli = click.option(*keys, cls=SettingOption, **option_kwargs)(cli)
    # pass context
    cli = click.pass_context(cli)
    # wrap in group
    return click.group(invoke_without_command=True)(cli)


def get_cli_object_for_config_objects(
    config_objects: list[Confi],
    typer_app: Typer | None = None,
    help: str | None = None,  # noqa: A002  # public keyword argument
    on_start: Callable[..., object] | None = None,
) -> click.Group:
    """A click group with an option for each entry of the config objects.

    Args:
        config_objects: The config objects whose entries the options set.
        typer_app: A typer app whose commands the group runs.
        help: The group's help text.
        on_start: Called with the click context and the options before the
            options are saved into the config objects.

    Returns:
        The click group.
    """

    # callback to save CLI results back to objects
    def callback(ctx: click.Context, **kwargs: Any) -> None:
        if callable(on_start):
            on_start(ctx, **kwargs)

        # The value of an option that is not given is the setting's own: saved, it would count
        # as set, and no longer follow the settings it is computed from.
        texts = cast("dict[str, str]", ctx.meta.get(_OPTION_TEXTS, {}))
        given = {name: kwargs[name] for name in texts}
        for config_obj in config_objects:
            config_obj.apply_options(given, texts)

    if help is not None:
        callback.__doc__ = help
    # Create a merged config-entries map
    entries: dict[str, ConfiEntry] = {}
    for config_obj in config_objects:
        entries.update(config_obj.entries)
    # convert to a click-cli group
    click_group = create_click_cli(entries, callback)
    # add the typer app into our click group
    if typer_app is not None:
        # A typer app with a callback or more than one command is a group, as OPAL's are.
        typer_click_object = cast("TyperGroup", typer.main.get_command(typer_app))
        # add the app commands directly to out click app
        for name, cmd in typer_click_object.commands.items():
            click_group.add_command(_run_as_typer_does(cmd), name)
    return click_group


def _run_as_typer_does(command: TyperClickCommand) -> click.Command:
    """A click command that runs a typer command the way typer runs a command on its own.

    The click command hands its arguments to the typer command.

    typer carries its own copy of click, and a click group does not handle
    the exceptions that copy raises: a typer command's --help, a wrong option
    or an abort would end in a traceback and exit code 1. The command's own
    main() shows the help, the usage error or the abort, and exits with
    click's code for it.
    """

    def run(ctx: click.Context) -> None:
        command.main(args=ctx.args, prog_name=ctx.command_path, standalone_mode=True)

    return click.Command(
        command.name,
        callback=click.pass_context(run),
        help=command.help,
        short_help=command.short_help,
        hidden=command.hidden,
        add_help_option=False,
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )
