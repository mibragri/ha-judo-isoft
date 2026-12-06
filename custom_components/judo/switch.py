"""Switch entities (stateful actions)."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import JudoConfigEntry, JudoCoordinator
from .entity import JudoEntity

# Writes go one at a time; the module serializes them anyway.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches of a config entry."""
    async_add_entities([JudoVacationModeSwitch(entry.runtime_data)])


class JudoVacationModeSwitch(JudoEntity, SwitchEntity, RestoreEntity):
    """Vacation mode toggle.

    The connectivity module exposes only write registers for vacation mode
    (no read state). The switch shows the last requested state, restored
    across restarts, and marks it as assumed.
    """

    _attr_translation_key = "vacation_mode"
    _attr_assumed_state = True
    _attr_is_on = False

    def __init__(self, coordinator: JudoCoordinator) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, "vacation_mode")

    @property
    def available(self) -> bool:
        """Always available: a failed refresh must not block an action.

        Home Assistant skips unavailable entities in service calls, so an
        automation closing the valve on a leak would silently do nothing. A
        write that fails raises an error itself.
        """
        return True

    async def async_added_to_hass(self) -> None:
        """Restore the last requested state."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch vacation mode on."""
        await self.coordinator.async_write(self.coordinator.api.set_vacation_mode(True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch vacation mode off."""
        await self.coordinator.async_write(
            self.coordinator.api.set_vacation_mode(False)
        )
        self._attr_is_on = False
        self.async_write_ha_state()
