"""Tests for the myjudo.eu client.

What the values mean follows JUDO's web app (_dataView.js, deviceDataConverter.js and
uniDataConverter.js for the i-soft Pro).
"""

import hashlib
import json
import logging
import re
from typing import Any
from unittest.mock import patch

import pytest
from yarl import URL

from custom_components.judo import cloud as cloud_module
from custom_components.judo.cloud import (
    CloudState,
    JudoCloud,
    JudoCloudAuthError,
    JudoCloudError,
    JudoCloudOutdatedError,
    parse_state,
)
from custom_components.judo.models import SOFTENERS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .conftest import (
    CLOUD_PASSWORD,
    CLOUD_USER,
    DEVICE_NUMBER,
    FakeCloud,
    cloud_payload,
    cloud_registers,
    le,
    table,
)
from .harness import AiohttpClientMocker

NUMBER = int(DEVICE_NUMBER)
SAFE_UNIT = SOFTENERS[0x42]
ISOFT_UNIT = SOFTENERS[0x43]
SOFTWELL_UNIT = SOFTENERS[0x34]
PRO_UNIT = SOFTENERS[0x58]


def make_cloud(hass: HomeAssistant) -> JudoCloud:
    """A cloud client on the mocked session."""
    return JudoCloud(CLOUD_USER, CLOUD_PASSWORD, async_get_clientsession(hass))


async def get_state(client: JudoCloud) -> CloudState:
    """The state of the unit the payload describes by default."""
    return await client.get_state(NUMBER, ISOFT_UNIT)


@pytest.mark.parametrize(
    "body",
    [
        "<html>maintenance</html>",
        "",
        '{"status": "ok", "data": [}',
        json.dumps(cloud_payload() | {"x": "0" * 1_100_000}),
    ],
)
async def test_device_data_that_is_not_json_is_an_error(
    hass: HomeAssistant, cloud: FakeCloud, body: str
) -> None:
    """A non-JSON answer becomes JudoCloudError (J9)."""
    cloud.data_body = body
    with pytest.raises(JudoCloudError):
        await get_state(make_cloud(hass))


async def test_an_account_with_many_units(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """One unit takes about 4 KB."""
    payload = cloud_payload()
    for _ in range(100):
        payload["data"] += cloud_payload(number="99999999")["data"]
    payload["x"] = "0" * 500_000
    cloud.payload = payload
    assert (await get_state(make_cloud(hass))).status == "normal"


async def test_login_answer_that_is_not_json_is_an_error(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """A non-JSON login answer is a cloud error, not an auth error (J9)."""
    cloud.login_answer = None
    cloud.login_status = 200
    cloud_client = make_cloud(hass)
    cloud.login_answer = "x"  # a JSON string, not an object
    with pytest.raises(JudoCloudError):
        await get_state(cloud_client)


async def test_credentials_are_sent_as_encoded_params(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """User, hash and token are passed as params, never pasted into the URL (J8)."""
    user = "a&b+c@example.com"
    await get_state(JudoCloud(user, CLOUD_PASSWORD, async_get_clientsession(hass)))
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
    assert url.query["nohash"] == "Service"


async def test_errors_and_logs_never_contain_secrets(
    hass: HomeAssistant, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither the password hash nor the token reaches an error text or a log (J8)."""
    caplog.set_level(logging.DEBUG)
    client = make_cloud(hass)
    await get_state(client)
    secrets = (
        hashlib.md5(CLOUD_PASSWORD.encode()).hexdigest(),
        "tok-1",
        CLOUD_PASSWORD,
    )
    messages = []
    for attr, value in (("down", True), ("data_status", 500), ("data_body", "x")):
        setattr(cloud, attr, value)
        with pytest.raises(JudoCloudError) as err:
            await get_state(client)
        setattr(
            cloud, attr, {"down": False, "data_status": 200, "data_body": None}[attr]
        )
        messages.append(str(err.value))
        assert err.value.__cause__ is None
    cloud.payload = {"status": "error", "data": "tok-1"}
    with pytest.raises(JudoCloudError) as err:
        await get_state(client)
    messages.append(str(err.value))
    for secret in secrets:
        assert all(secret not in message for message in messages)
        assert secret not in caplog.text


async def test_expired_token_is_renewed(hass: HomeAssistant, cloud: FakeCloud) -> None:
    """'login failed' on device data means the token expired: log in again."""
    client = make_cloud(hass)
    await get_state(client)
    cloud.expire_next = True
    cloud.login_answer = {"status": "ok", "token": "tok-2"}
    assert (await get_state(client)).live_flow_l_per_h == 120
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
        await get_state(client)
    assert type(err.value) is JudoCloudError
    assert cloud.logins == 1
    with pytest.raises(JudoCloudError) as err:
        await get_state(client)
    assert type(err.value) is JudoCloudError
    assert cloud.logins == 2


@pytest.mark.parametrize(
    ("answer", "status", "auth"),
    [
        ({"status": "error", "data": "login failed"}, 200, True),
        ({"status": "error", "data": "Login failed: wrong password"}, 200, True),
        ({"status": "error", "data": "Login fehlgeschlagen"}, 200, True),
        ({"status": "ok", "data": "login failed"}, 200, False),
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
        await get_state(make_cloud(hass))
    assert isinstance(err.value, JudoCloudAuthError) is auth


async def test_a_failed_renewal_does_not_go_back_to_the_old_token(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """The next cycle logs in at once instead of waiting half an hour."""
    client = make_cloud(hass)
    await get_state(client)
    cloud.expire_next = True
    cloud.login_status = 502
    with pytest.raises(JudoCloudError, match="login: HTTP 502"):
        await get_state(client)
    cloud.login_status = 200
    assert (await get_state(client)).live_flow_l_per_h == 120
    assert cloud.logins == 3


@pytest.mark.parametrize("payload", ["x", [], 5])
async def test_device_data_that_is_no_object(
    hass: HomeAssistant, cloud: FakeCloud, payload: Any
) -> None:
    """Valid JSON of another kind is an error too, with a new and an old token."""
    cloud.payload = payload
    client = make_cloud(hass)
    for _ in range(2):
        with pytest.raises(JudoCloudError, match="unexpected cloud response"):
            await get_state(client)


async def test_no_connection_is_a_cloud_error(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    """The text names the kind of error, never the address with the account."""
    cloud.down = True
    with pytest.raises(JudoCloudError) as raised:
        await get_state(make_cloud(hass))
    assert str(raised.value) == "login: connection error (ClientConnectionError)"


async def test_timeout_is_a_cloud_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A cloud request that takes too long is a cloud error."""
    aioclient_mock.get(re.compile("myjudo"), exc=TimeoutError())
    with pytest.raises(JudoCloudError, match="timed out"):
        await get_state(make_cloud(hass))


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
                await get_state(client)
            assert cloud.logins == logins, minutes
        # Once the cloud answers again, the next expiry renews at once.
        cloud.payload = cloud_payload()
        clock[0] += 60
        await get_state(client)
        cloud.expire_next = True
        clock[0] += 60
        await get_state(client)
        assert cloud.logins == 4


async def test_a_redirect_is_not_followed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The account and the password hash are in the query: they stay with JUDO."""
    aioclient_mock.get(re.compile("myjudo"), status=302)
    with (
        patch.object(
            async_get_clientsession(hass),
            "get",
            wraps=async_get_clientsession(hass).get,
        ) as get,
        pytest.raises(JudoCloudError, match="login: HTTP 302"),
    ):
        await get_state(make_cloud(hass))
    assert get.call_args.kwargs["allow_redirects"] is False


# --- what the values mean -----------------------------------------------------


def test_a_published_answer_of_an_i_soft() -> None:
    """The register contents of a public answer of an i-soft (type 0x32)."""
    payload = cloud_payload(dt="0x32")
    registers = cloud_registers(payload)
    for index, data in {
        "7": "3C2107001500",
        "93": "000000000000000000",
        "790": "0:00010F100800100005040F000702A8000000000000006C4EB0040F0230004100",
        "791": "1:C00000000027930D0820E2000E01000081002E00000000006600910C61083805",
        "792": "2:003C1E000000000048000000B80B2C011E000006B80B2C01002B00001E000000",
    }.items():
        registers[index]["data"] = data
    state = parse_state(payload, NUMBER, SOFTENERS[0x32])
    assert state == CloudState(
        live_flow_l_per_h=0,
        input_hardness_dh=15,
        regeneration_count=1336,
        battery_percent=None,  # JUDO's app shows none: the unit has no battery
        days_until_maintenance=354,
        status="normal",
        raw={
            "93": "00" * 9,
            "790": "0001",
            "791": "c0",
            "792": "003c1e000000000048000000b80b2c011e0000",
        },
    )


@pytest.mark.parametrize("model", [SAFE_UNIT, ISOFT_UNIT])
def test_values_of_an_i_soft(model: Any) -> None:
    """All made-up values of the payload arrive, also the high bytes."""
    state = parse_state(
        cloud_payload(flow=0x0256, regenerations=0x0467, maintenance_hours=0x213C),
        NUMBER,
        model,
    )
    assert state.live_flow_l_per_h == 0x0256
    assert state.input_hardness_dh == 20
    assert state.regeneration_count == 0x0467
    assert state.battery_percent == 80
    assert state.days_until_maintenance == 354
    assert state.status == "normal"


@pytest.mark.parametrize(
    ("model", "valve", "variant", "regenerating", "status"),
    [
        (SAFE_UNIT, 0x00, 0x00, False, "normal"),
        # Byte 18 is only the variant that is set, plus the micro-leak settings.
        (SAFE_UNIT, 0x00, 0x03, False, "normal"),
        (SAFE_UNIT, 0x00, 0x09, False, "normal"),
        (SAFE_UNIT, 0x00, 0x63, False, "normal"),
        (SAFE_UNIT, 0x00, 0x83, False, "normal"),
        (SAFE_UNIT, 0x01, 0x03, False, "vacation"),
        (SAFE_UNIT, 0x01, 0x65, False, "vacation"),
        (SAFE_UNIT, 0x01, 0x09, False, "valve_locked"),
        (SAFE_UNIT, 0x80, 0x03, False, "valve_locked"),
        (SAFE_UNIT, 0x81, 0x03, False, "valve_locked"),
        (SAFE_UNIT, 0x02, 0x08, False, "normal"),
        # A closed valve is more important than a regeneration, that than vacation.
        (SAFE_UNIT, 0x80, 0x00, True, "valve_locked"),
        (SAFE_UNIT, 0x01, 0x03, True, "regenerating"),
        (SAFE_UNIT, 0x00, 0x00, True, "regenerating"),
        # Without a valve 0x80 is the leakage alarm; there is no vacation mode.
        (ISOFT_UNIT, 0x80, 0x00, False, "leakage_alarm"),
        (ISOFT_UNIT, 0x80, 0x00, True, "leakage_alarm"),
        (ISOFT_UNIT, 0x01, 0x08, False, "normal"),
        (ISOFT_UNIT, 0x01, 0x03, True, "regenerating"),
        # A Softwell has no such register: what is there means something else.
        (SOFTWELL_UNIT, 0x80, 0x08, False, "normal"),
        (SOFTWELL_UNIT, 0x80, 0x08, True, "regenerating"),
        (PRO_UNIT, 0x80, 0x08, True, None),
    ],
)
def test_status(
    model: Any, valve: int, variant: int, regenerating: bool, status: str | None
) -> None:
    """The status means for each family what JUDO's app shows."""
    payload = cloud_payload(valve=valve, variant=variant, regenerating=regenerating)
    assert parse_state(payload, NUMBER, model).status == status


@pytest.mark.parametrize("flags", [0x00, 0x02, 0x04, 0x08, 0xFE])
def test_only_bit_0_means_regenerating(flags: int) -> None:
    """The other bits of the byte are not about the regeneration."""
    payload = cloud_payload()
    cloud_registers(payload)["791"]["data"] = table(791, {0: flags})
    assert parse_state(payload, NUMBER, SAFE_UNIT).status == "normal"


@pytest.mark.parametrize(
    ("model", "missing", "regenerating", "status"),
    [
        (SAFE_UNIT, ("791", "792"), False, None),
        (SAFE_UNIT, ("792",), False, None),
        (SAFE_UNIT, ("792",), True, "regenerating"),
        (SAFE_UNIT, ("791",), False, "normal"),
        (SOFTWELL_UNIT, ("792",), False, "normal"),
        (SOFTWELL_UNIT, ("791", "792"), False, None),
    ],
)
def test_status_needs_its_registers(
    model: Any, missing: tuple[str, ...], regenerating: bool, status: str | None
) -> None:
    """Normal is only said when the valve is known to be open."""
    payload = cloud_payload(regenerating=regenerating)
    for index in missing:
        del cloud_registers(payload)[index]
    assert parse_state(payload, NUMBER, model).status == status


@pytest.mark.parametrize(
    ("data", "fitted", "percent"),
    [
        ("0000005000", True, 80),
        ("00000050", True, 80),
        ("0000000000", True, None),
        ("0000005000", False, None),
        ("000000", True, None),
        ("0100000000", True, 0),
        ("010000", True, None),
        ("", True, None),
    ],
)
def test_battery_is_shown_only_when_there_is_one(
    data: str, fitted: bool, percent: int | None
) -> None:
    """Without the emergency module 0 % would look like an empty battery."""
    payload = cloud_payload()
    cloud_registers(payload)["93"]["data"] = data
    cloud_registers(payload)["790"]["data"] = table(790, {1: 0x02 if fitted else 0xFD})
    assert parse_state(payload, NUMBER, SAFE_UNIT).battery_percent == percent
    assert parse_state(payload, NUMBER, SOFTWELL_UNIT).battery_percent is None


@pytest.mark.parametrize("model", [PRO_UNIT, SOFTENERS[0x6E]])
def test_i_soft_pro(model: Any) -> None:
    """It has its own layout: 7 is the month of the service, 232 starts with percent."""
    payload = cloud_payload(dt="0x58")
    registers = cloud_registers(payload)
    registers["7"]["data"] = "0507EB00000000"  # May 2027
    registers["232"] = {"data": "5A0BB80BA0"}
    state = parse_state(payload, NUMBER, model)
    assert state.battery_percent == 90
    assert state.regeneration_count == 500
    assert state.days_until_maintenance is None
    assert state.live_flow_l_per_h is None
    assert state.input_hardness_dh is None
    assert state.status is None
    assert state.raw["232"] == "5a0bb80ba0"
    # 93 holds the result of the last battery test: only if there is nothing else.
    registers["93"]["data"] = "460BB80BA0"
    assert parse_state(payload, NUMBER, model).battery_percent == 90
    for missing in ("", "00" * 9, "00" * 5):
        registers["232"]["data"] = missing
        assert parse_state(payload, NUMBER, model).battery_percent == 70
    del registers["232"]
    assert parse_state(payload, NUMBER, model).battery_percent == 70
    for nothing in ("00" * 9, "00" * 5):
        registers["93"]["data"] = nothing
        assert parse_state(payload, NUMBER, model).battery_percent is None


@pytest.mark.parametrize(
    "registers",
    [
        {"7": {"data": 5}, "93": {"data": None}, "790": {"data": ["x"]}},
        {"7": {"data": "zz"}, "790": {"data": "zz" * 32}, "791": {"data": "zz" * 32}},
        {"7": {"data": "01"}, "790": {"data": "0:" + "00" * 31}},
        {"790": {"data": "0:" + "00" * 33}, "792": {"data": "2:" + "00" * 19 + "zz"}},
        {"790": "text", "791": None, "792": 5},
        {},
        None,
    ],
)
def test_garbage_values_are_skipped(registers: Any) -> None:
    """Values of the wrong type, with bad hex or cut off are left out (J9)."""
    payload = cloud_payload()
    payload["data"][0]["data"][0]["data"] = registers
    state = parse_state(payload, NUMBER, ISOFT_UNIT)
    assert (
        state.live_flow_l_per_h,
        state.input_hardness_dh,
        state.regeneration_count,
        state.battery_percent,
        state.days_until_maintenance,
        state.status,
    ) == (None,) * 6


def test_tables_are_read_without_their_number_too() -> None:
    """JUDO's app accepts both forms."""
    payload = cloud_payload()
    for index in ("790", "791", "792"):
        entry = cloud_registers(payload)[index]
        entry["data"] = entry["data"][2:]
    assert parse_state(payload, NUMBER, SAFE_UNIT) == parse_state(
        cloud_payload(), NUMBER, SAFE_UNIT
    )


@pytest.mark.parametrize(
    "payload",
    [
        cloud_payload(status="offline"),
        cloud_payload(status="Offline"),
        cloud_payload(age=11),
        cloud_payload(age="11"),  # type: ignore[arg-type]
    ],
)
def test_old_values_are_an_error(payload: dict[str, Any]) -> None:
    """The cloud keeps answering with the last values of a unit that is gone."""
    with pytest.raises(JudoCloudOutdatedError, match="no connection"):
        parse_state(payload, NUMBER, SAFE_UNIT)


@pytest.mark.parametrize("data", ["", "0:", "0:0"])
@pytest.mark.parametrize("index", ["790", "791", "792"])
def test_a_cut_table_is_an_error(index: str, data: str) -> None:
    """JUDO's app takes it as a unit without connection."""
    payload = cloud_payload()
    cloud_registers(payload)[index]["data"] = data
    with pytest.raises(JudoCloudOutdatedError, match="no connection"):
        parse_state(payload, NUMBER, SAFE_UNIT)


@pytest.mark.parametrize("age", [0, 10, "10", None, "x", float("inf"), 1.5])
def test_current_values_are_shown(age: Any) -> None:
    """Up to ten is current for JUDO's app; what is no number says nothing."""
    assert parse_state(cloud_payload(age=age), NUMBER, SAFE_UNIT).status == "normal"


# --- which unit of the account ------------------------------------------------


def _account(*payloads: dict[str, Any]) -> dict[str, Any]:
    """One answer with the units of several."""
    return {"status": "ok", "data": [p["data"][0] for p in payloads]}


OTHER = cloud_payload(regenerations=111, number="99999999")
OTHER_PRO = cloud_payload(regenerations=666, number="99999999", dt="0x58")
OWN = cloud_payload(regenerations=222)
OFFLINE = cloud_payload(regenerations=777, status="offline")
OUTDATED = cloud_payload(regenerations=888, age=11)
UNNAMED = cloud_payload(regenerations=333, number=None)
UNNAMED_SAFE = cloud_payload(regenerations=444, number=None, dt="0x42")
REVERSED = cloud_payload(regenerations=555)
cloud_registers(REVERSED)["3"]["data"] = (
    le(NUMBER)[6:] + le(NUMBER)[4:6] + (le(NUMBER)[2:4] + le(NUMBER)[:2])
)


@pytest.mark.parametrize(
    ("payload", "number", "model", "regenerations"),
    [
        (OWN, NUMBER, ISOFT_UNIT, 222),
        (_account(OTHER, OWN), NUMBER, ISOFT_UNIT, 222),
        (_account(OWN, OTHER), NUMBER, ISOFT_UNIT, 222),
        (_account(OTHER, REVERSED), NUMBER, PRO_UNIT, 555),
        # No number to compare: the only unit, or the only one of this model.
        (UNNAMED, NUMBER, ISOFT_UNIT, 333),
        (_account(OTHER, UNNAMED), NUMBER, ISOFT_UNIT, 333),
        (_account(UNNAMED_SAFE, UNNAMED), NUMBER, ISOFT_UNIT, 333),
        (_account(UNNAMED_SAFE, UNNAMED), NUMBER, SAFE_UNIT, 444),
        (OTHER, None, ISOFT_UNIT, 111),
        # An i-soft Pro may tell something else there.
        (OTHER_PRO, NUMBER, PRO_UNIT, 666),
        # The number counts more than the type; the cloud may name it differently.
        (_account(UNNAMED_SAFE, OWN), NUMBER, SAFE_UNIT, 222),
        # After the module was replaced the account may hold the unit twice.
        (_account(OFFLINE, OWN), NUMBER, ISOFT_UNIT, 222),
        (_account(OUTDATED, OWN), NUMBER, ISOFT_UNIT, 222),
        (_account(OWN, OFFLINE), NUMBER, ISOFT_UNIT, 222),
    ],
)
def test_the_values_are_those_of_this_unit(
    payload: dict[str, Any], number: int | None, model: Any, regenerations: int
) -> None:
    """An account may have several units, also such that are no softener."""
    state = parse_state(payload, number, model)
    assert state.regeneration_count == regenerations


@pytest.mark.parametrize(
    ("payload", "number", "model"),
    [
        (OTHER, NUMBER, ISOFT_UNIT),
        # Another device of JUDO, whose type is no softener.
        (cloud_payload(number="99999999", dt="0x44"), NUMBER, ISOFT_UNIT),
        (_account(UNNAMED, UNNAMED), NUMBER, ISOFT_UNIT),
        # Also the only unit is not ours when it is of another model.
        (OTHER_PRO, NUMBER, SAFE_UNIT),
        (OTHER_PRO, NUMBER, ISOFT_UNIT),
        (OTHER_PRO, NUMBER, SOFTWELL_UNIT),
        (UNNAMED, NUMBER, SAFE_UNIT),
        (UNNAMED_SAFE, NUMBER, SOFTWELL_UNIT),
        (cloud_payload(number=None, dt="0x44"), NUMBER, SAFE_UNIT),
        (cloud_payload(number=None, dt=""), NUMBER, SAFE_UNIT),
        (OTHER_PRO, None, SAFE_UNIT),
        # Nor while ours has not told its model yet.
        (UNNAMED, NUMBER, None),
        (cloud_payload(number=None, dt="0x44"), NUMBER, None),
        (_account(UNNAMED, UNNAMED_SAFE), NUMBER, None),
        (_account(UNNAMED, UNNAMED_SAFE), NUMBER, SOFTWELL_UNIT),
        ({"status": "ok", "data": []}, NUMBER, ISOFT_UNIT),
        ({"status": "ok"}, NUMBER, ISOFT_UNIT),
        ({"status": "ok", "data": [5, {"data": "x"}, {"data": [5]}]}, NUMBER, None),
    ],
)
def test_no_values_rather_than_those_of_another_unit(
    payload: dict[str, Any], number: int, model: Any
) -> None:
    """When it cannot be told, the cloud sensors stay unavailable."""
    with pytest.raises(JudoCloudError, match="not in the account"):
        parse_state(payload, number, model)


@pytest.mark.parametrize("dt", ["0x44", "zz", ""])
def test_the_model_has_to_be_known(dt: str) -> None:
    """Without the model the values cannot be read; it follows with the next cycle."""
    with pytest.raises(JudoCloudError, match="type of the unit is not known"):
        parse_state(cloud_payload(dt=dt), NUMBER, None)
    assert parse_state(cloud_payload(dt="0x42", valve=1), NUMBER, None).status == (
        "vacation"
    )
