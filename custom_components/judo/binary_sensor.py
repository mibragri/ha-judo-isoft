"""Binary sensors for JUDO (e.g. connectivity status)."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import JudoCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: JudoCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([JudoConnectivity(coordinator, entry.entry_id)])


class JudoConnectivity(CoordinatorEntity[JudoCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: JudoCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_connectivity"
        self._attr_device_info = coordinator.device_info

    @property
    def available(self) -> bool:
        """Always available: a failing module is shown as disconnected."""
        return True

    @property
    def is_on(self) -> bool | None:
        """Whether the last refresh reached the module; unknown before the first."""
        if not self.coordinator.last_update_success:
            return False
        if self.coordinator.data is None:
            return None
        return True
