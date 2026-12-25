"""Button entities (stateless actions)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import JudoApi
from .const import DOMAIN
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
)

# Only for units with a shut-off valve (VALVE_TYPES): elsewhere the module accepts
# the command, but the water keeps running.
LEAKAGE_BUTTONS: tuple[JudoButtonDescription, ...] = (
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
    coordinator = entry.runtime_data
    async_add_entities(JudoButton(coordinator, desc) for desc in BUTTONS)
    added = False

    @callback
    def update_leakage_buttons() -> None:
        """Add or remove the leakage buttons once it is known what the unit has."""
        nonlocal added
        if coordinator.has_valve and not added:
            async_add_entities(
                JudoButton(coordinator, desc) for desc in LEAKAGE_BUTTONS
            )
            added = True
        elif coordinator.has_valve is False:
            _remove_leakage_buttons(hass, entry)
            added = False

    update_leakage_buttons()
    entry.async_on_unload(coordinator.async_add_listener(update_leakage_buttons))


def _remove_leakage_buttons(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
    """Remove the buttons; up to 0.3.3 every unit had them."""
    ent_reg = er.async_get(hass)
    for desc in LEAKAGE_BUTTONS:
        if entity_id := ent_reg.async_get_entity_id(
            Platform.BUTTON, DOMAIN, f"{entry.entry_id}_{desc.key}"
        ):
            ent_reg.async_remove(entity_id)


class JudoButton(JudoEntity, ButtonEntity):
    """An action on the unit."""

    entity_description: JudoButtonDescription
    _always_available = True

    def __init__(
        self, coordinator: JudoCoordinator, description: JudoButtonDescription
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        """Send the action to the module."""
        await self.coordinator.async_write(
            self.entity_description.press_fn(self.coordinator.api)
        )
        if self.entity_description.refresh_cloud:
            # In the background: presses go one at a time, and a valve action
            # must not wait for myjudo.eu. Cancelled on unload.
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self.coordinator.async_refresh_cloud(), "judo cloud refresh"
            )
