"""Connect the standalone and package names of stateful audit modules."""
import importlib
import sys


def publish_audit_module(short_name, loaded_name):
    package_name = "pcg_st9_texture_batch"
    qualified_name = f"{package_name}.{short_name}"
    try:
        package = importlib.import_module(package_name)
    except ModuleNotFoundError as exc:
        if exc.name == package_name:
            return  # A standalone source-index client may expose only this directory.
        raise
    module = vars(package).setdefault(
        short_name, sys.modules.get(short_name, sys.modules[loaded_name]),
    )
    sys.modules[short_name] = module
    sys.modules[qualified_name] = module
