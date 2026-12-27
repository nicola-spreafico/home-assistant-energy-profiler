"""Batched publishing of the energy totals, without Home Assistant.

Home Assistant is replaced by a minimal state machine that calls listeners
synchronously, as the real one does for callbacks. The modules are the real files.
"""

import asyncio
import importlib
import random
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler"


class Hass:
    def __init__(self):
        self.data, self.values, self.listeners, self.timers, self.writes = {}, {}, {}, [], []
        self.states = self

    def get(self, entity_id):
        value = self.values.get(entity_id)
        return None if value is None else types.SimpleNamespace(state=str(value))

    def is_state(self, entity_id, state):
        return self.values.get(entity_id) == state

    def set(self, entity_id, value):
        if self.values.get(entity_id) == value:
            return
        self.values[entity_id] = value
        self.writes.append(entity_id)
        event = types.SimpleNamespace(data={"entity_id": entity_id, "new_state": self.get(entity_id)})
        for listener in list(self.listeners.get(entity_id, [])):
            listener(event)

    def track(self, _hass, entity_ids, action):
        for entity_id in entity_ids:
            self.listeners.setdefault(entity_id, []).append(action)
        return lambda: None

    def later(self, _hass, delay, action):
        entry = (delay, action)
        self.timers.append(entry)
        return lambda: self.timers.remove(entry) if entry in self.timers else None

    def tick(self):
        timers, self.timers = self.timers, []
        for _delay, action in timers:
            action(None)


class Entity:
    async def async_added_to_hass(self):
        pass

    async def async_will_remove_from_hass(self):
        pass

    async def async_get_last_sensor_data(self):
        return None

    async def async_get_last_state(self):
        return None

    def async_on_remove(self, _unsub):
        pass

    def async_write_ha_state(self):
        if self.entity_id.startswith("binary_sensor."):
            self.hass.set(self.entity_id, "on" if self._attr_is_on else "off")
        else:
            self.hass.set(self.entity_id, self.native_value)


class RestoreSensor(Entity):
    pass


class BinarySensorEntity(Entity):
    pass


class RestoreEntity:
    pass


def load(hass):
    names = (
        "homeassistant", "homeassistant.components", "homeassistant.components.sensor",
        "homeassistant.components.binary_sensor", "homeassistant.const",
        "homeassistant.core", "homeassistant.helpers", "homeassistant.helpers.event",
        "homeassistant.helpers.restore_state", "homeassistant.helpers.template",
        "batch_pkg.families", "batch_pkg.device",
    )
    stubs = {name: MagicMock() for name in names}
    stubs["homeassistant.components.sensor"].RestoreSensor = RestoreSensor
    stubs["homeassistant.components.binary_sensor"].BinarySensorEntity = BinarySensorEntity
    stubs["homeassistant.helpers.restore_state"].RestoreEntity = RestoreEntity
    const = stubs["homeassistant.const"]
    const.STATE_ON, const.STATE_UNAVAILABLE, const.STATE_UNKNOWN = "on", "unavailable", "unknown"
    stubs["homeassistant.core"].callback = lambda function: function
    stubs["homeassistant.helpers.event"].async_track_state_change_event = hass.track
    stubs["homeassistant.helpers.event"].async_call_later = hass.later
    package = types.ModuleType("batch_pkg")
    package.__path__ = [str(PACKAGE)]
    package.families = stubs["batch_pkg.families"]
    stubs["batch_pkg"] = package
    with patch.dict(sys.modules, stubs):
        return (
            importlib.import_module("batch_pkg.lifetime"),
            importlib.import_module("batch_pkg.integrator"),
            importlib.import_module("batch_pkg.binary_sensor"),
        )


class BatchedPublishTests(unittest.TestCase):
    def setUp(self):
        self.hass = Hass()
        lifetime, integrator, binary = load(self.hass)
        self.reading = 100.0
        self.hass.set("sensor.hw", self.reading)
        self.hass.set("sensor.price", 0.25)
        self.total = lifetime.EnergyLifetimeSensor(
            self.hass, slug="tv_energy_lifetime", energy_source="sensor.hw")
        self.running = lifetime.GatedEnergyAccumulator(
            self.hass, slug="tv_running_energy_lifetime",
            energy_source="sensor.tv_energy_lifetime", gate_entity="binary_sensor.tv_running")
        self.cost = integrator.EnergyCostIntegratorSensor(
            self.hass, slug="tv_energy_cost_lifetime",
            energy_source="sensor.tv_energy_lifetime", price_source="sensor.price")
        self.gate = binary._RunningBase(self.hass, slug="tv_running")
        self.gate._attr_is_on = False
        for entity in (self.total, self.running, self.cost, self.gate):
            entity.async_write_ha_state()
            asyncio.run(entity.async_added_to_hass())

    def use(self, kwh):
        self.reading += kwh
        self.hass.set("sensor.hw", round(self.reading, 6))

    def switch(self, on):
        self.gate._attr_is_on = on
        self.gate.async_write_ha_state()

    def test_a_burst_is_published_once_and_nothing_is_lost(self):
        self.hass.writes.clear()
        for _ in range(100):
            self.use(0.01)
        self.assertEqual(self.hass.writes.count("sensor.tv_energy_lifetime"), 0)
        self.assertEqual(len(self.hass.timers), 1)
        self.assertLessEqual(self.hass.timers[0][0], 5)
        self.hass.tick()
        self.assertEqual(self.hass.writes.count("sensor.tv_energy_lifetime"), 1)
        # Downstream moves in the same tick, with the whole of the energy.
        self.assertEqual(self.hass.writes.count("sensor.tv_energy_cost_lifetime"), 1)
        self.assertAlmostEqual(float(self.total.native_value), 1.0)
        self.assertAlmostEqual(float(self.cost.native_value), 0.25)
        self.assertEqual(self.hass.timers, [])

    def test_energy_goes_to_the_state_it_was_drawn_in(self):
        rng = random.Random(1)
        expected = {True: 0.0, False: 0.0}
        on = False
        for _ in range(2000):
            action = rng.random()
            if action < 0.1:
                on = not on
                self.switch(on)
            elif action < 0.3:
                self.hass.tick()
            else:
                kwh = rng.randint(1, 20) / 1000
                expected[on] += kwh
                self.use(kwh)
        self.hass.tick()
        self.assertAlmostEqual(float(self.running.native_value), expected[True], places=6)
        self.assertAlmostEqual(float(self.total.native_value), sum(expected.values()), places=6)

    def test_removal_cancels_the_publication(self):
        self.use(0.1)
        asyncio.run(self.total.async_will_remove_from_hass())
        self.assertEqual(self.hass.timers, [])
        self.switch(True)  # must not reach the removed entity
        self.assertEqual(float(self.hass.values["sensor.tv_energy_lifetime"]), 0.0)


if __name__ == "__main__":
    unittest.main()
