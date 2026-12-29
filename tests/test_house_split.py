"""Regression tests for the house solar/battery split, without Home Assistant.

Home Assistant is stubbed; the integration modules are the real files. This
checks the attribution arithmetic and what gets built, not the HA lifecycle.
"""

import importlib
import sys
import types
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler"
HA_MODULES = (
    "homeassistant", "homeassistant.components", "homeassistant.components.sensor",
    "homeassistant.const", "homeassistant.core", "homeassistant.helpers",
    "homeassistant.helpers.entity", "homeassistant.helpers.event",
)


class Entity:
    """Stand-in for the Home Assistant entity base classes."""

    def async_write_ha_state(self):
        pass


def load_modules():
    stubs = {name: MagicMock() for name in HA_MODULES}
    sensor = stubs["homeassistant.components.sensor"]
    sensor.SensorEntity = Entity
    sensor.RestoreSensor = type("RestoreSensor", (Entity,), {})
    stubs["homeassistant.const"].STATE_UNAVAILABLE = "unavailable"
    stubs["homeassistant.const"].STATE_UNKNOWN = "unknown"
    stubs["homeassistant.core"].callback = lambda function: function
    package = types.ModuleType("house_pkg")
    package.__path__ = [str(PACKAGE)]
    stubs["house_pkg"] = package
    with patch.dict(sys.modules, stubs):
        return importlib.import_module("house_pkg.house")


ENERGY = {
    "consumption": "sensor.use", "import": "sensor.imp",
    "production": "sensor.prod", "export": None, "has_balance": False,
}
POWER = {"load": "sensor.load", "grid": "sensor.grid", "battery": "sensor.batt"}


class HouseSplitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.house = load_modules()

    def setUp(self):
        self.states = {}
        self.hass = MagicMock()
        self.hass.states.get = lambda eid: (
            types.SimpleNamespace(state=str(self.states[eid])) if eid in self.states else None
        )

    def build(self, power=POWER):
        items = self.house.build(self.hass, {"power_flows": power} if power else {}, ENERGY)
        self.specs = {i["unique_id"]: i for i in items if isinstance(i, dict)}
        self.entities = {i.entity_id: i for i in items if not isinstance(i, dict)}
        self.total = self.entities["sensor.energy_profiler_self_energy_lifetime"]
        self.solar = self.entities.get("sensor.energy_profiler_self_energy_from_solar_lifetime")
        self.battery = self.entities.get("sensor.energy_profiler_self_energy_from_battery_lifetime")
        self.counters = {"sensor.use": 1000.0, "sensor.imp": 500.0}
        self.total._last = dict(self.counters)

    def flows(self, load, grid, battery):
        self.states.update({"sensor.load": load, "sensor.grid": grid, "sensor.batt": battery})

    def tick(self, counter, kwh, publish=True):
        self.counters[counter] += kwh
        self.total._async_on_change(types.SimpleNamespace(data={
            "entity_id": counter,
            "new_state": types.SimpleNamespace(state=str(self.counters[counter])),
        }))
        if publish:
            self.total.flush()

    def assert_split(self, solar, battery):
        self.assertAlmostEqual(float(self.solar._total), solar, places=6)
        self.assertAlmostEqual(float(self.battery._total), battery, places=6)

    def test_night_on_battery_then_a_sunny_morning(self):
        self.build()
        self.flows(700, 0, 700)
        for _ in range(100):
            self.tick("sensor.use", 0.01)
        self.assert_split(0, 1)
        self.flows(1000, 0, 250)
        for _ in range(100):
            self.tick("sensor.use", 0.01)
        self.assert_split(0.75, 1.25)
        self.assertAlmostEqual(float(self.total._total), 2.0, places=6)

    def test_readings_between_two_publications_are_all_counted(self):
        self.build()
        self.flows(1000, 0, 250)
        for _ in range(100):
            self.tick("sensor.use", 0.02, publish=False)
            self.tick("sensor.imp", 0.01, publish=False)
        self.assert_split(0, 0)
        self.total.flush()
        self.assert_split(0.75, 0.25)
        self.assertAlmostEqual(float(self.total._total), 1.0, places=6)
        self.total.flush()  # nothing waiting: must not attribute twice
        self.assert_split(0.75, 0.25)

    def test_night_on_the_grid_does_not_drift(self):
        self.build()
        self.flows(700, 695, 0)  # 5 W of disagreement between the two meters
        for _ in range(1000):
            self.tick("sensor.use", 0.01)
            self.tick("sensor.imp", 0.01)
        self.assertLessEqual(self.solar._total + self.battery._total, Decimal("0.0101"))

    def test_portions_never_run_backwards_and_follow_the_total(self):
        self.build()
        self.flows(1000, 500, 200)
        previous = (Decimal(0), Decimal(0))
        for _ in range(200):
            for counter, kwh in (("sensor.use", 0.02), ("sensor.imp", 0.01)):
                self.tick(counter, kwh)
                current = (self.solar._total, self.battery._total)
                self.assertTrue(current[0] >= previous[0] and current[1] >= previous[1])
                self.assertAlmostEqual(float(sum(current)), float(self.total._total), delta=0.0201)
                previous = current

    def test_energy_waits_while_the_flows_are_unreadable(self):
        self.build()
        self.flows("unavailable", 0, "unavailable")
        self.tick("sensor.use", 0.3)
        self.assert_split(0, 0)
        self.flows(700, 0, 700)
        self.tick("sensor.use", 0.1)
        self.assert_split(0, 0.4)

    def test_meter_reset_is_not_attributed(self):
        self.build()
        self.flows(700, 0, 700)
        self.tick("sensor.use", -900)
        self.tick("sensor.use", 900)
        self.assert_split(0, 0)

    def test_percentages_sum_to_100_and_need_energy(self):
        self.build()
        base = "sensor.energy_profiler_self_energy_from_"
        shares = [self.entities[f"{base}{c}_percentage_daily_live"] for c in ("solar", "battery")]
        self.states.update({f"{base}solar_daily": 0, f"{base}battery_daily": 0})
        shares[0]._recalculate()
        self.assertFalse(shares[0]._attr_available)
        self.states.update({f"{base}solar_daily": 1, f"{base}battery_daily": 3})
        for share in shares:
            share._recalculate()
        self.assertEqual([s._attr_native_value for s in shares], [25.0, 75.0])

    def test_every_period_is_built_once_with_its_own_source(self):
        self.build()
        for channel in ("solar", "battery"):
            for cycle in ("daily", "monthly", "yearly"):
                slug = f"energy_profiler_self_energy_from_{channel}"
                self.assertEqual(self.specs[f"{slug}_{cycle}"]["source"], f"sensor.{slug}_lifetime")
                self.assertEqual(
                    self.specs[f"{slug}_percentage_{cycle}"]["source"],
                    f"sensor.{slug}_percentage_{cycle}_live",
                )

    def test_without_two_channels_nothing_is_added(self):
        for power in (None, {"load": "sensor.load", "grid": "sensor.grid"}):
            self.build(power)
            self.assertIsNone(self.solar)
            self.assertFalse([s for s in self.specs if "from_" in s])
            self.tick("sensor.use", 0.5)
            self.assertAlmostEqual(float(self.total._total), 0.5)


if __name__ == "__main__":
    unittest.main()
