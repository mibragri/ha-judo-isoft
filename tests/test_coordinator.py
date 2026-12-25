"""Tests for the data update coordinator."""

import asyncio
import re
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.judo.const import CONF_MODEL, DOMAIN, SOFTENER_TYPES
from custom_components.judo.coordinator import async_get_api
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .conftest import (
    DEVICE_NUMBER,
    HOST,
    SCAN,
    FakeCloud,
    FakeJudo,
    cloud_payload,
    default_registers,
    entity_id,
    make_entry,
    next_cycle,
    setup_entry,
    state,
)


async def test_cloud_failure_keeps_local_sensors(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A broken cloud never makes the local sensors unavailable (J9)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "live_flow").state == "120"

    cloud.data_body = "<html>maintenance</html>"
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "live_flow").state == STATE_UNAVAILABLE

    cloud.data_body = None
    cloud.down = True
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "live_flow").state == STATE_UNAVAILABLE

    cloud.down = False
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "live_flow").state == "120"


async def test_local_failure_makes_sensors_unavailable(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A module that does not answer is shown as unavailable."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.bodies["2800"] = "<html>busy</html>"
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNAVAILABLE


async def test_clients_for_one_module_share_the_rate_limit(
    hass: HomeAssistant, judo: FakeJudo, aioclient_mock: AiohttpClientMocker
) -> None:
    """A config flow's client waits for the coordinator's last request (J7)."""
    aioclient_mock.get(re.compile(r"^http://192\.0\.2\.99/"), json={"data": "01"})
    first = async_get_api(
        hass, {CONF_HOST: HOST, CONF_USERNAME: "a", CONF_PASSWORD: "b"}
    )
    second = async_get_api(
        hass, {CONF_HOST: HOST, CONF_USERNAME: "a", CONF_PASSWORD: "c"}
    )
    other = async_get_api(
        hass, {CONF_HOST: "192.0.2.99", CONF_USERNAME: "a", CONF_PASSWORD: "b"}
    )
    with (
        patch("custom_components.judo.api.MIN_API_GAP", 11.0),
        patch("custom_components.judo.api.asyncio.sleep", AsyncMock()) as sleep,
    ):
        await first.get_total_water_l()
        await other.get_target_hardness()
        sleep.assert_not_called()
        await second.get_soft_water_l()
        sleep.assert_called_once()


async def test_unload_cancels_a_running_refresh(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A refresh still waiting on the module does not outlive the entry (J7)."""
    judo.hold["2800"] = asyncio.Event()
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert judo.reads[-1] == "2800"  # the first refresh hangs here

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    del judo.hold["2800"]
    api = async_get_api(hass, entry.data)
    # The cancelled refresh released the module: this does not wait for it.
    async with asyncio.timeout(1):
        assert await api.get_total_water_l() == 100_000


async def test_rejected_credentials_start_reauthentication(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """HTTP 401 during a refresh asks the user to sign in again (J10)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.status["2800"] = 401
    await next_cycle(hass, freezer)
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == entry.entry_id


async def test_rejected_cloud_credentials_raise_one_repair_issue(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cloud auth failure is a repair issue, not a warning every cycle (J10).

    The rejected credentials are not sent again until the entry is reloaded,
    which reconfigure does (J3-4).
    """
    cloud.login_answer = {"status": "error", "data": "login failed"}
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    for _ in range(3):
        await next_cycle(hass, freezer)
    issue_id = f"cloud_auth_failed_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert caplog.text.count("rejected the cloud credentials") == 1
    assert cloud.logins == 1
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "live_flow").state == STATE_UNAVAILABLE

    cloud.login_answer = {"status": "ok", "token": "tok-2"}
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert state(hass, entry, "sensor", "live_flow").state == "120"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("register", ["FF00", "0100", "0E00", "5700", "5800", "2500"])
async def test_rejected_credentials_on_any_read_start_reauthentication(
    hass: HomeAssistant, judo: FakeJudo, register: str
) -> None:
    """Optional reads do not swallow an auth error; the entry stays loaded."""
    judo.status[register] = 401
    entry = make_entry()
    await setup_entry(hass, entry)
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert entry.state is ConfigEntryState.LOADED


async def test_cloud_without_regeneration_values(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """A model without the regeneration register leaves that sensor unknown."""
    payload = cloud_payload()
    del payload["data"][0]["data"][0]["data"]["791"]
    cloud.payload = payload
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "regeneration_count").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "live_flow").state == "120"


async def test_unreachable_module_fails_the_cycle_at_the_first_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A connection error ends the cycle at once; Connected goes off without delay (L3)."""
    judo.registers["0100"] = ""  # unsupported: skipped, the cycle goes on
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.last_update_success
    for register in default_registers():
        judo.broken.add(register)
    reads = len(judo.reads)
    await next_cycle(hass, freezer)
    assert judo.reads[reads:] == ["0100"]
    assert state(hass, entry, "binary_sensor", "connectivity").state == "off"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_unsupported_operating_time_leaves_the_other_values(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Operating time is optional: an empty answer only leaves it unknown (J3-3)."""
    judo.registers["2500"] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.last_update_success
    assert state(hass, entry, "sensor", "operating_time").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "salt_range").state == "120"


async def test_optional_read_without_answer_ends_the_cycle(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A module that stops answering at an optional read is not asked again (J3-9)."""
    judo.broken.add("5700")
    entry = make_entry()
    await setup_entry(hass, entry)
    assert not entry.runtime_data.last_update_success
    assert judo.reads[-1] == "5700"


def _cycle_reads(judo: FakeJudo, before: int) -> list[str]:
    """Registers read since before."""
    return judo.reads[before:]


async def _hours(hass: HomeAssistant, freezer: FrozenDateTimeFactory, n: int) -> None:
    """Let n hours pass, one refresh each."""
    for _ in range(n):
        freezer.tick(3600)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_settings_are_read_hourly(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Target hardness, salt warning and service contact change rarely (J3-7)."""
    judo.registers["FF00"] = "42"  # with a valve, so there is a leakage button
    entry = make_entry()
    await setup_entry(hass, entry)
    assert {"5100", "5700", "5800"} <= set(judo.reads)
    before = len(judo.reads)
    await next_cycle(hass, freezer)
    # A cycle now reads only the salt range and the two counters.
    assert _cycle_reads(judo, before) == ["5600", "2800", "2900"]
    for _ in range(3600 // SCAN - 2):
        await next_cycle(hass, freezer)
    assert "5100" not in _cycle_reads(judo, before)
    before = len(judo.reads)
    await next_cycle(hass, freezer)  # an hour after the first read
    assert _cycle_reads(judo, before) == [
        "FF00",
        "5100",
        "5700",
        "5800",
        "5600",
        "2800",
        "2900",
    ]
    assert state(hass, entry, "sensor", "target_hardness").state == "15"

    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "leakage_close")},
        blocking=True,
    )
    before = len(judo.reads)
    await next_cycle(hass, freezer)
    # No write touches a setting register: an action brings nothing forward (V-2).
    assert _cycle_reads(judo, before) == ["5600", "2800", "2900"]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_operating_time_is_read_while_its_sensor_is_enabled(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The enabled sensor gets its register read every cycle (J3-7)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert judo.reads[-1] == "2500"


async def test_operating_time_is_not_read_while_its_sensor_is_disabled(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Disabled by default: nobody sees the value, the module is not asked (J3-7)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.last_update_success
    assert "2500" not in judo.reads


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_registers_that_stay_empty_are_no_longer_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Three empty answers in a row: unsupported until reload (J3-7)."""
    for register in ("0100", "5700", "2500"):
        judo.registers[register] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    await _hours(hass, freezer, 5)
    for register in ("0100", "5700", "2500"):
        assert judo.reads.count(register) == 3, register
    assert state(hass, entry, "sensor", "salt_warning_threshold").state == (
        STATE_UNKNOWN
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert judo.reads.count("0100") == 4


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_an_answer_resets_the_empty_count(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Only empty answers in a row count; one answer in between starts over."""
    judo.registers["2500"] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    await next_cycle(hass, freezer)
    judo.registers["2500"] = default_registers()["2500"]
    await next_cycle(hass, freezer)
    judo.registers["2500"] = ""
    await next_cycle(hass, freezer)
    await next_cycle(hass, freezer)
    await next_cycle(hass, freezer)
    assert judo.reads.count("2500") == 6


async def test_empty_answers_count_only_in_cycles_that_succeed(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A module answering everything empty (rate limit) marks nothing unsupported (V-1)."""
    judo.registers["0100"] = ""
    judo.registers["5100"] = ""  # mandatory: every cycle fails
    entry = make_entry()
    await setup_entry(hass, entry)
    await next_cycle(hass, freezer)
    await next_cycle(hass, freezer)
    assert not entry.runtime_data.last_update_success
    judo.registers |= {"0100": "000104", "5100": "0F00"}
    await next_cycle(hass, freezer)
    assert entry.runtime_data.last_update_success
    assert judo.reads.count("0100") == 4
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, DEVICE_NUMBER)}
    )
    assert device.sw_version == "4.01"


async def test_no_cloud_request_after_unload(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """An unloaded coordinator does not ask the cloud any more (V-7)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await hass.config_entries.async_unload(entry.entry_id)
    requests = len(cloud.urls)
    await coordinator.async_refresh_cloud()
    assert len(cloud.urls) == requests


async def test_removal_clears_the_cloud_repair_issue(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """No repair issue is left for an entry that no longer exists (V-7)."""
    cloud.login_answer = {"status": "error", "data": "login failed"}
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    issue_id = f"cloud_auth_failed_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await hass.config_entries.async_remove(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("code", ["44", "68", "3C", "41", "5F", "99"])
@pytest.mark.parametrize("known", [None, "i-soft K"])
async def test_no_softener_command_reaches_another_device(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    code: str,
    known: str | None,
) -> None:
    """Reading 5100 closes the valve of a ZEWA; it is asked for its type only.

    Also when the entry still names a softener: the address may have passed to
    another unit.
    """
    judo.registers["FF00"] = code
    entry = make_entry(minor_version=2, data={CONF_MODEL: known} if known else None)
    await setup_entry(hass, entry)
    await next_cycle(hass, freezer)
    assert set(judo.reads) == {"FF00"}
    assert judo.writes == []
    assert not entry.runtime_data.last_update_success
    assert f"0x{code}" in caplog.text


@pytest.mark.parametrize("answer", ["", "zz"])
async def test_nothing_is_read_before_the_type_is_known(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, answer: str
) -> None:
    """Without a type no softener command is sent; the values follow its answer."""
    judo.registers["FF00"] = answer
    entry = make_entry(minor_version=2)
    await setup_entry(hass, entry)
    for _ in range(4):
        await next_cycle(hass, freezer)
    assert set(judo.reads) == {"FF00"}
    assert not entry.runtime_data.last_update_success
    judo.registers["FF00"] = "43"
    await next_cycle(hass, freezer)
    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.model == "i-soft K"


async def test_type_is_checked_before_every_settings_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A ZEWA that takes over the address is not sent the hourly 5100."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert judo.reads.count("5100") == 1
    judo.registers["FF00"] = "44"
    await _hours(hass, freezer, 2)
    assert judo.reads.count("5100") == 1
    assert not entry.runtime_data.last_update_success


@pytest.mark.parametrize("code", sorted(SOFTENER_TYPES))
async def test_every_softener_is_read(
    hass: HomeAssistant, judo: FakeJudo, code: int
) -> None:
    """The softeners keep working, with their model name on the device."""
    judo.registers["FF00"] = f"{code:02X}"
    entry = make_entry(minor_version=2)
    await setup_entry(hass, entry)
    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.model == SOFTENER_TYPES[code]
    assert state(hass, entry, "sensor", "target_hardness").state == "15"
