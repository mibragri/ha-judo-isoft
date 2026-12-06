"""Tests for the diagnostics."""

import json

from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .conftest import (
    CLOUD_PASSWORD,
    CLOUD_USER,
    DEVICE_NUMBER,
    HOST,
    FakeCloud,
    FakeJudo,
    make_entry,
    setup_entry,
)


async def test_diagnostics_are_redacted(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    judo: FakeJudo,
    cloud: FakeCloud,
) -> None:
    """Debug values are included; addresses, credentials and numbers are not."""
    assert await async_setup_component(hass, "diagnostics", {})
    judo.registers["5800"] = "".join(f"{b:02X}" for b in b"0123 456")
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["data"]["cloud_raw"]["index_792_hex"]
    assert result["data"]["total_water_m3"] == 100.0
    assert result["device"]["model"] == "i-soft K"
    assert result["cloud_configured"] is True
    dump = json.dumps(result)
    for secret in (HOST, "pw", CLOUD_USER, CLOUD_PASSWORD, DEVICE_NUMBER, "0123 456"):
        assert secret not in dump


async def test_diagnostics_before_the_first_refresh(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, judo: FakeJudo
) -> None:
    """Diagnostics work while no data has arrived yet."""
    assert await async_setup_component(hass, "diagnostics", {})
    judo.broken.add("5100")
    entry = make_entry()
    await setup_entry(hass, entry)
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["data"] is None
    assert result["last_update_success"] is False
