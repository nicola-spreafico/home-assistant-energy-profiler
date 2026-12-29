"""Focused timer regression tests, runnable without a Home Assistant install.

Load the real debounce class from its AST to avoid stubbing the entire HA
platform. The callback marker models HA's callback/executor distinction.
This checks the timer contract; it is not a full HA integration test.
"""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


def callback(function):
    function._hass_callback = True
    return function


class DebounceTimerTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler/binary_sensor.py"
        tree = ast.parse(source.read_text())
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "_DebouncedPowerBase")
        self.timer = Mock(return_value=Mock())
        namespace = {
            "_RunningBase": object,
            "callback": callback,
            "async_call_later": self.timer,
            "HomeAssistant": object,
            "Event": object,
        }
        exec(compile(ast.Module(body=[cls], type_ignores=[]), str(source), "exec"), namespace)
        sensor = object.__new__(namespace["_DebouncedPowerBase"])
        sensor.hass = SimpleNamespace()
        sensor._pending = None
        sensor._unsub_timer = None
        sensor._attr_is_on = False
        sensor.async_write_ha_state = Mock()
        self.sensor = sensor

    def test_actual_timer_callable_is_marked_for_event_loop(self):
        self.sensor._schedule(True, 10)
        action = self.timer.call_args.args[2]
        self.assertTrue(getattr(action, "_hass_callback", False), "Unmarked timer wrappers run in HA's executor")

    def test_timer_commits_both_edges_and_clears_pending(self):
        for target in (True, False):
            self.sensor._schedule(target, 10)
            self.assertIs(self.sensor._pending, target)
            self.timer.call_args.args[2](None)
            self.assertIs(self.sensor._attr_is_on, target)
            self.assertIsNone(self.sensor._pending)
            self.assertIsNone(self.sensor._unsub_timer)
        self.assertEqual(self.sensor.async_write_ha_state.call_count, 2)

    def test_rescheduling_cancels_previous_timer(self):
        self.sensor._schedule(True, 10)
        cancel = self.sensor._unsub_timer
        self.sensor._schedule(False, 60)
        cancel.assert_called_once_with()
        self.assertIs(self.sensor._pending, False)

    def test_no_duplicate_write_when_state_is_unchanged(self):
        self.sensor._schedule(False, 0)
        self.timer.call_args.args[2](None)
        self.sensor.async_write_ha_state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
