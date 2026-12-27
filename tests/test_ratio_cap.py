"""Regression tests for the ratio ceiling, runnable without Home Assistant.

Home Assistant is stubbed; split.py and house.py are the real files.
"""

import ast
import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler"


class Entity:
    """Stand-in for the Home Assistant entity base classes."""


def load_split():
    stubs = {
        name: MagicMock()
        for name in (
            "homeassistant", "homeassistant.components", "homeassistant.components.sensor",
            "homeassistant.const", "homeassistant.core", "homeassistant.helpers",
            "homeassistant.helpers.event", "ratio_pkg.const", "ratio_pkg.flows",
        )
    }
    sensor = stubs["homeassistant.components.sensor"]
    sensor.SensorEntity = Entity
    sensor.RestoreSensor = type("RestoreSensor", (Entity,), {})
    stubs["homeassistant.const"].STATE_UNAVAILABLE = "unavailable"
    stubs["homeassistant.const"].STATE_UNKNOWN = "unknown"
    stubs["homeassistant.core"].callback = lambda function: function
    package = types.ModuleType("ratio_pkg")
    package.__path__ = [str(PACKAGE)]
    stubs["ratio_pkg"] = package
    with patch.dict(sys.modules, stubs):
        return importlib.import_module("ratio_pkg.split")


class RatioCapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.split = load_split()

    def ratio(self, numerator, denominator, **kwargs):
        states = {"sensor.n": numerator, "sensor.d": denominator}
        hass = MagicMock()
        hass.states.get = lambda entity_id: types.SimpleNamespace(state=states[entity_id])
        sensor = self.split.EnergyRatioSensor(
            hass, slug="ratio", numerator="sensor.n", denominator="sensor.d", **kwargs
        )
        sensor._recalculate()
        return sensor

    def test_morning_after_a_night_on_battery_is_capped(self):
        self.assertEqual(self.ratio("7.326", "1.983", maximum=100.0)._attr_native_value, 100.0)

    def test_value_below_the_cap_is_unchanged(self):
        self.assertEqual(self.ratio("5", "20", maximum=100.0)._attr_native_value, 25.0)

    def test_other_ratios_are_not_capped(self):
        self.assertEqual(self.ratio("3", "2")._attr_native_value, 150.0)

    def test_negative_noise_is_still_floored(self):
        self.assertEqual(self.ratio("-0.01", "2", maximum=100.0)._attr_native_value, 0.0)

    def test_no_production_is_still_unavailable(self):
        self.assertFalse(self.ratio("3", "0", maximum=100.0)._attr_available)

    def test_small_moves_are_rounded_away(self):
        self.assertEqual(self.ratio("96.966681", "100")._attr_native_value, 96.97)

    def test_the_baseline_keeps_its_precision(self):
        exact = self.ratio("96.966681", "100", precision=self.split.BASELINE_DECIMALS)
        self.assertEqual(exact._attr_native_value, 96.966681)
        # Every baseline in house.py must ask for it: the advantages use it.
        source = (PACKAGE / "house.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("precision=BASELINE_DECIMALS"), 2)

    def test_only_self_consumption_asks_for_the_cap(self):
        tree = ast.parse((PACKAGE / "house.py").read_text(encoding="utf-8"))
        capped = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "EnergyRatioSensor":
                arguments = {k.arg: ast.unparse(k.value) for k in node.keywords}
                capped.setdefault(arguments["icon"], []).append(arguments.get("maximum"))
        self.assertEqual(
            capped,
            {"ICON_SUFFICIENCY": [None, None], "ICON_CONSUMPTION": ["100.0", "100.0"]},
        )


if __name__ == "__main__":
    unittest.main()
