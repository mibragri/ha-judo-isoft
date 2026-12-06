"""Base entity for the JUDO integration."""

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import JudoCoordinator


class JudoEntity(CoordinatorEntity[JudoCoordinator]):
    """An entity of one JUDO unit.

    Unique ids are the config entry id plus a key, as in every earlier
    version, so entities and their history survive updates.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: JudoCoordinator, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{key}"
        self._attr_device_info = coordinator.device_info
