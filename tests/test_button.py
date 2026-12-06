"""Tests for the action buttons."""

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import FakeJudo, entity_id, make_entry, next_cycle, setup_entry


@pytest.mark.parametrize(
    ("key", "register"),
    [
        ("regeneration", "350000"),
        ("leakage_close", "3C00"),
        ("leakage_open", "3D00"),
    ],
)
async def test_press_writes_the_register(
    hass: HomeAssistant, judo: FakeJudo, key: str, register: str
) -> None:
    """Each button writes its register once."""
    entry = make_entry()
    await setup_entry(hass, entry)
    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id(hass, entry, "button", key)},
        blocking=True,
    )
    assert judo.writes == [register]


@pytest.mark.parametrize(
    ("key", "register"),
    [
        ("regeneration", "350000"),
        ("leakage_close", "3C00"),
        ("leakage_open", "3D00"),
    ],
)
async def test_failed_press_raises(
    hass: HomeAssistant, judo: FakeJudo, key: str, register: str
) -> None:
    """A failed write is reported to the user, not swallowed (J5)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.status[register] = 500
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id(hass, entry, "button", key)},
            blocking=True,
        )
    assert err.value.translation_key == "write_failed"


async def test_actions_work_after_a_failed_refresh(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A leak automation must reach the valve even when the last refresh failed (I1)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.broken.add("2800")
    await next_cycle(hass, freezer)
    assert hass.states.get(entity_id(hass, entry, "sensor", "total_water")).state == (
        STATE_UNAVAILABLE
    )
    button = entity_id(hass, entry, "button", "leakage_close")
    switch = entity_id(hass, entry, "switch", "vacation_mode")
    assert hass.states.get(button).state != STATE_UNAVAILABLE
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: button}, blocking=True
    )
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: switch}, blocking=True
    )
    assert judo.writes == ["3C00", "4100"]
