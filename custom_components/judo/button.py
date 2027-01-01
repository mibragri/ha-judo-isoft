"""Button entities (stateless actions)."""

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    CMD_REGENERATION_START,
    CMD_VACATION_START,
    CMD_VALVE_CLOSE,
    CMD_VALVE_OPEN,
    DOMAIN,
)
from .coordinator import JudoConfigEntry
from .entity import JudoEntity, async_follow_model
from .removed import async_remove_entity

# The client decides which request goes first: closing the valve must not wait
# for another button that waits for its turn.
PARALLEL_UPDATES = 0


@dataclass(kw_only=True, frozen=True)
class JudoButtonDescription(ButtonEntityDescription):
    """Describes a JUDO button."""

    # Units without it may accept the command without doing what the button says.
    command: str
    # A second press while the first one waits for its turn would do it twice.
    once: bool = False


BUTTONS: tuple[JudoButtonDescription, ...] = (
    JudoButtonDescription(
        key="regeneration",
        translation_key="regeneration",
        command=CMD_REGENERATION_START,
        once=True,
    ),
    JudoButtonDescription(
        key="leakage_close",
        translation_key="leakage_close",
        command=CMD_VALVE_CLOSE,
    ),
    JudoButtonDescription(
        key="leakage_open",
        translation_key="leakage_open",
        command=CMD_VALVE_OPEN,
    ),
    # No button to end it: that opens the valve, also one a leak has closed.
    JudoButtonDescription(
        key="vacation_start",
        translation_key="vacation_start",
        command=CMD_VACATION_START,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons of a config entry."""
    # Up to 0.3.4 the vacation mode was a switch that could not be turned off.
    async_remove_entity(hass, entry, Platform.SWITCH, "vacation_mode")
    async_follow_model(
        hass,
        entry,
        Platform.BUTTON,
        BUTTONS,
        lambda desc, family: desc.command in family.commands,
        lambda desc: JudoButton(entry, desc),
        async_add_entities,
    )


class JudoButton(JudoEntity, ButtonEntity):
    """An action on the unit."""

    entity_description: JudoButtonDescription
    _always_available = True

    def __init__(
        self, entry: JudoConfigEntry, description: JudoButtonDescription
    ) -> None:
        """Initialize the button."""
        super().__init__(entry.runtime_data.unit, description.key)
        self.entity_description = description
        self._cloud = entry.runtime_data.cloud
        self._pressed = False

    async def async_press(self) -> None:
        """Send the action to the module."""
        if self._pressed and self.entity_description.once:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="action_pending"
            )
        self._pressed = True
        try:
            await self.coordinator.async_act(self.entity_description.command)
        finally:
            self._pressed = False
            if self._cloud is not None:
                # Also after a failure: the command may have arrived.
                self._cloud.async_follow_up()
