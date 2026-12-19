import re
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from loguru import Record
else:
    # only loguru's type stub defines Record; inspect.signature evaluates signatures at runtime
    Record = dict

# A `{name}` field of a loguru format string, with or without a format spec;
# `{{name}}` is literal text and `{extra[name]}` another field.
_NAME_FIELD = re.compile(r"(?<!\{)\{name(?=[:!}])")
_SHORT_NAME_KEY = "opal_short_name"
# A dotted name with more parts than this is shortened to its first and last parts.
_KEPT_NAME_PARTS = 2


class Formatter:
    """A loguru format for OPAL's text log output.

    The format shows a shortened logger name wherever it has a ``{name}``
    field. The shortened name goes into a record key of its own, which
    serialized output does not include: ``record["name"]`` keeps the full
    name for filters, serialized output and every other sink.
    """

    MAX_FIELD_LEN = 25

    def __init__(self, format_string: str) -> None:
        self.fmt = _NAME_FIELD.sub("{" + _SHORT_NAME_KEY, format_string)

    @staticmethod
    def shorten(content: str, length: int = MAX_FIELD_LEN) -> str:
        """``content`` cut to ``length`` characters.

        A dotted name keeps its first and last parts, and what is still too
        long ends in ``...``.
        """
        if len(content) > length:
            parts = content.split(".")
            if len(parts) > _KEPT_NAME_PARTS:
                content = f"{parts[0]}...{parts[-1]}"
        if len(content) > length:
            content = f"{content[: length - 3]}..."
        return content

    def format(self, record: Record) -> str:
        """Loguru's format function: adds the shortened name to the record.

        Args:
            record: The loguru record to format.

        Returns:
            The format string, whose ``{name}`` fields read the shortened name.
        """
        # A loguru record is a plain dict at runtime; the key is OPAL's own.
        cast("dict[str, object]", record)[_SHORT_NAME_KEY] = self.shorten(record["name"] or "", 40)
        return self.fmt
