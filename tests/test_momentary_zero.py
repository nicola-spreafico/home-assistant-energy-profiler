"""A plug that reads 0 for a moment must not have its whole reading counted again."""

import asyncio
import unittest

from test_batched_publish import Hass, load


class MomentaryZeroTests(unittest.TestCase):
    def total(self, *readings, at_start="unknown"):
        hass = Hass()
        lifetime, _integrator, _binary = load(hass)
        hass.set("sensor.hw", at_start)
        sensor = lifetime.EnergyLifetimeSensor(
            hass, slug="plug_energy_lifetime", energy_source="sensor.hw")
        asyncio.run(sensor.async_added_to_hass())
        for reading in readings:
            hass.set("sensor.hw", reading)
        return float(sensor.native_value)

    def test_zero_while_running(self):
        self.assertAlmostEqual(self.total(0, 61.0, 61.1, at_start=61.0), 0.1)

    def test_energy_drawn_during_the_drop_is_kept(self):
        self.assertAlmostEqual(self.total(0, 61.3, at_start=61.0), 0.3)

    def test_small_reading_and_repeated_drops(self):
        self.assertAlmostEqual(self.total(0, 0.83, 0, 0.83, 0.84, at_start=0.83), 0.01)

    def test_zero_at_startup(self):
        self.assertAlmostEqual(self.total(0, 61.0, 61.1), 0.1)
        self.assertAlmostEqual(self.total(61.0, 61.1, at_start=0), 0.1)

    def test_return_slightly_below_the_previous_reading(self):
        self.assertAlmostEqual(self.total(0, 60.9, 61.0, at_start=61.0), 0.1)

    def test_unavailable_in_between(self):
        self.assertAlmostEqual(
            self.total("unavailable", 0, "unavailable", 61.0, 61.1, at_start=61.0), 0.1)

    def test_real_reset_counts_every_step(self):
        steps = [round(i * 0.1, 1) for i in range(0, 101)]  # 0 -> 10, past the old 7
        self.assertAlmostEqual(self.total(*steps, at_start=7.0), 10.0)

    def test_swap_with_a_newer_plug(self):
        self.assertAlmostEqual(self.total(0.83, 0.90, 1.5, at_start=142.0), 0.67)

    def test_large_delta_after_downtime_is_kept(self):
        self.assertAlmostEqual(self.total("unavailable", 73.0, at_start=61.0), 12.0)

    def test_running_energy_counts_from_its_first_step(self):
        hass = Hass()
        lifetime, _integrator, _binary = load(hass)
        hass.set("sensor.total", 0)
        hass.set("binary_sensor.on", "on")
        gated = lifetime.GatedEnergyAccumulator(
            hass, slug="plug_running", energy_source="sensor.total", gate_entity="binary_sensor.on")
        asyncio.run(gated.async_added_to_hass())
        hass.set("sensor.total", 0.4)
        self.assertAlmostEqual(float(gated.native_value), 0.4)


if __name__ == "__main__":
    unittest.main()
