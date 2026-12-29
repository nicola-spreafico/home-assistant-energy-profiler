"""Per-run long-term statistics, driven by the real cycle engine."""

import asyncio
from datetime import datetime, timedelta, timezone
import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/energy_profiler"
T0 = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


class Restore:
    def async_write_ha_state(self):
        pass


class Recorder:
    """Keeps the points by (statistic, hour), like the statistics table."""

    def __init__(self):
        self.points, self.metadata, self.broken = {}, {}, False

    def add(self, _hass, metadata, statistics):
        self.metadata[metadata["statistic_id"]] = metadata
        for point in statistics:
            assert point["start"].minute == point["start"].second == point["start"].microsecond == 0
            self.points[metadata["statistic_id"], point["start"]] = point

    def read(self, _hass, start, end, ids, *_args):
        if self.broken:
            raise RuntimeError("database down")
        return {
            i: [{**p, "start": when.timestamp()}]
            for (i, when), p in self.points.items() if i in ids and start <= when < end
        }

    async def async_add_executor_job(self, function, *args):
        await asyncio.sleep(0)  # lets a second cycle in, as a real executor does
        return function(*args)


class Hass:
    def __init__(self):
        self.values, self.tasks = {}, []
        self.states, self.bus = self, MagicMock()

    def get(self, entity_id):
        value = self.values.get(entity_id)
        return None if value is None else types.SimpleNamespace(state=str(value))

    def async_create_task(self, coro, _name=None):
        self.tasks.append(coro)

    def run_tasks(self):
        async def run():
            tasks, self.tasks = self.tasks, []
            await asyncio.gather(*tasks)
        asyncio.run(run())


def load(recorder):
    base = "homeassistant.components.recorder"
    names = (
        "homeassistant", "homeassistant.components", "homeassistant.components.sensor",
        base, f"{base}.models", f"{base}.statistics", "homeassistant.const",
        "homeassistant.core", "homeassistant.helpers", "homeassistant.helpers.event",
        "homeassistant.util",
    )
    stubs = {name: MagicMock() for name in names}
    sensor = stubs["homeassistant.components.sensor"]
    sensor.RestoreSensor, sensor.SensorEntity = Restore, type("SensorEntity", (Restore,), {})
    stubs[base].get_instance = lambda _hass: recorder
    stubs[f"{base}.models"].StatisticData = dict
    stubs[f"{base}.models"].StatisticMetaData = dict
    stubs[f"{base}.statistics"].async_add_external_statistics = recorder.add
    stubs[f"{base}.statistics"].statistics_during_period = recorder.read
    const = stubs["homeassistant.const"]
    const.STATE_ON, const.STATE_OFF = "on", "off"
    const.STATE_UNAVAILABLE, const.STATE_UNKNOWN = "unavailable", "unknown"
    stubs["homeassistant.core"].callback = lambda function: function
    stubs["homeassistant.util"].dt.as_utc = lambda when: when.astimezone(timezone.utc)
    package = types.ModuleType("stats_pkg")
    package.__path__ = [str(PACKAGE)]
    stubs["stats_pkg"] = package
    with patch.dict(sys.modules, stubs):
        return (importlib.import_module("stats_pkg.cycle_statistics"),
                importlib.import_module("stats_pkg.cycles_tracker"))


class CycleStatisticsTests(unittest.TestCase):
    def setUp(self):
        self.hass, self.recorder = Hass(), Recorder()
        self.stats_module, self.tracker_module = load(self.recorder)
        self.restart()

    def restart(self):
        self.stats = self.stats_module.CycleStatistics(self.hass, "washer_em")

    def record(self, minutes, **values):
        self.stats.async_record(T0 + timedelta(minutes=minutes), values)

    def point(self, metric, hours=0):
        point = self.recorder.points.get((f"energy_profiler:washer_em_cycle_{metric}", T0 + timedelta(hours=hours)))
        return point and tuple(round(point[k], 6) for k in ("mean", "min", "max"))

    def test_each_hour_has_its_own_point(self):
        self.record(5, energy=0.5)
        self.record(65, energy=0.9)
        self.hass.run_tasks()
        self.assertEqual(self.point("energy"), (0.5, 0.5, 0.5))
        self.assertEqual(self.point("energy", 1), (0.9, 0.9, 0.9))

    def test_cycles_in_the_same_hour_are_merged(self):
        for minutes, energy in ((5, 0.1), (20, 0.2), (40, 0.6)):
            self.record(minutes, energy=energy)
        self.hass.run_tasks()
        self.assertEqual(self.point("energy"), (0.3, 0.1, 0.6))

    def test_restart_within_the_hour_keeps_the_earlier_cycle(self):
        self.record(5, energy=0.1)
        self.hass.run_tasks()
        self.restart()
        self.record(40, energy=0.3)
        self.hass.run_tasks()
        self.assertEqual(self.point("energy"), (0.2, 0.1, 0.3))

    def test_unreadable_database_does_not_lose_the_cycle(self):
        self.recorder.broken = True
        with self.assertLogs(level="WARNING"):
            self.record(5, energy=0.1)
            self.hass.run_tasks()
        self.assertEqual(self.point("energy"), (0.1, 0.1, 0.1))

    def cycle(self, limits=None, cost_after=2.25):
        metrics = [(name, f"sensor.{name}", MagicMock(), MagicMock()) for name in ("energy", "cost", "from_self")]
        tracker = self.tracker_module.CycleTrackerSensor(
            self.hass, slug="washer_count", device_prefix="washer_em", running_entity="binary_sensor.r",
            metrics=metrics, limits=limits, statistics=self.stats,
            **{name: MagicMock() for name in (
                "duration_accumulator", "completed_duration", "start_snapshot", "stop_snapshot",
                "completed_start", "completed_stop", "validation")})
        clock = self.tracker_module.dt_util.utcnow
        clock.return_value = T0 - timedelta(minutes=60)
        self.hass.values = {"sensor.energy": 10, "sensor.cost": 2, "sensor.from_self": 5}
        tracker._open_cycle()
        clock.return_value = T0 + timedelta(minutes=14)
        self.hass.values = {"sensor.energy": 10.5, "sensor.cost": cost_after, "sensor.from_self": 5.4}
        tracker._close_cycle()
        self.hass.run_tasks()

    def test_tracker_writes_a_valid_cycle_at_the_hour_it_ended(self):
        self.cycle()
        self.assertEqual(self.point("duration")[0], 4440)
        self.assertEqual(self.point("energy")[0], 0.5)
        self.assertEqual(self.point("cost")[0], 0.25)
        self.assertEqual(self.point("from_self_percentage")[0], 80)
        self.assertIsNone(self.point("energy_from_battery"))
        self.assertEqual({m["source"] for m in self.recorder.metadata.values()}, {"energy_profiler"})

    def test_discarded_cycle_writes_nothing(self):
        self.cycle(limits={"min_duration": timedelta(hours=2)})
        self.assertEqual(self.recorder.points, {})

    def test_missing_reading_writes_no_point(self):
        self.cycle(cost_after="unavailable")
        self.assertIsNone(self.point("cost"))
        self.assertEqual(self.point("energy")[0], 0.5)


if __name__ == "__main__":
    unittest.main()
