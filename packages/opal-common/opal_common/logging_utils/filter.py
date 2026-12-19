from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from loguru import Record
else:
    # only loguru's type stub defines Record; inspect.signature evaluates signatures at runtime
    Record = dict


class ModuleFilter:
    """Filter logs by module name."""

    def __init__(
        self, exclude_list: list[str] | None = None, include_list: list[str] | None = None
    ) -> None:
        """[summary].

        Args:
            exclude_list (List[str], optional): module name (prefixes) to reject. Defaults
                to [].
            include_list (List[str], optional): module name (prefixes) to include (even if
                higher form is excluded). Defaults to [].

        Usage:
            ModuleFilter(["uvicorn"]) # exclude all logs coming from module name starting
            with "uvicorn"
            ModuleFilter(["uvicorn"], ["uvicorn.access]) # exclude all logs coming from
            module name starting with "uvicorn" except ones starting with "uvicorn.access")
        """
        self._exclude_list = exclude_list or []
        self._include_list = include_list or []

    def filter(self, record: Record) -> bool:
        """Whether a loguru record passes the filter.

        Args:
            record: The loguru record to check.

        Returns:
            True when the record's module name starts with an included prefix, or
            with no excluded one.
        """
        name: str = record["name"] or ""
        for module in self._include_list:
            if name.startswith(module):
                return True
        return all(not name.startswith(module) for module in self._exclude_list)
