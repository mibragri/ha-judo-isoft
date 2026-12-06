"""Tests for the action buttons."""

import pytest

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import FakeJudo, entity_id, make_entry, setup_entry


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
