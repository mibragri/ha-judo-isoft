"""Tests for the local API client."""

import asyncio
from collections.abc import Coroutine
import re
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo import registers as reg
from custom_components.judo.api import (
    JudoApi,
    JudoApiAuthError,
    JudoApiBusyError,
    JudoApiConnectionError,
    JudoApiEmptyError,
    JudoApiError,
    JudoApiRefusedError,
    JudoApiUnsupportedError,
    Throttle,
    clean_address,
    module_url,
)
from custom_components.judo.models import PRO, SAFE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .conftest import HOST, FakeJudo, Reply
from .harness import AiohttpClientMocker, async_fire_time_changed

GAP = 11.0


def make_api(
    hass: HomeAssistant,
    throttle: Throttle | None = None,
    *,
    address: str = HOST,
    password: str | None = None,
) -> JudoApi:
    """An API client on the mocked session."""
    return JudoApi(
        address,
        "admin",
        password or "pw",
        async_get_clientsession(hass),
        throttle or Throttle(),
    )


async def settle() -> None:
    """Run everything that does not wait for time to pass."""
    for _ in range(20):
        await asyncio.sleep(0)


async def after(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    """Let seconds pass for everything that waits."""
    freezer.tick(seconds)
    async_fire_time_changed(hass)
    await settle()


def start[T](hass: HomeAssistant, call: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """Run a call that has to wait."""
    return hass.async_create_background_task(call, "call")


# --- reading ---


async def test_reads_decode_the_register(hass: HomeAssistant, judo: FakeJudo) -> None:
    """The data of the answer goes through the register's decoder."""
    api = make_api(hass)
    assert await api.get_type() == 0x43
    assert await api.get_number() == 12345678
    assert await api.read(reg.TOTAL_WATER, SAFE) == 100_000
    assert judo.reads == ["FF00", "0600", "2800"]


@pytest.mark.parametrize("code", range(5))
async def test_error_frames_are_errors(
    hass: HomeAssistant, judo: FakeJudo, code: int
) -> None:
    """HTTP 200 with FF and a code is JUDO's way to say that it failed."""
    judo.registers["5700"] = judo.registers["FF00"] = f"FF{code:04X}"
    api = make_api(hass)
    with pytest.raises(JudoApiRefusedError, match=f"error {code}"):
        await api.read(reg.SALT_WARNING_DAYS, SAFE)
    with pytest.raises(JudoApiRefusedError):
        await api.get_type()


@pytest.mark.parametrize("answer", ["00", "FF", "0000", "FFFFFFFF"])
async def test_no_type_is_an_error(
    hass: HomeAssistant, judo: FakeJudo, answer: str
) -> None:
    """A failed read must not look like an unknown device."""
    judo.registers["FF00"] = answer
    with pytest.raises(JudoApiError, match="no device type"):
        await make_api(hass).get_type()


@pytest.mark.parametrize("answer", ["00000000", "FFFFFFFF"])
async def test_no_number_is_an_error(
    hass: HomeAssistant, judo: FakeJudo, answer: str
) -> None:
    """Nor must it look like another unit."""
    judo.registers["0600"] = answer
    with pytest.raises(JudoApiError, match="no device number"):
        await make_api(hass).get_number()


@pytest.mark.parametrize("answer", ["FF0005", "FF", "FF00000000000000"])
async def test_what_only_looks_like_an_error_frame(
    hass: HomeAssistant, judo: FakeJudo, answer: str
) -> None:
    """5 means "formally correct"; one byte or more than three are values."""
    judo.registers["2300"] = answer
    assert await make_api(hass).read(reg.HARDNESS_UNIT, SAFE) == 255


async def test_three_bytes_are_an_error_only_after_ff(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """JUDO's example of a software version ends like an error code."""
    judo.registers["0100"] = "0C0001"
    assert await make_api(hass).read(reg.SOFTWARE_VERSION, PRO) == "1.0.12"


@pytest.mark.parametrize("answer", ["zz", "123", "0F 00", " 0F00", "0F00 "])
async def test_data_that_is_no_hex_is_an_error(
    hass: HomeAssistant, judo: FakeJudo, answer: str
) -> None:
    """Only complete hex bytes without blanks are an answer."""
    judo.registers["5100"] = answer
    with pytest.raises(JudoApiError, match="unexpected data for 5100"):
        await make_api(hass).read(reg.TARGET_HARDNESS, SAFE)


async def test_a_value_of_the_wrong_length_is_an_error(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The decoder's refusal names the register and the answer."""
    judo.registers["2800"] = "A0"
    with pytest.raises(JudoApiError, match="unexpected value for 2800: a0"):
        await make_api(hass).read(reg.TOTAL_WATER, SAFE)


@pytest.mark.parametrize(
    ("body", "error", "message"),
    [
        ("<html>busy</html>", JudoApiError, "2800: the answer is not JSON"),
        ("", JudoApiError, "2800: the answer is not JSON"),
        ("[" * 50_000, JudoApiError, "2800: the answer is not JSON"),
        ('{"data": "' + "0" * 70_000 + '"}', JudoApiError, "2800: .* too long"),
        ('["data"]', JudoApiError, "unexpected answer for 2800"),
        ('{"data": 5}', JudoApiError, "unexpected data for 2800: 5"),
        ('{"data": "\xff"}', JudoApiError, "unexpected data for 2800"),
        ("{}", JudoApiEmptyError, "empty answer for 2800"),
        ('{"data": ""}', JudoApiEmptyError, "empty answer for 2800"),
        ('{"data": null}', JudoApiEmptyError, "empty answer for 2800"),
    ],
)
async def test_unusable_bodies_are_errors(
    hass: HomeAssistant,
    judo: FakeJudo,
    body: str,
    error: type[JudoApiError],
    message: str,
) -> None:
    """Whatever the module sends, the error names the register and the cause."""
    judo.bodies["2800"] = body
    with pytest.raises(error, match=message) as raised:
        await make_api(hass).read(reg.TOTAL_WATER, SAFE)
    assert type(raised.value) is error


async def test_error_texts_are_short(hass: HomeAssistant, judo: FakeJudo) -> None:
    """A long answer does not end up in the log as a whole."""
    api = make_api(hass)
    judo.registers["2800"] = "x" * 5000
    with pytest.raises(JudoApiError) as no_hex:
        await api.read(reg.TOTAL_WATER, SAFE)
    judo.registers["2800"] = "00" * 5000
    with pytest.raises(JudoApiError) as too_long:
        await api.read(reg.TOTAL_WATER, SAFE)
    assert len(str(no_hex.value)) < 120
    assert len(str(too_long.value)) < 120


async def test_bodies_that_are_not_utf8(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Broken characters outside the data do no harm; a byte order mark neither."""
    aioclient_mock.get(
        re.compile("2800"), content=b'\xef\xbb\xbf{"x": "\xff", "data": "01000000"}'
    )
    assert await make_api(hass).read(reg.TOTAL_WATER, SAFE) == 1


@pytest.mark.parametrize(
    ("status", "error", "message"),
    [
        (400, JudoApiUnsupportedError, "HTTP 400 for 2800"),
        (401, JudoApiAuthError, "HTTP 401"),
        (429, JudoApiBusyError, "HTTP 429 for 2800"),
        (500, JudoApiError, "HTTP 500 for 2800"),
        (503, JudoApiBusyError, "HTTP 503 for 2800"),
        (302, JudoApiError, "HTTP 302 for 2800"),
    ],
)
async def test_http_status(
    hass: HomeAssistant,
    judo: FakeJudo,
    status: int,
    error: type[JudoApiError],
    message: str,
) -> None:
    """The manual: 400 is not allowed on this unit, 429 the control unit is busy."""
    judo.status["2800"] = status
    with pytest.raises(error, match=message) as raised:
        await make_api(hass).read(reg.TOTAL_WATER, SAFE)
    assert type(raised.value) is error


async def test_a_busy_read_is_repeated_once(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """One 429 costs no value; a module that stays busy is not pestered."""
    api = make_api(hass)
    judo.once["2800"] = [Reply(status=429)]
    assert await api.read(reg.TOTAL_WATER, SAFE) == 100_000
    judo.reads.clear()
    judo.status["2800"] = 429
    with pytest.raises(JudoApiBusyError):
        await api.read(reg.TOTAL_WATER, SAFE)
    assert judo.reads == ["2800", "2800"]


@pytest.mark.parametrize("exc", [TimeoutError(), ConnectionResetError()])
async def test_no_answer_is_a_connection_error(
    hass: HomeAssistant, judo: FakeJudo, exc: Exception
) -> None:
    """A read that gets no answer is not repeated; the next cycle asks again."""
    judo.once["2800"] = [Reply(exc=exc)]
    with pytest.raises(JudoApiConnectionError, match="2800"):
        await make_api(hass).read(reg.TOTAL_WATER, SAFE)
    assert judo.reads == ["2800"]


# --- acting on the unit ---


async def test_actions_post_their_command(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Each action sends its command once."""
    api = make_api(hass)
    await api.act("350000")
    await api.act("3C00")
    await api.act("3D00")
    await api.act("4100")
    assert judo.writes == ["350000", "3C00", "3D00", "4100"]
    assert judo.reads == []


@pytest.mark.parametrize("command", ["3C00", "3D00", "4100"])
@pytest.mark.parametrize(
    "reply",
    [
        Reply(status=429),
        Reply(status=503),
        Reply(status=500),
        Reply(status=401),  # also valid credentials, while the module restarts
        Reply(data="FF0004"),
        Reply(exc=TimeoutError()),
        Reply(exc=ConnectionResetError()),
    ],
)
async def test_valve_commands_are_repeated(
    hass: HomeAssistant,
    judo: FakeJudo,
    command: str,
    reply: Reply,
) -> None:
    """Closing the water must not get lost: it has the same effect when repeated."""
    judo.once[command] = [reply, reply]
    await make_api(hass).act(command)
    assert judo.writes == [command] * 3


async def test_valve_commands_give_up_after_three_attempts(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Then the user has to know."""
    judo.registers["3C00"] = "FF0004"
    with pytest.raises(JudoApiRefusedError, match="3C00"):
        await make_api(hass).act("3C00")
    assert judo.writes == ["3C00"] * 3


async def test_a_command_the_unit_does_not_know_is_not_repeated(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """HTTP 400 stays the answer."""
    judo.status["3C00"] = 400
    with pytest.raises(JudoApiUnsupportedError):
        await make_api(hass).act("3C00")
    assert judo.writes == ["3C00"]


@pytest.mark.parametrize(
    "reply",
    [Reply(status=429), Reply(data="FF0004"), Reply(exc=TimeoutError())],
)
async def test_a_regeneration_is_never_repeated(
    hass: HomeAssistant, judo: FakeJudo, reply: Reply
) -> None:
    """The first command may have worked; a second would cost salt and water."""
    judo.once["350000"] = [reply]
    with pytest.raises(JudoApiError):
        await make_api(hass).act("350000")
    assert judo.writes == ["350000"]


@pytest.mark.parametrize(
    ("older", "newer", "sent"),
    [
        # Close fails, the user opens instead: the water must not go off after that.
        ("3C00", "3D00", ["3C00", "3D00"]),
        ("3D00", "3C00", ["3D00", "3C00"]),
        # Opening ends the vacation mode, and closing is more than it.
        ("3D00", "4100", ["3D00", "4100"]),
        ("4100", "3D00", ["4100", "3D00"]),
        ("4100", "3C00", ["4100", "3C00"]),
        # A calendar that starts the vacation mode does not turn the water back on.
        ("3C00", "4100", ["3C00", "4100", "3C00"]),
        # Two automations for the same leak; and what has nothing to do with it.
        ("3C00", "3C00", ["3C00", "3C00", "3C00"]),
        ("3C00", "350000", ["3C00", "3C00", "350000"]),
    ],
)
async def test_an_opposite_command_ends_the_repeats_of_an_older_one(
    hass: HomeAssistant, judo: FakeJudo, older: str, newer: str, sent: list[str]
) -> None:
    """Only that one: a close is given up for an open and nothing else."""
    api = make_api(hass)
    hold = judo.hold[older] = asyncio.Event()
    judo.once[older] = [Reply(status=429)]
    first = start(hass, api.act(older))
    await settle()
    second = start(hass, api.act(newer))
    await settle()
    hold.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert judo.writes == sent
    given_up = len(sent) == 2
    assert isinstance(results[0], JudoApiBusyError) is given_up
    assert results[1] is None


# --- one request at a time ---


@pytest.mark.parametrize("method", ["read", "write"])
async def test_requests_keep_the_rate_limit_gap(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, method: str
) -> None:
    """Less than about ten seconds apart the module answers empty."""
    api = make_api(hass)
    with patch("custom_components.judo.api.MIN_API_GAP", GAP):
        await api.get_type()  # the first one goes at once
        second = start(hass, api.get_number() if method == "read" else api.act("3C00"))
        await settle()
        await after(hass, freezer, GAP - 1)
        assert not second.done()
        assert judo.reads + judo.writes == ["FF00"]
        await after(hass, freezer, 1)
        assert second.done()


@pytest.mark.parametrize(
    ("status", "header", "wait"),
    [
        (429, "2", 11),
        (429, "30", 30),
        (503, "30", 30),
        (429, "86400", 60),
        (429, "soon", 11),
        (429, None, 11),
        (429, "-5", 11),
    ],
)
async def test_retry_after_is_kept(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    status: int,
    header: str | None,
    wait: int,
) -> None:
    """Never less than the gap, and never so long that the integration stops."""
    judo.once["2800"] = [
        Reply(status=status, headers={"Retry-After": header} if header else {})
    ]
    with patch("custom_components.judo.api.MIN_API_GAP", GAP):
        reading = start(hass, make_api(hass).read(reg.TOTAL_WATER, SAFE))
        await settle()
        await after(hass, freezer, wait - 1)
        assert judo.reads == ["2800"]
        await after(hass, freezer, 1)
        assert judo.reads == ["2800", "2800"]
    assert await reading == 100_000


async def test_a_valve_command_goes_before_the_waiting_reads(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """On a leak the close command waits for the gap only, not for a whole cycle."""
    api = make_api(hass)
    with patch("custom_components.judo.api.MIN_API_GAP", GAP):
        await api.get_type()
        reads = [
            start(hass, call)
            for call in (
                api.read(reg.TOTAL_WATER, SAFE),
                api.get_number(),
                api.get_type(),
            )
        ]
        await settle()
        await after(hass, freezer, 5)
        closing = start(hass, api.act("3C00"))
        await settle()
        await after(hass, freezer, 6)
        assert closing.done()
        asked = ["FF00"]
        assert judo.reads == asked
        for register in ("2800", "0600", "FF00"):
            await after(hass, freezer, GAP)
            asked.append(register)
            assert judo.reads == asked
    await asyncio.gather(*reads)


async def test_a_cancelled_request_frees_the_module(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Unloading cancels a refresh while it waits or while the module answers."""
    api = make_api(hass)
    judo.hold["2800"] = asyncio.Event()
    with patch("custom_components.judo.api.MIN_API_GAP", GAP):
        running = start(hass, api.read(reg.TOTAL_WATER, SAFE))
        await settle()
        waiting = start(hass, api.read(reg.SOFT_WATER, SAFE))
        last = start(hass, api.get_type())
        await settle()
        running.cancel()
        waiting.cancel()
        await settle()
        await after(hass, freezer, GAP)
        assert last.done()
    assert judo.reads == ["2800", "FF00"]


# --- address and credentials ---


@pytest.mark.parametrize(
    ("entered", "url", "stored"),
    [
        ("192.0.2.10", "http://192.0.2.10", "192.0.2.10"),
        ("  192.0.2.10 ", "http://192.0.2.10", "192.0.2.10"),
        ("192.0.2.10/", "http://192.0.2.10", "192.0.2.10"),
        ("http://192.0.2.10/api/rest", "http://192.0.2.10", "192.0.2.10"),
        ("HTTP://Judo.Local", "http://judo.local", "judo.local"),
        ("judo.local:8080", "http://judo.local:8080", "judo.local:8080"),
        ("https://192.0.2.10/", "https://192.0.2.10", "https://192.0.2.10"),
        ("http://user:pw@192.0.2.10", "http://192.0.2.10", "192.0.2.10"),
        ("2001:db8::1", "http://[2001:db8::1]", "[2001:db8::1]"),
        ("[2001:db8::1]:80", "http://[2001:db8::1]", "[2001:db8::1]"),
    ],
)
def test_address(entered: str, url: str, stored: str) -> None:
    """Whatever is pasted from the browser works; only https:// means HTTPS."""
    assert str(module_url(entered)) == url
    assert clean_address(entered) == stored
    assert str(module_url(stored)) == url


@pytest.mark.parametrize(
    "entered", ["", "  ", "http://", "ftp://192.0.2.10", "192.0.2.10:port", "a b"]
)
def test_unusable_address(entered: str) -> None:
    """An address that cannot work is refused instead of being asked."""
    with pytest.raises(ValueError):
        clean_address(entered)


@pytest.mark.parametrize("address", [HOST, f"https://{HOST}"])
async def test_requests_go_to_the_rest_interface(
    hass: HomeAssistant, judo: FakeJudo, address: str
) -> None:
    """The path of the manual below the address, without following redirects."""
    await make_api(hass, address=address).get_type()
    assert str(judo.urls[-1]) == f"{module_url(address)}/api/rest/FF00"


async def test_a_silent_module_does_not_stop_the_integration(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A request that is accepted but never answered ends after 15 seconds."""
    judo.hold["FF00"] = asyncio.Event()
    api = make_api(hass)
    silent = start(hass, api.get_type())
    await settle()
    await after(hass, freezer, 14)
    assert not silent.done()
    await after(hass, freezer, 1)
    with pytest.raises(JudoApiConnectionError, match="in time"):
        await silent
    assert await api.get_number() == 12345678


async def test_the_password_does_not_follow_a_redirect(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The module never redirects its REST interface; whoever does is not it."""
    session = async_get_clientsession(hass)
    with patch.object(session, "request", wraps=session.request) as request:
        await make_api(hass).get_type()
    assert request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    ("password", "header"),
    [
        ("pässword", "Basic YWRtaW46cORzc3dvcmQ="),  # Latin-1, as the module wants it
        ("p€ss", "Basic YWRtaW46cOKCrHNz"),  # not in Latin-1: UTF-8
    ],
)
async def test_requests_carry_basic_auth(
    hass: HomeAssistant,
    judo: FakeJudo,
    aioclient_mock: AiohttpClientMocker,
    password: str,
    header: str,
) -> None:
    """The module's username and password go in a Basic auth header."""
    await make_api(hass, password=password).get_type()
    assert aioclient_mock.mock_calls[-1][3] == {"Authorization": header}
