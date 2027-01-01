"""Tests for the diagnostics."""

import json
from unittest.mock import Mock

from aiohttp import ClientConnectorError
from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.api import module_url
from custom_components.judo.const import CONF_COMMISSIONING_DATE
from custom_components.judo.diagnostics import async_get_config_entry_diagnostics
from homeassistant.const import CONF_HOST, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .conftest import (
    CLOUD_PASSWORD,
    CLOUD_USER,
    DEVICE_NUMBER,
    HOST,
    FakeCloud,
    FakeJudo,
    Reply,
    cloud_payload,
    cloud_registers,
    default_registers,
    le,
    make_entry,
    next_cycle,
    setup_counted,
    setup_entry,
)
from .harness import AiohttpClientMocker


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_diagnostics(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """What a report needs is there; addresses, credentials and numbers are not."""
    judo.registers |= {"FF00": "42", "5800": b"0123 456".hex(), "5700": ""}
    cloud.payload = cloud_payload(valve=1, variant=3)
    entry = make_entry(
        cloud=True,
        data={CONF_USERNAME: "caretaker"},
        options={CONF_COMMISSIONING_DATE: "2025-01-01"},
    )
    await setup_counted(hass, entry, freezer)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["device"] == {
        "type": "0x42",
        "model": "i-soft K SAFE+",
        "software_version": "4.01",
    }
    assert result["entry"]["version"] == "1.2"
    assert result["entry"]["options"] == {CONF_COMMISSIONING_DATE: "2025-01-01"}
    assert set(result["entry"]["data"]) == set(entry.data)
    module = result["module"]
    assert module["last_update_success"] is True
    assert module["last_error"] is None
    assert module["data"]["total_water_m3"] == 100.0
    assert module["not_answered"] == ["salt_warning_days"]
    assert result["cloud"]["data"]["status"] == "vacation"
    # The bytes that tell valve, vacation mode, regeneration and battery.
    assert result["cloud"]["data"]["raw"] == {
        "93": "0000005000",
        "790": "0002",
        "791": "c0",
        "792": "0138" + "00" * 16 + "03",
    }
    dump = json.dumps(result, default=str)
    for secret in (
        *(HOST, "pw", "caretaker", CLOUD_USER, CLOUD_PASSWORD, "0123 456"),
        *(DEVICE_NUMBER, le(int(DEVICE_NUMBER))),
    ):
        assert secret not in dump


async def test_diagnostics_tell_the_last_error(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Also when nothing was read yet."""
    judo.broken |= set(default_registers())
    cloud.data_status = 502
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["device"]["type"] is None
    assert result["device"]["model"] is None
    assert result["module"]["data"] is None
    assert result["module"]["last_update_success"] is False
    assert "no connection for FF00" in result["module"]["last_error"]
    assert "HTTP 502" in result["cloud"]["last_error"]
    judo.broken.clear()
    await next_cycle(hass, freezer)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["module"]["last_error"] is None


@pytest.mark.parametrize("host", [HOST, "Judo.example", f"https://{HOST}:8443"])
async def test_the_last_error_tells_no_address_and_no_number(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, host: str
) -> None:
    """The file is attached to public reports."""
    judo = FakeJudo(aioclient_mock, str(module_url(host).host))
    key = Mock(host=module_url(host).host, port=80, ssl=True)
    refused = OSError(111, f"Connect call failed ('{HOST}', 80)")
    judo.once["FF00"] = [
        *[Reply(exc=ClientConnectorError(key, refused))] * 2,
        *[Reply(data="43")] * 2,
    ]
    number = le(int(DEVICE_NUMBER)) + "00"
    judo.registers["0600"] = number
    entry = make_entry(data={CONF_HOST: host})
    await setup_entry(hass, entry)
    for cause in ("no connection for FF00", "unexpected value for 0600", "answers at"):
        result = await async_get_config_entry_diagnostics(hass, entry)
        error = result["module"]["last_error"]
        assert cause in error
        for secret in (str(module_url(host).host), HOST, number):
            assert secret.lower() not in error.lower()
        if cause.endswith("0600"):
            judo.registers["0600"] = le(87654321)
        await entry.runtime_data.unit.async_refresh()


async def test_diagnostics_without_the_cloud(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """No account, no section."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert (await async_get_config_entry_diagnostics(hass, entry))["cloud"] is None


async def test_diagnostics_have_no_more_of_the_cloud_than_needed(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The rest of the tables is not understood and might tell more."""
    for index in ("790", "791", "792"):
        entry_ = cloud_registers(cloud.payload)[index]
        entry_["data"] = entry_["data"][:-12] + "DEADBEEFCAFE"
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert "deadbeefcafe" not in json.dumps(result, default=str).lower()
