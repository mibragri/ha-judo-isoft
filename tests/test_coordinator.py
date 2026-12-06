"""Tests for the data update coordinator."""

import asyncio
import re
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.judo.const import DOMAIN
from custom_components.judo.coordinator import async_get_api
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .conftest import (
    HOST,
    FakeCloud,
    FakeJudo,
    cloud_payload,
    default_registers,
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


@pytest.mark.parametrize("register", ["0100", "0E00", "5700", "5800", "2500"])
async def test_rejected_credentials_on_any_read_start_reauthentication(
    hass: HomeAssistant, judo: FakeJudo, register: str
) -> None:
    """Optional reads do not swallow an auth error."""
    judo.status[register] = 401
    entry = make_entry()
    await setup_entry(hass, entry)
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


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
