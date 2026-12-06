"""Tests for the myjudo.eu client."""

import pytest

from custom_components.judo.cloud import JudoCloud, JudoCloudAuthError, JudoCloudError
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .conftest import CLOUD_PASSWORD, CLOUD_USER, FakeCloud, cloud_payload


def make_cloud(hass: HomeAssistant) -> JudoCloud:
    """A cloud client on the mocked session."""
    return JudoCloud(CLOUD_USER, CLOUD_PASSWORD, async_get_clientsession(hass))


async def test_state_is_parsed(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """The nested payload becomes flat values."""
    cloud.payload = cloud_payload(mode=3, regenerating=False)
    state = await make_cloud(hass).get_state()
    assert state["live_flow_l_per_h"] == 120
    assert state["input_hardness_dh"] == 20
    assert state["regeneration_count"] == 500
    assert state["regeneration_active"] is False
    assert state["battery_backup_percent"] == 80
    assert state["days_until_maintenance"] == 10
    assert state["holiday_mode_raw"] == 3


@pytest.mark.parametrize(
    "body", ["<html>maintenance</html>", "", '{"status": "ok", "data": [}']
)
async def test_device_data_that_is_not_json_is_an_error(
    hass: HomeAssistant, cloud: FakeCloud, body: str
) -> None:
    """A non-JSON answer becomes JudoCloudError (J9)."""
    cloud.data_body = body
    with pytest.raises(JudoCloudError):
        await make_cloud(hass).get_state()


async def test_login_answer_that_is_not_json_is_an_error(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A non-JSON login answer is a cloud error, not an auth error (J9)."""
    cloud.login_answer = None
    cloud.login_status = 200
    cloud_client = make_cloud(hass)
    cloud.login_answer = "x"  # a JSON string, not an object
    with pytest.raises(JudoCloudError):
        await cloud_client.get_state()


@pytest.mark.parametrize(
    "registers",
    [
        {"7": {"data": 5}, "93": {"data": None}, "790": {"data": ["x"]}},
        {"7": {"data": "zz"}, "790": {"data": "zz" * 28}, "791": {"data": "zz" * 33}},
        {"792": {"data": "zz" * 20}},
    ],
)
async def test_garbage_values_are_skipped(
    hass: HomeAssistant, cloud: FakeCloud, registers: dict
) -> None:
    """Values of the wrong type or with bad hex are left out, nothing raises (J9)."""
    cloud.payload = {"status": "ok", "data": [{"data": [{"data": registers}]}]}
    state = await make_cloud(hass).get_state()
    assert "days_until_maintenance" not in state
    assert "live_flow_l_per_h" not in state or state["live_flow_l_per_h"] is None
    assert state["status_text"] == "normal"
