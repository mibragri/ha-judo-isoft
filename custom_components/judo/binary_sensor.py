"""Binary sensors for JUDO (connectivity)."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import JudoConfigEntry, JudoCoordinator
from .entity import JudoEntity

# Values come from the coordinator; nothing is fetched per entity.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors of a config entry."""
    async_add_entities([JudoConnectivity(entry.runtime_data)])


class JudoConnectivity(JudoEntity, BinarySensorEntity):
    """Whether the connectivity module answers."""

    _attr_translation_key = "connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: JudoCoordinator) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, "connectivity")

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
