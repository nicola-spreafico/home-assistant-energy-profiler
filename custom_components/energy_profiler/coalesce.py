"""Coalesced updates for the *derived* sensors.

Two kinds of entity live in this integration, and only one of them can afford to
react to every event:

- **Accumulators** (lifetimes, splitters, costs) must see every tick: each one
  carries a delta that would otherwise be lost or attributed to the wrong mix.
  They still count every tick; the ones at the head of the chain only delay
  *publishing* the total (see :class:`BatchedPublishMixin`).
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
from time import monotonic
from zlib import crc32

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

# Seconds a window may stay open. Live power is what somebody watches on a
# dashboard, so it stays quick; comparisons against the house move slowly.
POWER_WINDOW = 5
CYCLE_WINDOW = 10
DAILY_WINDOW = 60
LONG_WINDOW = 300
# While there is no value yet (startup, sources still loading) waiting minutes
# for the first one would leave the dashboard empty: evaluate soon instead.
FIRST_VALUE_WINDOW = 10

# Seconds between the shared instants at which windows close.
TICK = 5

_LONG_PERIODS = (
    "_weekly", "_monthly", "_bimonthly", "_quarterly", "_yearly", "_lifetime",
)


def period_window(slug: str) -> float:
    """Window for a view over one period, from the cycle its slug ends with.

    Every published change is pushed to every open browser, so a number nobody
    can see moving should not be sent. A few minutes of consumption do not shift
    a month or a year, while a day is short enough to be followed. It also bounds
    how old the closing value of a period can be, which is why the short periods
    keep the short window.
    """
    if "_cycle_live_" in slug:
        # The run in progress is watched while it happens.
        return CYCLE_WINDOW
    return LONG_WINDOW if slug.removesuffix("_live").endswith(_LONG_PERIODS) else DAILY_WINDOW


_FLUSHERS = "energy_profiler_pending_publishers"


class BatchedPublishMixin:
    """Count every reading at once, publish the total on the next shared tick.

    For the accumulators that read a hardware counter. Everything downstream —
    split, costs, period meters — follows the published total by its deltas, so
    it moves on the same tick and loses nothing: a delta that covers five seconds
    is the sum of the readings in it. Only the head of the chain is delayed; a
    second delay further down would add up without batching anything more.
    """

    _unsub_publish: CALLBACK_TYPE | None = None

    @callback
    def _schedule_publish(self) -> None:
        if self._unsub_publish is not None:
            return
        now = monotonic()
        self._unsub_publish = async_call_later(
            self.hass, (now // TICK + 1) * TICK - now, self._publish_tick
        )

    @callback
    def _publish_tick(self, _now: datetime) -> None:
        self._unsub_publish = None
        self._publish()

    @callback
    def _publish(self) -> None:
        self.async_write_ha_state()

    @callback
    def flush(self) -> None:
        """Publish now whatever is waiting for the tick."""
        if self._unsub_publish is not None:
            self._unsub_publish()
            self._unsub_publish = None
            self._publish()

    @callback
    def _register_flusher(self) -> None:
        self.hass.data.setdefault(_FLUSHERS, {})[self.entity_id] = self.flush

    async def async_will_remove_from_hass(self) -> None:
        self.hass.data.get(_FLUSHERS, {}).pop(self.entity_id, None)
        if self._unsub_publish is not None:
            self._unsub_publish()
            self._unsub_publish = None
        await super().async_will_remove_from_hass()


@callback
def flush_device_energy(hass: HomeAssistant, prefix: str) -> None:
    """Publish a device's waiting energy before its running/standby state flips.

    That energy was drawn in the state being left. Published after the flip it
    would be credited to the wrong side, and missing from the cycle's snapshot.
    """
    flush = hass.data.get(_FLUSHERS, {}).get(f"sensor.{prefix}_energy_lifetime")
    if flush is not None:
        flush()


class CoalescedSensorMixin:
    """Evaluate once per window instead of once per source event.

    The host class provides ``_recalculate()``, which sets ``_attr_available``
    and ``_attr_native_value`` from the current states.
    """

    _window: float = DAILY_WINDOW
    _unsub_window: CALLBACK_TYPE | None = None

    @callback
    def _schedule_update(self, event: Event | None = None) -> None:
        """Open a window, unless one is already open."""
        if self._unsub_window is not None:
            return
        window = self._window
        if self.native_value is None:
            window = min(window, FIRST_VALUE_WINDOW)
        # Each entity has its own fixed point in the second half of the window, so
        # hundreds of siblings woken by one event do not all work in one pause.
        # That point is then moved back onto a tick shared by every entity: the
        # changes of one tick leave Home Assistant as one message, and a browser
        # redraws once. Unaligned, they left one by one, tens per second, and
        # kept every open dashboard busy redrawing.
        phase = 0.5 + (crc32(self.entity_id.encode()) % 1000) / 2000
        now = monotonic()
        deadline = (now + max(window * phase, TICK)) // TICK * TICK
        self._unsub_window = async_call_later(
            self.hass, deadline - now, self._close_window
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
