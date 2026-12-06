"""Tests for the sensors."""

from homeassistant.components.sensor import ATTR_OPTIONS
from homeassistant.core import HomeAssistant

from .conftest import FakeCloud, FakeJudo, cloud_payload, make_entry, setup_entry, state


async def test_status_is_an_enum_with_translated_states(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The status sensor reports one of its options (J13)."""
    cloud.payload = cloud_payload(mode=3)
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    status = state(hass, entry, "sensor", "status")
    assert status.state == "leakage_protection"
    assert status.attributes[ATTR_OPTIONS] == [
        "normal",
        "regenerating",
        "valve_locked",
        "leakage_protection",
    ]


async def test_installation_date_is_the_local_date(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The device timestamp is shown as a date in Home Assistant's time zone (J14)."""
    await hass.config.async_set_time_zone("America/Los_Angeles")
    judo.registers["0E00"] = f"{1700017200:08X}"  # 2023-11-15 03:00 UTC
    entry = make_entry()
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "installation_date").state == "2023-11-14"
