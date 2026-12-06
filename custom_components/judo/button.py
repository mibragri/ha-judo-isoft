"""Button entities (stateless actions)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import JudoApi
from .coordinator import JudoConfigEntry, JudoCoordinator
from .entity import JudoEntity

# Writes go one at a time; the module serializes them anyway.
PARALLEL_UPDATES = 1


@dataclass(kw_only=True, frozen=True)
class JudoButtonDescription(ButtonEntityDescription):
    """Describes a JUDO button."""

    press_fn: Callable[[JudoApi], Awaitable[None]]
    # Fetch the cloud values afterwards: no local register shows the result,
    # only the cloud status does.
    refresh_cloud: bool = False


BUTTONS: tuple[JudoButtonDescription, ...] = (
    JudoButtonDescription(
        key="regeneration",
        translation_key="regeneration",
        press_fn=lambda api: api.start_regeneration(),
        refresh_cloud=True,
    ),
    # Activate leakage protection (close the main water valve).
    JudoButtonDescription(
        key="leakage_close",
        translation_key="leakage_close",
        press_fn=lambda api: api.close_leakage_valve(),
    ),
    # Deactivate leakage protection (open the main water valve).
    JudoButtonDescription(
        key="leakage_open",
        translation_key="leakage_open",
        press_fn=lambda api: api.open_leakage_valve(),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons of a config entry."""
    async_add_entities(JudoButton(entry.runtime_data, desc) for desc in BUTTONS)


class JudoButton(JudoEntity, ButtonEntity):
    """An action on the unit."""

    entity_description: JudoButtonDescription

    def __init__(
        self, coordinator: JudoCoordinator, description: JudoButtonDescription
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Always available: a failed refresh must not block an action.

        Home Assistant skips unavailable entities in service calls, so an
        automation closing the valve on a leak would silently do nothing. A
        write that fails raises an error itself.
        """
        return True

    async def async_press(self) -> None:
        """Send the action to the module."""
        await self.coordinator.async_write(
            self.entity_description.press_fn(self.coordinator.api)
        )
        if self.entity_description.refresh_cloud:
            await self.coordinator.async_refresh_cloud()
