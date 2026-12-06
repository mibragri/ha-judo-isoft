"""Switch entities (stateful actions)."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .coordinator import JudoCoordinator, async_write

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: JudoCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([JudoVacationModeSwitch(coordinator, entry.entry_id)])


class JudoVacationModeSwitch(SwitchEntity, RestoreEntity):
    """Vacation mode toggle.

    The connectivity module exposes only write registers for vacation mode
    (no read state). The switch shows the last requested state, restored
    across restarts, and marks it as assumed.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "vacation_mode"
    _attr_icon = "mdi:beach"
    _attr_assumed_state = True
    _attr_is_on = False

    def __init__(self, coordinator: JudoCoordinator, entry_id: str) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry_id}_vacation_mode"
        self._attr_device_info = coordinator.device_info

    async def async_added_to_hass(self) -> None:
        """Restore the last requested state."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON

    async def async_turn_on(self, **kwargs) -> None:
        await async_write(self._coordinator.api.set_vacation_mode(True))
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await async_write(self._coordinator.api.set_vacation_mode(False))
        self._attr_is_on = False
        self.async_write_ha_state()
