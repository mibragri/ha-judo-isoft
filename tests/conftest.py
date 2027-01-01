"""Shared fixtures for the JUDO tests.

No test talks to a real device or to myjudo.eu: FakeJudo and FakeCloud answer
the HTTP requests through Home Assistant's aiohttp client mock. All values are
made up.
"""

import asyncio
from collections.abc import Generator
from dataclasses import dataclass, field
import re
from typing import Any
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from aiohttp import ClientConnectionError
from freezegun.api import FrozenDateTimeFactory
import pytest
from yarl import URL

from custom_components.judo.const import DOMAIN
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from .harness import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
    MockConfigEntry,
    async_fire_time_changed,
)

HOST = "192.0.2.10"  # documentation address (RFC 5737)
DEVICE_NUMBER = "12345678"
UNIQUE_ID = f"judo-{DEVICE_NUMBER}"
CLOUD_USER = "user@example.com"
CLOUD_PASSWORD = "cloud-secret"
SCAN = 300


def le(value: int, size: int = 4) -> str:
    """Hex string of value as little-endian bytes."""
    return value.to_bytes(size, "little").hex().upper()


def default_registers() -> dict[str, str]:
    """Made-up register contents of a plausible unit."""
    return {
        "FF00": "43",  # i-soft K
        "0600": le(int(DEVICE_NUMBER)),
        "0100": "000104",  # software 4.01
        "0E00": "6553F100",  # 2023-11-14, big-endian timestamp
        "5100": "0F00",  # 15
        "2300": "00",  # °dH
        "5600": le(25000, 2) + le(120, 2),  # 25 kg, 120 days
        "5700": "0E",  # 14 days
        "5800": "FFFFFFFF",  # no service contact
        "2800": le(100_000),  # 100 m³
        "2900": le(80_000),  # 80 m³
        "2500": "0503" + le(100, 2),  # 100 d 3 h 5 min
    }


@dataclass(kw_only=True)
class Reply:
    """One answer that differs from what the module normally sends."""

    data: str = ""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    exc: Exception | None = None


class FakeJudo:
    """Answers the connectivity module's REST API."""

    def __init__(self, aioclient_mock: AiohttpClientMocker, host: str = HOST) -> None:
        """Register the fake on the client mock."""
        self.registers = default_registers()
        self.status: dict[str, int] = {}
        self.broken: set[str] = set()  # registers that raise a connection error
        self.bodies: dict[str, str] = {}  # registers answering with a raw body
        self.once: dict[str, list[Reply]] = {}  # taken first, one per request
        self.urls: list[URL] = []
        self.writes: list[str] = []
        self.reads: list[str] = []
        # When set, requests for these registers wait until the event is set.
        self.hold: dict[str, asyncio.Event] = {}
        pattern = re.compile(rf"^https?://{re.escape(host)}(:\d+)?/api/rest/")
        aioclient_mock.get(pattern, side_effect=self._handle)
        aioclient_mock.post(pattern, side_effect=self._handle)

    async def _handle(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        self.urls.append(url)
        register = url.path.rsplit("/", 1)[1]
        (self.writes if method.upper() == "POST" else self.reads).append(register)
        if register in self.hold:
            await self.hold[register].wait()
        if self.once.get(register):
            reply = self.once[register].pop(0)
            return AiohttpClientMockResponse(
                method,
                url,
                status=reply.status,
                headers=reply.headers,
                json={"data": reply.data},
                exc=reply.exc,
            )
        if register in self.broken:
            return AiohttpClientMockResponse(
                method, url, exc=ClientConnectionError("down")
            )
        if register in self.status:
            return AiohttpClientMockResponse(method, url, status=self.status[register])
        if register in self.bodies:
            return AiohttpClientMockResponse(method, url, text=self.bodies[register])
        return AiohttpClientMockResponse(
            method, url, json={"data": self.registers.get(register, "")}
        )


def table(index: int, values: dict[int, int]) -> str:
    """A register of 32 bytes as the cloud sends it: "<n>:" and hex."""
    raw = bytearray(32)
    for position, value in values.items():
        raw[position] = value
    return f"{index - 790}:{raw.hex().upper()}"


def cloud_payload(
    *,
    flow: int = 120,
    hardness: int = 20,
    regenerations: int = 500,
    regenerating: bool = False,
    battery: int = 80,
    maintenance_hours: int = 240,
    valve: int = 0,
    variant: int = 0,
    number: str | None = DEVICE_NUMBER,
    dt: str = "0x43",
    status: str = "online",
    age: int = 0,
) -> dict[str, Any]:
    """A myjudo.eu device-data answer with made-up values.

    The structure is that of a published answer of an i-soft; valve is byte 0 and
    variant byte 18 of register 792.
    """
    registers: dict[str, Any] = {
        "7": le(maintenance_hours, 2) + "07001500",
        "93": "000000" + le(battery, 1) + "00",
        "790": table(
            790,
            # What is next to the values that are used is not 0.
            {1: 2, 15: 9, 16: flow & 0xFF, 17: flow >> 8, 18: 9, 26: hardness, 27: 9},
        ),
        "791": table(
            791,
            # 0xC0 is set on units that do not regenerate.
            {
                0: 0xC1 if regenerating else 0xC0,
                29: 9,
                30: regenerations & 0xFF,
                31: regenerations >> 8,
            },
        ),
        "792": table(792, {0: valve, 1: 0x38, 18: variant}),
    }
    if number is not None:
        registers["3"] = le(int(number))
    data: dict[str, Any] = {
        index: {"data": value, "st": "OK", "er": ""}
        for index, value in registers.items()
    }
    data |= {"793": None, "794": None, "lu": "2026-10-12 12:00:00", "df": age}
    device = {"da": "0x1", "dt": dt, "sv": "4.01", "data": data}
    module = {"serialnumber": "0", "status": status, "data": [device]}
    return {"status": "ok", "data": [module]}


def cloud_registers(payload: dict[str, Any], unit: int = 0) -> dict[str, Any]:
    """The registers of a unit in a payload."""
    registers: dict[str, Any] = payload["data"][unit]["data"][0]["data"]
    return registers


class FakeCloud:
    """Answers myjudo.eu."""

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Register the fake on the client mock."""
        self.payload: Any = cloud_payload()
        self.login_answer: Any = {"status": "ok", "token": "tok-1"}
        self.login_status = 200
        self.data_status = 200
        self.data_body: str | None = None  # raw body instead of payload
        self.expire_next = False  # answer the next data request with "login failed"
        self.down = False
        self.logins = 0
        self.urls: list[URL] = []
        # When set, device data requests wait until the event is set.
        self.hold: asyncio.Event | None = None
        aioclient_mock.get(
            re.compile(r"^https://www\.myjudo\.eu/interface/"), side_effect=self._handle
        )

    async def _handle(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        self.urls.append(url)
        if self.down:
            return AiohttpClientMockResponse(
                method, url, exc=ClientConnectionError("down")
            )
        # The client mock replaces the URL's query with the params (aiohttp
        # extends it), so only the params are visible here.
        if "user" in url.query:
            self.logins += 1
            return AiohttpClientMockResponse(
                method, url, status=self.login_status, json=self.login_answer
            )
        if self.hold is not None:
            await self.hold.wait()
        if self.expire_next:
            self.expire_next = False
            return AiohttpClientMockResponse(
                method, url, json={"status": "error", "data": "login failed"}
            )
        if self.data_body is not None:
            return AiohttpClientMockResponse(method, url, text=self.data_body)
        return AiohttpClientMockResponse(
            method, url, status=self.data_status, json=self.payload
        )


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components/."""


@pytest.fixture(autouse=True)
def no_complaint_of_home_assistant(
    caplog: pytest.LogCaptureFixture,
) -> Generator[None]:
    """Fail where Home Assistant logs that the integration uses something outdated."""
    yield
    for record in caplog.get_records("call"):
        assert "Detected that custom integration" not in record.getMessage()


@pytest.fixture(autouse=True)
def fixed_start_time(freezer: FrozenDateTimeFactory) -> None:
    """Start every test at the same instant, far from midnight in the test time zone.

    The harness runs in US/Pacific; a test started late in the evening there crossed
    midnight while advancing the clock and reset the daily counters.
    """
    freezer.move_to("2026-10-12 12:00:00+00:00")


@pytest.fixture(autouse=True)
def no_rate_limit_wait() -> Generator[None]:
    """Do not wait the module's rate-limit gap in tests."""
    with patch("custom_components.judo.api.MIN_API_GAP", 0):
        yield


@pytest.fixture(autouse=True)
def waited() -> Generator[AsyncMock]:
    """How long a config flow waits for a module; no time passes."""
    sleep = AsyncMock()
    with patch("custom_components.judo.config_flow.asyncio", Mock(sleep=sleep)):
        yield sleep


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Create every entity enabled, also those disabled by default."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


@pytest.fixture
def judo(aioclient_mock: AiohttpClientMocker) -> FakeJudo:
    """The fake connectivity module."""
    return FakeJudo(aioclient_mock)


@pytest.fixture
def cloud(aioclient_mock: AiohttpClientMocker) -> FakeCloud:
    """The fake cloud relay."""
    return FakeCloud(aioclient_mock)


def make_entry(
    *,
    cloud: bool = False,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    **kwargs: Any,
) -> MockConfigEntry:
    """A config entry like the config flow creates it."""
    entry_data = {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "pw"}
    if cloud:
        entry_data |= {"cloud_user": CLOUD_USER, "cloud_password": CLOUD_PASSWORD}
    entry_data |= data or {}
    kwargs.setdefault("unique_id", UNIQUE_ID)
    kwargs.setdefault("minor_version", 2)
    kwargs.setdefault("title", f"JUDO i-soft K ({DEVICE_NUMBER})")
    return MockConfigEntry(
        domain=DOMAIN, data=entry_data, options=options or {}, **kwargs
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add and set up the entry, including the background first refresh."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def setup_counted(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """Set up a new entry and run a second cycle, which confirms the counters.

    Without earlier state the first counter reading waits for a second one.
    """
    await setup_entry(hass, entry)
    await next_cycle(hass, freezer)


async def next_cycle(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let one scan interval pass and the refresh run."""
    freezer.tick(SCAN)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def entity_id(
    hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str
) -> str:
    """The entity id of one of the entry's entities."""
    eid = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert eid is not None, key
    return eid


def state(
    hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str
) -> State:
    """The state of one of the entry's entities."""
    current = hass.states.get(entity_id(hass, entry, platform, key))
    assert current is not None, key
    return current
