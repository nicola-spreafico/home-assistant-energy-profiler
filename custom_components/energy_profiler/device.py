"""Per-device resolution and family selection.

`build_device_config` merges a device's YAML against the shared defaults and
decides which entity *families* it gets — the same conditional logic that lived
in the old generator's `main.py` (render_basics, render_self_sufficiency, ...).

Signals vs consumers: `running:` alone only creates the running gatekeeper
(built by the binary_sensor platform based on its presence, outside the family
selection). The cycles *family* is the analytics consumer and requires both
`running:` and `cycle_tracking:`.
"""

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    DOMAIN,
    SYSTEM_DEVICE_ID,
    SYSTEM_DEVICE_NAME,
    SELF_SUFFICIENCY_DEVICE_ID,
    SELF_SUFFICIENCY_DEVICE_NAME,
    SELF_CONSUMPTION_DEVICE_ID,
    SELF_CONSUMPTION_DEVICE_NAME,
    PROSUMPTION_DEVICE_ID,
    PROSUMPTION_DEVICE_NAME,
    CONF_ENERGY_PRICE,
    CONF_BATTERY_AVAILABLE_ENERGY,
    CONF_BATTERY_CHARGE_POWER,
    CONF_SOLCAST_FORECAST,
    CONF_POWER_FLOWS,
    CONF_ENERGY_FLOWS,
    CONF_NAME_SUFFIX,
    CONF_LIVE_UPDATE_INTERVAL,
    CONF_PERIODS,
    CONF_INSTANT_PERIODS,
    CONF_COST_PRECISION,
    CONF_NAME,
    CONF_RUNNING,
    CONF_CYCLE_TRACKING,
    CONF_STANDBY,
    FAMILY_POWER,
    FAMILY_ENERGY,
    FAMILY_RUNNING,
    FAMILY_CYCLES,
    FAMILY_STANDBY,
)

_LOGGER = logging.getLogger(__name__)

# Keys that a device may override from `defaults`.
_INHERITABLE = (
    CONF_ENERGY_PRICE,
    CONF_BATTERY_AVAILABLE_ENERGY,
    CONF_BATTERY_CHARGE_POWER,
    CONF_SOLCAST_FORECAST,
    CONF_POWER_FLOWS,
    CONF_LIVE_UPDATE_INTERVAL,
    CONF_PERIODS,
    CONF_INSTANT_PERIODS,
    CONF_COST_PRECISION,
)


def entity_label(slug: str, prefix: str) -> str:
    """The human-readable name of an entity, with its device prefix stripped.

    Entities carry `has_entity_name`, so Home Assistant renders them as
    "<device> <name>". The device already says which appliance this is, and
    repeating it would give "Dishwasher dishwasher_em_cycle_completed_cost".
    What is left is the measurement alone: "Cycle completed cost".

    Sentence case, per Home Assistant's own naming style — only the first word
    and proper nouns are capitalised.
    """
    label = slug.removeprefix(f"{prefix}_").replace("_", " ").strip()
    if not label:
        # A slug that *is* the prefix: nothing left to name it by.
        return slug.replace("_", " ")
    return label[0].upper() + label[1:]


def system_device_info() -> DeviceInfo:
    """The integration root device: configuration and appliance parent."""
    return DeviceInfo(
        identifiers={(DOMAIN, SYSTEM_DEVICE_ID)},
        name=SYSTEM_DEVICE_NAME,
        manufacturer="Energy Profiler",
        model="Integration system",
        entry_type=None,
    )


def _house_score_device_info(identifier: str, name: str, model: str) -> DeviceInfo:
    """Build one house-only score device under the integration root."""
    return DeviceInfo(
        identifiers={(DOMAIN, identifier)},
        name=name,
        manufacturer="Energy Profiler",
        model=model,
    )


def self_sufficiency_device_info() -> DeviceInfo:
    return _house_score_device_info(
        SELF_SUFFICIENCY_DEVICE_ID,
        SELF_SUFFICIENCY_DEVICE_NAME,
        "House self-sufficiency",
    )


def self_consumption_device_info() -> DeviceInfo:
    return _house_score_device_info(
        SELF_CONSUMPTION_DEVICE_ID,
        SELF_CONSUMPTION_DEVICE_NAME,
        "House self-consumption",
    )


def prosumption_device_info() -> DeviceInfo:
    return _house_score_device_info(
        PROSUMPTION_DEVICE_ID,
        PROSUMPTION_DEVICE_NAME,
        "House prosumption",
    )


def device_info_for(resolved: dict[str, Any]) -> DeviceInfo:
    """The device page for one profiled appliance.

    ``link_devices`` hangs every appliance off the system device, so the UI shows
    the house readings as the parent of the devices derived from them.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, resolved["prefix"])},
        name=resolved[CONF_NAME],
        manufacturer="Energy Profiler",
        model="Device profile",
    )


_FAMILY_DEVICE_NAMES = {
    FAMILY_ENERGY: "Energy",
    FAMILY_RUNNING: "Running",
    FAMILY_CYCLES: "Cycles",
    FAMILY_STANDBY: "Standby",
}


def family_device_info_for(resolved: dict[str, Any], family: str) -> DeviceInfo:
    """Return the logical child device that owns one analytics family.

    Power and the presentation-only status remain on the appliance device. The
    larger analytical families get their own child devices so Home Assistant's
    device pages stay navigable. Entity unique ids do not depend on this device
    identifier, therefore moving them preserves entity ids and recorder history.
    """
    family_name = _FAMILY_DEVICE_NAMES[family]
    return DeviceInfo(
        identifiers={(DOMAIN, f"{resolved['prefix']}:{family}")},
        name=f"{resolved[CONF_NAME]} · {family_name}",
        manufacturer="Energy Profiler",
        model=f"Device profile · {family_name}",
    )


@callback
def link_devices(hass: HomeAssistant, entry: ConfigEntry, devices: list[dict[str, Any]]) -> None:
    """Attach every device to its parent, once the platforms have created them.

    A DeviceInfo cannot name the parent any more: Home Assistant drops its
    ``via_device`` in 2027.8, and the ``via_device_id`` replacing it does not exist
    in the oldest release we support. Updating the registry works in all of them.
    Links already in place are left alone, so a normal restart writes nothing.
    """
    registry = dr.async_get(hass)
    ours = {
        identifier: device
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        for domain, identifier in device.identifiers
        if domain == DOMAIN
    }
    parents = dict.fromkeys(
        (SELF_SUFFICIENCY_DEVICE_ID, SELF_CONSUMPTION_DEVICE_ID, PROSUMPTION_DEVICE_ID),
        SYSTEM_DEVICE_ID,
    )
    for device in devices:
        prefix = device["prefix"]
        parents[prefix] = SYSTEM_DEVICE_ID
        for family in _FAMILY_DEVICE_NAMES:
            parents[f"{prefix}:{family}"] = prefix
    for identifier, parent_identifier in parents.items():
        device, parent = ours.get(identifier), ours.get(parent_identifier)
        if device and parent and device.via_device_id != parent.id:
            registry.async_update_device(device.id, via_device_id=parent.id)


def build_device_config(device: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Return a fully-resolved device spec: merged config + enabled families + prefix."""
    resolved = dict(device)

    for key in _INHERITABLE:
        if key not in resolved and key in defaults:
            resolved[key] = defaults[key]

    suffix = defaults.get(CONF_NAME_SUFFIX, "")
    resolved["prefix"] = f"{device[CONF_NAME]}{suffix}"

    # Not inheritable: `energy_flows` is a reading of the whole house, and a
    # device overriding it would be claiming a second house. What a device needs
    # to know is only whether the house baseline exists to be compared against.
    resolved["has_baseline"] = bool(defaults.get(CONF_ENERGY_FLOWS))

    resolved["families"] = _enabled_families(resolved)
    return resolved


def _enabled_families(resolved: dict[str, Any]) -> list[str]:
    """Decide which entity families to build, from what the config declares.

    Cost and the grid/solar/battery split are not families anymore: they are
    sub-blocks of each energy group's stack, driven by energy_price / power_flows.
    """
    families = [FAMILY_POWER, FAMILY_ENERGY]  # always on

    # running-energy group: same stack as the total, gated on the running signal
    if resolved.get(CONF_RUNNING):
        families.append(FAMILY_RUNNING)

    # run-cycle analytics: an explicit consumer of the running signal
    if resolved.get(CONF_CYCLE_TRACKING) is not None:
        if resolved.get(CONF_RUNNING):
            families.append(FAMILY_CYCLES)
        else:
            _LOGGER.warning(
                "Device %s enables cycle_tracking but has no 'running' block; the "
                "analytics need the running signal — skipping the cycles family",
                resolved["prefix"],
            )

    # standby (+cost) energy tracking
    if resolved.get(CONF_STANDBY):
        families.append(FAMILY_STANDBY)

    return families
