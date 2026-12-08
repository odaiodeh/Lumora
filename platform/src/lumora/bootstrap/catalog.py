"""Zero-infrastructure v4 Catalog loader shared by Control Plane and Zero-Vault receivers."""

from collections.abc import Iterable
from importlib import import_module

from lumora.bootstrap.settings.plugins import DEFAULT_PLUGINS
from lumora.catalog import Catalog
from lumora.programs import CORE_PROGRAMS_PLUGIN
from lumora.sdk import Plugin


def build_v4_catalog(modules: Iterable[str] = DEFAULT_PLUGINS) -> Catalog:
    """Load and validate all installed Tier-1 v4 Plugin manifests."""
    catalog = Catalog()
    catalog.register_plugin(CORE_PROGRAMS_PLUGIN)
    for module_name in dict.fromkeys(modules):
        module = import_module(module_name)
        plugin = getattr(module, "PLUGIN", None)
        if not isinstance(plugin, Plugin):
            raise ValueError(f"Plugin module {module_name!r} does not export PLUGIN")
        catalog.register_plugin(plugin)
    catalog.validate()
    return catalog
