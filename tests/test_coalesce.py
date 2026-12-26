"""Regression tests for coalesced updates, runnable without Home Assistant.

Only the two Home Assistant names the module imports are stubbed; the module
under test is the real file. This checks the window contract, it is not a full
HA integration test.
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def callback(function):
    function._hass_callback = True
    return function


def load_module():
    core = types.ModuleType("homeassistant.core")
    core.CALLBACK_TYPE, core.Event, core.callback = object, object, callback
    event = types.ModuleType("homeassistant.helpers.event")
    event.async_call_later = Mock()
    stubs = {
        "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.core": core,
        "homeassistant.helpers": types.ModuleType("homeassistant.helpers"),
        "homeassistant.helpers.event": event,
    }
    path = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler/coalesce.py"
    spec = importlib.util.spec_from_file_location("coalesce_under_test", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class CoalesceTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.unsub = Mock()
        self.timer = Mock(return_value=self.unsub)
        self.module.async_call_later = self.timer

        class Sensor(self.module.CoalescedSensorMixin):
            available = True
            native_value = None

            def _recalculate(self):
                self.evaluations += 1
                self.native_value = self.source

        self.sensor = Sensor()
        self.sensor.hass = object()
        self.sensor.entity_id = "sensor.test"
        self.sensor.evaluations = 0
        self.sensor.source = 1
        self.sensor.async_write_ha_state = Mock()

    def close(self):
        self.timer.call_args.args[2](None)

    def test_burst_is_evaluated_once_with_the_last_value(self):
        for value in range(100):
            self.sensor.source = value
            self.sensor._schedule_update()
        self.assertEqual(self.sensor.evaluations, 0)
        self.timer.assert_called_once()
        self.close()
        self.assertEqual(self.sensor.evaluations, 1)
        self.assertEqual(self.sensor.native_value, 99)
        self.sensor.async_write_ha_state.assert_called_once()

    def test_a_change_after_the_window_opens_a_new_one(self):
        self.sensor._schedule_update()
        self.close()
        self.sensor._schedule_update()
        self.assertEqual(self.timer.call_count, 2)

    def test_unchanged_value_is_not_published(self):
        self.sensor._update_if_changed()
        self.sensor._update_if_changed()
        self.sensor.async_write_ha_state.assert_called_once()

    def test_becoming_unavailable_is_published(self):
        self.sensor._update_if_changed()
        self.sensor._recalculate = lambda: setattr(self.sensor, "available", False)
        self.sensor._update_if_changed()
        self.assertEqual(self.sensor.async_write_ha_state.call_count, 2)

    def test_window_never_exceeds_its_limit_and_runs_in_event_loop(self):
        for index in range(200):
            self.sensor.entity_id = f"sensor.test_{index}"
            self.sensor._unsub_window = None
            self.sensor._schedule_update()
            delay = self.timer.call_args.args[1]
            self.assertGreaterEqual(delay, self.sensor._window / 2)
            self.assertLessEqual(delay, self.sensor._window)
        self.assertTrue(getattr(self.timer.call_args.args[2], "_hass_callback", False))

    def test_removal_cancels_a_pending_evaluation(self):
        self.sensor._schedule_update()
        self.sensor._cancel_window()
        self.unsub.assert_called_once()
        self.assertIsNone(self.sensor._unsub_window)


if __name__ == "__main__":
    unittest.main()
