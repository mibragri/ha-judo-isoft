"""Tests for the data update coordinator."""

from freezegun.api import FrozenDateTimeFactory

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from .conftest import FakeCloud, FakeJudo, make_entry, next_cycle, setup_entry, state


async def test_cloud_failure_keeps_local_sensors(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A broken cloud never makes the local sensors unavailable (J9)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "live_flow").state == "120"

    cloud.data_body = "<html>maintenance</html>"
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "live_flow").state == STATE_UNAVAILABLE

    cloud.data_body = None
    cloud.down = True
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "live_flow").state == STATE_UNAVAILABLE

    cloud.down = False
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "live_flow").state == "120"


async def test_local_failure_makes_sensors_unavailable(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A module that does not answer is shown as unavailable."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.bodies["2800"] = "<html>busy</html>"
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNAVAILABLE
