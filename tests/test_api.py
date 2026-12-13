"""Tests for the local API client."""

from datetime import UTC, datetime
import re
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.judo.api import (
    JudoApi,
    JudoApiAuthError,
    JudoApiError,
    Throttle,
    le_int,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .conftest import HOST, FakeJudo


def make_api(hass: HomeAssistant) -> JudoApi:
    """An API client on the mocked session."""
    return JudoApi(HOST, "admin", "pw", async_get_clientsession(hass), Throttle())


@pytest.mark.parametrize("value", ["", "0", "  ", "0G", " 1", "01  00"])
def test_le_int_rejects_malformed_hex(value: str) -> None:
    """Registers must contain complete hex bytes without whitespace."""
    with pytest.raises(ValueError):
        le_int(value)


def test_le_int_decodes_little_endian_bytes() -> None:
    """The first byte is the least significant."""
    assert le_int("0100") == 1


async def test_reads_parse_the_registers(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Every read method turns its register into a value."""
    api = make_api(hass)
    assert await api.get_device_type() == (0x43, "i-soft K")
    assert await api.get_device_number() == "12345678"
    assert await api.get_software_version() == "4.01"
    assert await api.get_installation_date() == datetime(
        2023, 11, 14, 22, 13, 20, tzinfo=UTC
    )
    assert await api.get_target_hardness() == 15
    assert await api.get_salt() == {"storage_mass_g": 25000, "range_days": 120}
    assert await api.get_salt_warning_days() == 14
    assert await api.get_service_contact() is None
    assert await api.get_total_water_l() == 100_000
    assert await api.get_soft_water_l() == 80_000
    assert await api.get_operating_time() == {"minutes": 5, "hours": 3, "days": 100}


async def test_unusual_but_valid_values(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Unknown types, short versions, empty or implausible dates, a set contact."""
    api = make_api(hass)
    judo.registers["FF00"] = "99"
    assert await api.get_device_type() == (0x99, "Unknown (0x99)")
    judo.registers["0100"] = "0401"
    assert await api.get_software_version() == "0401"
    judo.registers["0E00"] = ""
    assert await api.get_installation_date() is None
    judo.registers["0E00"] = "00000001"
    assert await api.get_installation_date() is None
    judo.registers["5800"] = "".join(f"{b:02X}" for b in b"0123 456\x00\xff")
    assert await api.get_service_contact() == "0123 456"
    judo.registers["5800"] = ""
    assert await api.get_service_contact() is None


@pytest.mark.parametrize(
    ("register", "value", "method"),
    [
        ("FF00", "zz", "get_device_type"),
        ("0600", "123", "get_device_number"),
        ("0100", "00zz04", "get_software_version"),
        ("0E00", "nothex", "get_installation_date"),
        ("5100", "x", "get_target_hardness"),
        ("5600", "A861", "get_salt"),
        ("5700", "zz", "get_salt_warning_days"),
        ("5800", "abc", "get_service_contact"),
        ("2800", "1", "get_total_water_l"),
        ("2900", "zz", "get_soft_water_l"),
        ("2500", "0503", "get_operating_time"),
    ],
)
async def test_values_that_do_not_parse_are_errors(
    hass: HomeAssistant, judo: FakeJudo, register: str, value: str, method: str
) -> None:
    """Parse failures become JudoApiError, never ValueError (J9)."""
    judo.registers[register] = value
    with pytest.raises(JudoApiError, match="unexpected value"):
        await getattr(make_api(hass), method)()


@pytest.mark.parametrize(
    "body",
    ["<html>busy</html>", "", '{"data": 5}', '["data"]'],
)
async def test_bodies_that_are_not_usable_are_errors(
    hass: HomeAssistant, judo: FakeJudo, body: str
) -> None:
    """Non-JSON bodies and unexpected shapes become JudoApiError (J9)."""
    judo.bodies["2800"] = body
    with pytest.raises(JudoApiError):
        await make_api(hass).get_total_water_l()


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('["data"]', "unexpected answer for 2800"),
        ("5", "unexpected answer for 2800"),
        ("{}", "empty response for 2800"),
        ('{"data": ""}', "empty response for 2800"),
    ],
)
async def test_error_texts_name_the_cause(
    hass: HomeAssistant, judo: FakeJudo, body: str, message: str
) -> None:
    """Only an object without data hints at the rate limit (J3-14)."""
    judo.bodies["2800"] = body
    with pytest.raises(JudoApiError, match=message):
        await make_api(hass).get_total_water_l()


async def test_body_that_is_not_utf8_is_an_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A body that cannot be decoded becomes JudoApiError (J9)."""
    aioclient_mock.get(re.compile("2800"), content=b'{"data": "\xff"}')
    with pytest.raises(JudoApiError, match="invalid response"):
        await make_api(hass).get_total_water_l()


async def test_http_and_connection_errors(hass: HomeAssistant, judo: FakeJudo) -> None:
    """401 is an auth error; other failures are API errors."""
    api = make_api(hass)
    judo.status["2800"] = 401
    with pytest.raises(JudoApiAuthError):
        await api.get_total_water_l()
    judo.status["2800"] = 503
    with pytest.raises(JudoApiError, match="HTTP 503"):
        await api.get_total_water_l()
    judo.broken.add("2900")
    with pytest.raises(JudoApiError, match="connection error"):
        await api.get_soft_water_l()


async def test_timeout_is_an_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A request that takes too long becomes JudoApiError."""
    aioclient_mock.get(re.compile("2800"), exc=TimeoutError())
    with pytest.raises(JudoApiError, match="timeout"):
        await make_api(hass).get_total_water_l()


async def test_writes_post_the_registers(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Write methods post their register."""
    api = make_api(hass)
    await api.start_regeneration()
    await api.close_leakage_valve()
    await api.open_leakage_valve()
    await api.set_vacation_mode(True)
    await api.set_vacation_mode(False)
    assert judo.writes == ["350000", "3C00", "3D00", "4100", "4200"]


async def test_failed_write_is_an_error(hass: HomeAssistant, judo: FakeJudo) -> None:
    """A write the module refuses is not a success."""
    judo.status["350000"] = 500
    with pytest.raises(JudoApiError):
        await make_api(hass).start_regeneration()


async def test_requests_keep_the_rate_limit_gap(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The second request waits for the module's rate limit."""
    api = make_api(hass)
    with (
        patch("custom_components.judo.api.MIN_API_GAP", 11.0),
        patch("custom_components.judo.api.asyncio.sleep", AsyncMock()) as sleep,
    ):
        await api.get_total_water_l()
        sleep.assert_not_called()
        await api.get_soft_water_l()
    assert 10 < sleep.call_args.args[0] <= 11


async def test_requests_carry_basic_auth(
    hass: HomeAssistant, judo: FakeJudo, aioclient_mock: AiohttpClientMocker
) -> None:
    """The module's username and password go in a Basic auth header."""
    await JudoApi(
        HOST, "admin", "pässword", async_get_clientsession(hass), Throttle()
    ).get_total_water_l()
    headers = aioclient_mock.mock_calls[-1][3]
    assert headers == {"Authorization": "Basic YWRtaW46cORzc3dvcmQ="}
