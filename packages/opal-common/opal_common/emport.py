"""From https://github.com/orweis/emport."""

import glob
import inspect
import os

__author__ = "orw"


class ObjectUtils(object):
    @staticmethod
    def is_derived_of(obj, possible_parent_class):
        if hasattr(obj, "__bases__"):
            return possible_parent_class in inspect.getmro(obj)
        else:
            return False

    @staticmethod
    def get_members_who_are_instance_of(obj, class_type):
        def filter(x):
            return isinstance(x, class_type)

        return inspect.getmembers(obj, filter)

    @classmethod
    def get_class_members_who_derive_of(cls, obj, parent_class):
        def filter(x):
            return (
                inspect.isclass(x)
                and cls.is_derived_of(x, parent_class)
                and list(inspect.getmro(x)).index(parent_class) != 0
            )

        return inspect.getmembers(obj, filter)


def emport_objects_by_class(from_path, cls, import_items=None):
    """Wrap __import__ to import modules and filter only classes deriving from
    the given cls Return a flat list of objects without the modules themselves.

    :param from_path: dot separated package path
    :param cls: class to filter import contents by
    :param import_items: the items to import form the package path (can
        also be ['*'])
    :return: a flat list of (name, class) pairs, filtered according to the
        given cls
    """
    results = []
    import_items = import_items or ["*"]
    module_obj = __import__(from_path, globals(), locals(), import_items, 0)
    # direct objects
    clean_items = ObjectUtils.get_class_members_who_derive_of(module_obj, cls)
    results.extend(clean_items)
    # nested
    for sub_name, sub_module in ObjectUtils.get_members_who_are_instance_of(
        module_obj, module_obj.__class__
    ):
        objects = ObjectUtils.get_class_members_who_derive_of(sub_module, cls)
        results.extend(objects)
    return results


def dynamic_all(init_file_path):
    """Return a list of all the py files in a dir usage (in __init__.py file) :

    from emport import dynamic_all __all__ = dynamic_all(__file__)
    """
    modules = glob.glob(os.path.join(os.path.dirname(init_file_path), "*.py*"))
    target_modules = set([])
    for module in modules:
        name = os.path.splitext(os.path.basename(module))[0]
        if os.path.isfile(module) and not name.startswith("_"):
            target_modules.add(name)
    return list(target_modules)
