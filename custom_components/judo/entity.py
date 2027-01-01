"""Base entities for the JUDO integration."""

from collections.abc import Callable, Sequence
from typing import Any

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .coordinator import JudoConfigEntry, JudoCoordinator
from .models import SOFTWELL, Family
from .removed import async_entity_is_back, async_remove_entity


class JudoEntityBase[CoordinatorT: DataUpdateCoordinator[Any]](
    CoordinatorEntity[CoordinatorT]
):
    """An entity of one JUDO unit.

    Unique ids are the config entry id plus a key, as in every earlier
    version, so entities and their history survive updates.
    """

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: CoordinatorT, unit: JudoCoordinator, key: str
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{unit.config_entry.entry_id}_{key}"
        self._attr_device_info = unit.device_info


class JudoEntity(JudoEntityBase[JudoCoordinator]):
    """An entity whose value or action goes to the module."""

    # Actions and the connectivity sensor stay available while the module
    # fails. Home Assistant skips unavailable entities in service calls, so
    # an automation closing the valve on a leak would silently do nothing; an
    # action that fails raises an error itself. Connectivity shows the failure.
    _always_available = False

    def __init__(self, coordinator: JudoCoordinator, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, coordinator, key)

    @property
    def available(self) -> bool:
        """Whether the entity is available (see _always_available)."""
        return self._always_available or super().available


@callback
def async_follow_model[DescriptionT: EntityDescription](
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    platform: Platform,
    descriptions: Sequence[DescriptionT],
    has: Callable[[DescriptionT, Family], bool],
    create: Callable[[DescriptionT], Entity],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entities the unit has, now and whenever it tells another model.

    What it does not have is removed, also from earlier versions, but only on the
    word of the unit itself. Before that, an unknown model gets what all have.
    """
    unit = entry.runtime_data.unit
    added: set[str] = set()

    @callback
    def update() -> None:
        family = unit.model.family if unit.model else SOFTWELL
        for description in descriptions:
            key = description.key
            if has(description, family):
                if key not in added:
                    added.add(key)
                    async_entity_is_back(hass, entry, platform, key)
                    async_add_entities([create(description)])
            elif unit.model_confirmed:
                added.discard(key)
                async_remove_entity(hass, entry, platform, key)

    update()
    entry.async_on_unload(unit.async_add_listener(update))
