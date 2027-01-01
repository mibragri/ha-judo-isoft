"""Tests for the connectivity binary sensor."""

import asyncio

from freezegun.api import FrozenDateTimeFactory

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant

from .conftest import (
    FakeJudo,
    default_registers,
    make_entry,
    next_cycle,
    setup_entry,
    state,
)


async def test_connectivity_follows_the_last_refresh(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Off while the module fails, on again when it answers (J12)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    current = state(hass, entry, "binary_sensor", "connectivity")
    assert current.state == STATE_ON
    assert current.attributes["device_class"] == "connectivity"
    assert current.attributes["friendly_name"] == "JUDO i-soft K Connected"
    judo.broken |= set(default_registers())
    await next_cycle(hass, freezer)
    assert state(hass, entry, "binary_sensor", "connectivity").state == STATE_OFF
    judo.broken.clear()
    await next_cycle(hass, freezer)
    assert state(hass, entry, "binary_sensor", "connectivity").state == STATE_ON


async def test_connectivity_is_unknown_before_the_first_refresh(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Nothing is known while the first refresh is still running."""
    judo.hold["2800"] = asyncio.Event()
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, entry, "binary_sensor", "connectivity").state == STATE_UNKNOWN
    judo.hold["2800"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "binary_sensor", "connectivity").state == STATE_ON
