"""Charging binary sensor."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import EvChargeCostConfigEntry
from .entity import EvChargeCostEntity

CHARGING = BinarySensorEntityDescription(
    key="charging",
    translation_key="charging",
    device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
)


SESSION_ACTIVE = BinarySensorEntityDescription(
    key="session_active",
    translation_key="session_active",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EvChargeCostConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    tracker = entry.runtime_data
    entities: list[BinarySensorEntity] = [ChargingBinarySensor(tracker, CHARGING)]
    if tracker.machine.use_connection:
        entities.append(SessionActiveBinarySensor(tracker, SESSION_ACTIVE))
    async_add_entities(entities)


class ChargingBinarySensor(EvChargeCostEntity, BinarySensorEntity):
    """Charging power in connection mode; confirmed session in legacy mode."""

    @property
    def is_on(self) -> bool:
        return self.tracker.machine.charging

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"detection_state": self.tracker.machine.state.value}


class SessionActiveBinarySensor(EvChargeCostEntity, BinarySensorEntity):
    """On throughout a connected session, including charging pauses."""

    @property
    def is_on(self) -> bool:
        return self.tracker.machine.session_active
