"""Parent links of the device tree, set after the platforms created the devices."""

import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler"


class Registry:
    def __init__(self, *identifiers):
        self.devices = {
            i: types.SimpleNamespace(id=f"id-{i}", identifiers={("energy_profiler", i)}, via_device_id=None)
            for i in identifiers
        }
        self.writes = 0

    def async_update_device(self, device_id, *, via_device_id):
        self.writes += 1
        next(d for d in self.devices.values() if d.id == device_id).via_device_id = via_device_id


class LinkDevicesTests(unittest.TestCase):
    def setUp(self):
        package = types.ModuleType("ep_link")
        package.__path__ = [str(PACKAGE)]
        ha = {name: MagicMock() for name in (
            "homeassistant", "homeassistant.config_entries", "homeassistant.core",
            "homeassistant.helpers", "homeassistant.helpers.device_registry",
        )}
        ha["homeassistant.core"].callback = lambda function: function
        ha["homeassistant.helpers.device_registry"].DeviceInfo = dict
        ha["homeassistant.helpers"].device_registry = ha["homeassistant.helpers.device_registry"]
        patcher = patch.dict(sys.modules, {"ep_link": package, **ha})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [sys.modules.pop(m) for m in list(sys.modules) if m.startswith("ep_link")])
        self.device = importlib.import_module("ep_link.device")
        self.dr = ha["homeassistant.helpers.device_registry"]

    def link(self, registry, *prefixes):
        self.dr.async_get.return_value = registry
        self.dr.async_entries_for_config_entry.side_effect = lambda reg, _entry: list(reg.devices.values())
        self.device.link_devices(None, types.SimpleNamespace(entry_id="e"), [{"prefix": p} for p in prefixes])

    def test_tree_is_linked_once(self):
        registry = Registry("system", "house_energy", "oven_em", "oven_em:cycles")
        self.link(registry, "oven_em")
        self.assertEqual(
            {i: d.via_device_id for i, d in registry.devices.items()},
            {"system": None, "house_energy": "id-system", "oven_em": "id-system", "oven_em:cycles": "id-oven_em"},
        )
        self.assertEqual(registry.writes, 3)
        self.link(registry, "oven_em")
        self.assertEqual(registry.writes, 3)

    def test_missing_devices_are_skipped(self):
        registry = Registry("system", "oven_em:energy")
        self.link(registry, "oven_em")
        self.assertEqual(registry.writes, 0)

    def test_device_info_has_no_deprecated_parent(self):
        config = {"prefix": "oven_em", "name": "Oven"}
        for info in (
            self.device.system_device_info(), self.device.self_sufficiency_device_info(),
            self.device.device_info_for(config), self.device.family_device_info_for(config, "energy"),
        ):
            self.assertNotIn("via_device", info)


if __name__ == "__main__":
    unittest.main()
