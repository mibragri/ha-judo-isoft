"""Tests for the myjudo.eu client."""

import hashlib
import logging
import re
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from yarl import URL

from custom_components.judo import cloud as cloud_module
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
        {"792": {"data": " " * 40}},
        {"792": {"data": "00zz" + "00" * 18}},
        {"792": {"data": "00" * 19 + "zz"}},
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
    assert state["status_text"] is None


async def test_credentials_are_sent_as_encoded_params(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """User, hash and token are passed as params, never pasted into the URL (J8)."""
    user = "a&b+c@example.com"
    await JudoCloud(user, CLOUD_PASSWORD, async_get_clientsession(hass)).get_state()
    login, data = cloud.urls
    assert login.query["user"] == user
    assert login.query["password"] == hashlib.md5(CLOUD_PASSWORD.encode()).hexdigest()
    assert data.query["token"] == "tok-1"


def test_fixed_query_parts_stay_as_the_backend_expects() -> None:
    """Aiohttp extends the fixed query with the params; the fixed part is unchanged."""
    url = URL(cloud_module.DEVICE_DATA_URL).extend_query({"token": "t&1"})
    assert str(url) == (
        "https://www.myjudo.eu/interface/"
        "?group=register&command=get%20device%20data&token=t%261"
    )
    url = URL(cloud_module.LOGIN_URL).extend_query({"user": "u", "password": "p"})
    assert url.query["command"] == "login"
    assert url.query["role"] == "customer"


async def test_errors_and_logs_never_contain_secrets(
    hass: HomeAssistant, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither the password hash nor the token reaches an error text or a log (J8)."""
    caplog.set_level(logging.DEBUG)
    client = make_cloud(hass)
    await client.get_state()
    secrets = (
        hashlib.md5(CLOUD_PASSWORD.encode()).hexdigest(),
        "tok-1",
        CLOUD_PASSWORD,
    )
    messages = []
    for attr, value in (("down", True), ("data_status", 500), ("data_body", "x")):
        setattr(cloud, attr, value)
        with pytest.raises(JudoCloudError) as err:
            await client.get_state()
        setattr(
            cloud, attr, {"down": False, "data_status": 200, "data_body": None}[attr]
        )
        messages.append(str(err.value))
        assert err.value.__cause__ is None
    cloud.payload = {"status": "error", "data": "tok-1"}
    with pytest.raises(JudoCloudError) as err:
        await client.get_state()
    messages.append(str(err.value))
    for secret in secrets:
        assert all(secret not in message for message in messages)
        assert secret not in caplog.text


async def test_expired_token_is_renewed(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """'login failed' on device data means the token expired: log in again."""
    client = make_cloud(hass)
    await client.get_state()
    cloud.expire_next = True
    cloud.login_answer = {"status": "ok", "token": "tok-2"}
    assert (await client.get_state())["live_flow_l_per_h"] == 120
    assert cloud.logins == 2
    assert cloud.urls[-1].query["token"] == "tok-2"


async def test_other_errors_renew_once_and_are_not_auth_errors(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """An error with an older token gets one fresh token; it is a cloud error (J13).

    A token obtained in the same call is not replaced at once (J3-10).
    """
    client = make_cloud(hass)
    cloud.payload = {"status": "error", "data": "Session expired"}
    with pytest.raises(JudoCloudError) as err:
        await client.get_state()
    assert type(err.value) is JudoCloudError
    assert cloud.logins == 1
    with pytest.raises(JudoCloudError) as err:
        await client.get_state()
    assert type(err.value) is JudoCloudError
    assert cloud.logins == 2


@pytest.mark.parametrize(
    ("answer", "status", "auth"),
    [
        ({"status": "error", "data": "login failed"}, 200, True),
        ({"status": "error", "data": "Login failed: wrong password"}, 200, True),
        ({"status": "error", "data": "database error"}, 200, False),
        ({"status": "ok"}, 200, False),
        ("x", 200, False),
        ({"status": "ok", "token": "t"}, 502, False),
    ],
)
async def test_login_failures_are_mapped(
    hass: HomeAssistant,
    cloud: FakeCloud,
    answer: object,
    status: int,
    auth: bool,
) -> None:
    """Only a real rejection is an auth error; server trouble is not (J13)."""
    cloud.login_answer = answer
    cloud.login_status = status
    with pytest.raises(JudoCloudError) as err:
        await make_cloud(hass).get_state()
    assert isinstance(err.value, JudoCloudAuthError) is auth


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (cloud_payload(), "normal"),
        (cloud_payload(regenerating=True, mode=9), "regenerating"),
        (cloud_payload(mode=9), "valve_locked"),
        (cloud_payload(water_lock=1), "valve_locked"),
        (cloud_payload(mode=3), "leakage_protection"),
        (cloud_payload(mode=5), "leakage_protection"),
        (cloud_payload(mode=1), None),
        (cloud_payload(mode=255), None),
    ],
)
async def test_status_is_one_of_the_documented_states(
    hass: HomeAssistant, cloud: FakeCloud, payload: dict, status: str | None
) -> None:
    """The status uses the enum's option keys or stays unknown."""
    cloud.payload = payload
    assert (await make_cloud(hass).get_state())["status_text"] == status


@pytest.mark.parametrize(
    ("missing", "regenerating", "status"),
    [
        (("791", "792"), False, None),
        (("792",), False, None),
        (("792",), True, "regenerating"),
        (("791",), False, "normal"),
    ],
)
async def test_status_needs_the_mode_registers(
    hass: HomeAssistant,
    cloud: FakeCloud,
    missing: tuple[str, ...],
    regenerating: bool,
    status: str | None,
) -> None:
    """791 alone can show regeneration, but only 792 can establish normal status."""
    payload = cloud_payload(regenerating=regenerating)
    for index in missing:
        del payload["data"][0]["data"][0]["data"][index]
    cloud.payload = payload
    assert (await make_cloud(hass).get_state())["status_text"] == status


async def test_timeout_is_a_cloud_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A cloud request that takes too long is a cloud error."""
    aioclient_mock.get(re.compile("myjudo"), exc=TimeoutError())
    with pytest.raises(JudoCloudError, match="timed out"):
        await make_cloud(hass).get_state()


async def test_lasting_errors_log_in_again_at_most_every_30_minutes(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A persisting error does not cause a login every cycle (M7)."""
    clock = [1000.0]
    client = make_cloud(hass)
    cloud.payload = {"status": "error", "data": "maintenance"}
    with patch("custom_components.judo.cloud.time.monotonic", lambda: clock[0]):
        for minutes, logins in ((0, 1), (5, 2), (30, 2), (35, 3), (40, 3)):
            clock[0] = 1000.0 + minutes * 60
            with pytest.raises(JudoCloudError):
                await client.get_state()
            assert cloud.logins == logins, minutes
        # Once the cloud answers again, the next expiry renews at once.
        cloud.payload = cloud_payload()
        clock[0] += 60
        await client.get_state()
        cloud.expire_next = True
        clock[0] += 60
        await client.get_state()
        assert cloud.logins == 4
