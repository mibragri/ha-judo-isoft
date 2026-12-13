"""Tests for the diagnostics."""

import json

from freezegun.api import FrozenDateTimeFactory

from custom_components.judo.diagnostics import async_get_config_entry_diagnostics
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant

from .conftest import (
    CLOUD_PASSWORD,
    CLOUD_USER,
    DEVICE_NUMBER,
    HOST,
    FakeCloud,
    FakeJudo,
    make_entry,
    setup_counted,
    setup_entry,
)


async def test_diagnostics_are_redacted(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Debug values are included; addresses, credentials and numbers are not."""
    judo.registers["5800"] = "".join(f"{b:02X}" for b in b"0123 456")
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["data"]["cloud_raw"]["index_792_hex"]
    assert result["data"]["total_water_m3"] == 100.0
    assert result["device"]["model"] == "i-soft K"
    assert result["cloud_configured"] is True
    dump = json.dumps(result, default=str)
    for secret in (HOST, "pw", CLOUD_USER, CLOUD_PASSWORD, DEVICE_NUMBER, "0123 456"):
        assert secret not in dump


async def test_diagnostics_redact_module_username(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The module username is private even without a cloud account."""
    entry = make_entry(data={CONF_USERNAME: "hausmeister-test"})
    await setup_entry(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert "hausmeister-test" not in json.dumps(result, default=str)


async def test_diagnostics_limit_register_792(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Only the download cuts off data beyond the last decoded byte."""
    window = "00" * 20
    suffix = "DEADBEEFCAFE"
    cloud.payload["data"][0]["data"][0]["data"]["792"]["data"] = window + suffix
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["data"]["cloud_raw"]["index_792_hex"] == window
    assert suffix not in json.dumps(result, default=str)
    assert entry.runtime_data.data.cloud_raw["index_792_hex"] == window + suffix


async def test_diagnostics_before_the_first_refresh(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Diagnostics work while no data has arrived yet."""
    judo.broken.add("5100")
    entry = make_entry()
    await setup_entry(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["data"] is None
    assert result["last_update_success"] is False
