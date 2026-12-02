"""Connect the standalone and package names of stateful audit modules."""
import sys


def publish_audit_module(short_name, loaded_name):
    package_name = "pcg_st9_texture_batch"
    qualified_name = f"{package_name}.{short_name}"
    module = sys.modules[loaded_name]
    package = sys.modules.get(package_name)
    if package is not None:
        module = vars(package).setdefault(short_name, module)
    sys.modules[short_name] = module
    sys.modules[qualified_name] = module
