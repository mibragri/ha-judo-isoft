"""Tests for the vacation mode switch."""

import pytest

from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import FakeJudo, entity_id, make_entry, setup_entry


async def test_turn_on_and_off(hass: HomeAssistant, judo: FakeJudo) -> None:
    """The switch writes the on and off registers and shows the requested state."""
    entry = make_entry()
    await setup_entry(hass, entry)
    eid = entity_id(hass, entry, "switch", "vacation_mode")
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: eid}, blocking=True
    )
    assert hass.states.get(eid).state == STATE_ON
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: eid}, blocking=True
    )
    assert hass.states.get(eid).state == STATE_OFF
    assert judo.writes == ["4100", "4200"]


@pytest.mark.parametrize(
    ("service", "register"), [(SERVICE_TURN_ON, "4100"), (SERVICE_TURN_OFF, "4200")]
)
async def test_failed_write_raises_and_keeps_the_state(
    hass: HomeAssistant, judo: FakeJudo, service: str, register: str
) -> None:
    """A failed write is reported and does not change the shown state (J5)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    eid = entity_id(hass, entry, "switch", "vacation_mode")
    before = hass.states.get(eid).state
    judo.broken.add(register)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            SWITCH_DOMAIN, service, {ATTR_ENTITY_ID: eid}, blocking=True
        )
    assert err.value.translation_key == "write_failed"
    assert hass.states.get(eid).state == before
