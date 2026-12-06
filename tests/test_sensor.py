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
