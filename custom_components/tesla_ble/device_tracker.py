"""Presence tracker: within Bluetooth range (home) or not (away).

Bluetooth range is the reliable presence signal for a car: adverts are
observed whenever the vehicle is nearby, regardless of whether the GATT
connection is idle. Automations should use this tracker or the connectivity
binary sensor rather than entity availability, which is a data-quality
signal.
"""

from __future__ import annotations

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.const import STATE_HOME, STATE_NOT_HOME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import TeslaBLEConfigEntry
from .entity import TeslaBLEEntity
from .manager import TeslaBLEManager


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TeslaBLEConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    manager: TeslaBLEManager = entry.runtime_data
    async_add_entities([TeslaPresenceTracker(manager)])


class TeslaPresenceTracker(TeslaBLEEntity, TrackerEntity):
    """Home while the vehicle answers over Bluetooth, away otherwise."""

    _attr_translation_key = "vehicle"
    _attr_icon = "mdi:car-electric"
    _attr_source_type = SourceType.BLUETOOTH_LE

    def __init__(self, manager: TeslaBLEManager) -> None:
        super().__init__(manager, "tracker", update_group="presence")

    @property
    def force_update(self) -> bool:
        """Let HA suppress unchanged states on the manager's half-second ticks."""
        return False

    @property
    def in_zones(self) -> list[str] | None:
        """Report the home zone while reachable, no zones otherwise."""
        return ["zone.home"] if self.manager.reachable else []

    if not hasattr(TrackerEntity, "in_zones"):

        @property
        def location_name(self) -> str:
            """Provide presence on earlier HA releases without zone lists."""
            return STATE_HOME if self.manager.reachable else STATE_NOT_HOME
