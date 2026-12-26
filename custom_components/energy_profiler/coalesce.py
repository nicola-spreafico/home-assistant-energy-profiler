"""Coalesced updates for the *derived* sensors.

Two kinds of entity live in this integration, and only one of them can afford to
react to every event:

- **Accumulators** (lifetimes, splitters, costs) must see every tick: each one
  carries a delta that would otherwise be lost or attributed to the wrong mix.
  They never use this module.
- **Derived views** (power shares, percentages, scores, ranking) hold no memory.
  Their value is a pure function of other states, so only the last evaluation
  matters and the intermediate ones are wasted work.

The waste is not marginal, because the derived views are chained. One tick of
the house consumption counter moves three house meters, hence the house
baseline, hence two comparisons per device and period, hence the ranking — which
reads *every* device and used to do so once per device that moved. The cost of
one reading therefore grew with the square of the number of devices, and a house
meter reporting every second was enough to saturate the event loop.

Here the first change opens a window, whatever else changes meanwhile is
absorbed, and a single evaluation runs when the window closes. It is a trailing
one-shot timer, not polling: with no changes, nothing runs.
"""

from __future__ import annotations

from datetime import datetime
from zlib import crc32

from homeassistant.core import CALLBACK_TYPE, Event, callback
from homeassistant.helpers.event import async_call_later

# Seconds a window may stay open. Live power is what somebody watches on a
# dashboard, so it stays quick; comparisons against the house move slowly.
POWER_WINDOW = 5
RATIO_WINDOW = 10
BASELINE_WINDOW = 30
RANKING_WINDOW = 30


class CoalescedSensorMixin:
    """Evaluate once per window instead of once per source event.

    The host class provides ``_recalculate()``, which sets ``_attr_available``
    and ``_attr_native_value`` from the current states.
    """

    _window: float = RATIO_WINDOW
    _unsub_window: CALLBACK_TYPE | None = None

    @callback
    def _schedule_update(self, event: Event | None = None) -> None:
        """Open a window, unless one is already open."""
        if self._unsub_window is not None:
            return
        # Each entity closes its window at its own fixed point between half and
        # the whole of it. Hundreds of siblings are woken by the same event, and
        # a shared deadline would bunch their work into one long pause.
        phase = 0.5 + (crc32(self.entity_id.encode()) % 1000) / 2000
        self._unsub_window = async_call_later(
            self.hass, self._window * phase, self._close_window
        )

    @callback
    def _close_window(self, _now: datetime) -> None:
        self._unsub_window = None
        self._update_if_changed()

    @callback
    def _update_if_changed(self) -> None:
        """Recalculate now, publishing only a value that is actually new.

        Most appliances are off most of the time: their share of zero is zero
        whatever the house is doing, and republishing it is pure noise.
        """
        before = (self.available, self.native_value)
        self._recalculate()
        if (self.available, self.native_value) != before:
            self.async_write_ha_state()

    @callback
    def _cancel_window(self) -> None:
        """Drop a pending evaluation; to be called when the entity is removed."""
        if self._unsub_window is not None:
            self._unsub_window()
            self._unsub_window = None

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_window()
        await super().async_will_remove_from_hass()
