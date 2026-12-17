"""From https://github.com/orweis/emport."""

import inspect
from pathlib import Path
from typing import TypeGuard, TypeIs

__author__ = "orw"


class ObjectUtils:
    """Helpers that find the members of a module by kind."""

    @staticmethod
    def is_derived_of(obj: type, possible_parent_class: type) -> bool:
        """Whether ``obj`` is a class with ``possible_parent_class`` in its MRO."""
        if hasattr(obj, "__bases__"):
            return possible_parent_class in inspect.getmro(obj)
        return False

    @staticmethod
    def get_members_who_are_instance_of[T](obj: object, class_type: type[T]) -> list[tuple[str, T]]:
        """The ``(name, value)`` members of ``obj`` that are instances of ``class_type``."""

        def is_instance(x: object) -> TypeIs[T]:
            return isinstance(x, class_type)

        return inspect.getmembers(obj, is_instance)

    @classmethod
    def get_class_members_who_derive_of[T](
        cls, obj: object, parent_class: type[T]
    ) -> list[tuple[str, type[T]]]:
        """The ``(name, class)`` members of ``obj`` that are subclasses of ``parent_class``.

        ``parent_class`` itself is left out.
        """

        def derives(x: object) -> TypeGuard[type[T]]:
            return (
                inspect.isclass(x)
                and cls.is_derived_of(x, parent_class)
                and list(inspect.getmro(x)).index(parent_class) != 0
            )

        return inspect.getmembers(obj, derives)


def emport_objects_by_class[T](
    from_path: str, cls: type[T], import_items: list[str] | None = None
) -> list[tuple[str, type[T]]]:
    """Wrap __import__ to import modules and filter only classes deriving from the given cls.

    Return a flat list of objects without the modules themselves.

    Args:
        from_path: dot separated package path
        cls: class to filter import contents by
        import_items: the items to import form the package path (can
            also be ['*'])

    Returns:
        a flat list of (name, class) pairs, filtered according to the
        given cls
    """
    results: list[tuple[str, type[T]]] = []
    import_items = import_items or ["*"]
    module_obj = __import__(from_path, globals(), locals(), import_items, 0)
    # direct objects
    clean_items = ObjectUtils.get_class_members_who_derive_of(module_obj, cls)
    results.extend(clean_items)
    # nested
    for _sub_name, sub_module in ObjectUtils.get_members_who_are_instance_of(
        module_obj, module_obj.__class__
    ):
        objects = ObjectUtils.get_class_members_who_derive_of(sub_module, cls)
        results.extend(objects)
    return results


def dynamic_all(init_file_path: str) -> list[str]:
    """Return a list of all the py files in a dir.

    Usage (in __init__.py file)::

        from emport import dynamic_all

        __all__ = dynamic_all(__file__)
    """
    target_modules = set()
    for module in Path(init_file_path).parent.glob("*.py*"):
        name = module.stem
        # A hidden file is no module of the package.
        if module.is_file() and not name.startswith(("_", ".")):
            target_modules.add(name)
    return list(target_modules)
