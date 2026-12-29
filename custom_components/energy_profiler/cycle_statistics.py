"""Permanent per-run history, as Home Assistant long-term statistics.

The ``cycle_completed_*`` sensors only hold the last run: the previous ones live in
the recorder's state history and go away with its purge. So each valid cycle also
writes one point per metric to the long-term statistics, which are never purged.
Like the Lean meters, it is one point per closed cycle, not one per hour.

They are *external* statistics (``energy_profiler:<prefix>_cycle_<metric>``): they
need no entity. Writing under the ``cycle_completed_*`` ids instead would raise a
"no longer has a state class" issue, and giving those sensors a state class would
make the recorder repeat the last run every hour.

Statistics hold one point per hour. Cycles that end within the same hour share it:
the point keeps their mean, minimum and maximum.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# metric -> (statistic suffix, unit, unit class)
_SERIES = {
    "duration": ("duration", "s", "duration"),
    "energy": ("energy", "kWh", "energy"),
    "cost": ("cost", "€", None),
    "from_self": ("energy_from_self", "kWh", "energy"),
    "from_grid": ("energy_from_grid", "kWh", "energy"),
    "from_solar": ("energy_from_solar", "kWh", "energy"),
    "from_battery": ("energy_from_battery", "kWh", "energy"),
    "savings": ("energy_from_grid_savings", "€", None),
    "grid_cost": ("energy_from_grid_cost", "€", None),
    "from_self_percentage": ("from_self_percentage", "%", "unitless"),
}


class CycleStatistics:
    """Writes the closed cycles of one device to the long-term statistics."""

    def __init__(self, hass: HomeAssistant, prefix: str) -> None:
        self._hass = hass
        self._prefix = prefix
        self._lock = asyncio.Lock()
        self._hour: datetime | None = None
        # metric -> values of the cycles that ended in self._hour
        self._values: dict[str, list[float]] = {}
        # metric -> point found in the database, written before a restart
        self._stored: dict[str, dict] = {}

    def statistic_id(self, metric: str) -> str:
        return f"{DOMAIN}:{self._prefix}_cycle_{_SERIES[metric][0]}"

    @callback
    def async_record(self, stop: datetime, values: dict[str, float]) -> None:
        """Store a valid cycle. A metric missing from ``values`` gets no point."""
        self._hass.async_create_task(
            self._async_record(stop, values), f"{DOMAIN} cycle statistics {self._prefix}"
        )

    async def _async_record(self, stop: datetime, values: dict[str, float]) -> None:
        hour = dt_util.as_utc(stop).replace(minute=0, second=0, microsecond=0)
        async with self._lock:  # two quick cycles must merge, not overwrite each other
            if hour != self._hour:
                self._stored = await self._async_stored(hour)
                self._hour, self._values = hour, {}
            for metric, value in values.items():
                self._values.setdefault(metric, []).append(value)
                self._write(metric, hour)

    async def _async_stored(self, hour: datetime) -> dict[str, dict]:
        """Points already in the database for this hour (a restart in between)."""
        ids = {self.statistic_id(metric): metric for metric in _SERIES}
        try:
            found = await get_instance(self._hass).async_add_executor_job(
                statistics_during_period,
                self._hass, hour, hour + timedelta(hours=1), set(ids), "hour", None,
                {"mean", "min", "max"},
            )
        except Exception as err:  # noqa: BLE001 - losing the merge beats losing the cycle
            _LOGGER.warning("%s: cannot read this hour's cycle statistics: %s", self._prefix, err)
            return {}
        return {
            ids[statistic_id]: rows[0]
            for statistic_id, rows in found.items()
            if rows and rows[0].get("start") == hour.timestamp() and rows[0].get("mean") is not None
        }

    @callback
    def _write(self, metric: str, hour: datetime) -> None:
        values = self._values[metric]
        low, high, means = min(values), max(values), list(values)
        if (stored := self._stored.get(metric)) is not None:
            # How many cycles it stood for is not on record: it weighs as one.
            means.append(stored["mean"])
            low, high = min(low, stored["min"]), max(high, stored["max"])
        suffix, unit, unit_class = _SERIES[metric]
        async_add_external_statistics(
            self._hass,
            StatisticMetaData(
                mean_type=StatisticMeanType.ARITHMETIC,
                has_sum=False,
                name=f"{self._prefix} cycle {suffix.replace('_', ' ')}",
                source=DOMAIN,
                statistic_id=self.statistic_id(metric),
                unit_class=unit_class,
                unit_of_measurement=unit,
            ),
            [StatisticData(start=hour, mean=sum(means) / len(means), min=low, max=high)],
        )
