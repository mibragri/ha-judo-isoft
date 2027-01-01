"""Tests for reading the unit."""

import asyncio
import re
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.const import CONF_MODEL, DOMAIN
from custom_components.judo.coordinator import (
    UNREACHABLE,
    async_get_api,
    async_move_throttle,
)
from custom_components.judo.models import OTHER_TYPES, SOFTENERS
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.update_coordinator import UpdateFailed

from .conftest import (
    DEVICE_NUMBER,
    HOST,
    SCAN,
    FakeCloud,
    FakeJudo,
    Reply,
    default_registers,
    entity_id,
    le,
    make_entry,
    next_cycle,
    setup_counted,
    setup_entry,
    state,
)
from .harness import AiohttpClientMocker, MockConfigEntry, async_fire_time_changed

CYCLES_PER_HOUR = 3600 // SCAN
EVERY_CYCLE = ["5600", "2800", "2900"]
EVERY_HOUR = ["FF00", "0600", *EVERY_CYCLE, "0100", "5100", "2300", "5700"]


async def cycles(hass: HomeAssistant, freezer: FrozenDateTimeFactory, n: int) -> None:
    """Let n scan intervals pass."""
    for _ in range(n):
        await next_cycle(hass, freezer)


def value(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> str:
    """The state of a sensor."""
    return state(hass, entry, "sensor", key).state


def connected(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """The state of Connected."""
    return state(hass, entry, "binary_sensor", "connectivity").state


def issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    """The repair issue about a wrong unit."""
    return ir.async_get(hass).async_get_issue(DOMAIN, f"wrong_unit_{entry.entry_id}")


# --- what is read when --------------------------------------------------------


async def test_settings_are_read_hourly(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """One request takes eleven seconds: only what changes is read every cycle."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert judo.reads == EVERY_HOUR
    judo.reads.clear()
    await cycles(hass, freezer, CYCLES_PER_HOUR - 1)
    assert judo.reads == EVERY_CYCLE * (CYCLES_PER_HOUR - 1)
    judo.reads.clear()
    judo.registers["5100"] = "0800"
    await next_cycle(hass, freezer)
    assert judo.reads == EVERY_HOUR
    assert value(hass, entry, "target_hardness") == "8"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_values_of_disabled_sensors_are_read_only_when_enabled(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Operating time every cycle, the contact hourly, the device's date once."""
    entry = make_entry()
    await setup_entry(hass, entry)
    await cycles(hass, freezer, CYCLES_PER_HOUR)
    assert judo.reads.count("2500") == CYCLES_PER_HOUR + 1
    assert judo.reads.count("5800") == 2
    assert judo.reads.count("0E00") == 1


@pytest.mark.parametrize(
    "code", [0x34, 0x38, 0x49, 0x4A, 0x5D, 0x6A], ids=lambda c: SOFTENERS[c].name
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_softwell_is_asked_for_its_registers_only(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, code: int
) -> None:
    """JUDO's list for it has nothing else; the total is asked for its sensor only."""
    judo.registers["FF00"] = f"{code:02X}"
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    assert set(judo.reads) == {
        *("FF00", "0600", "2800", "2900", "0100", "2500", "0E00")
    }
    assert value(hass, entry, "soft_water") == "80.0"


async def test_the_total_of_a_softwell_is_not_read_by_default(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A Softwell P answers it with 0 (issue 10): the sensor is off."""
    judo.registers["FF00"] = "34"
    entry = make_entry(data={CONF_MODEL: "Softwell P"})
    await setup_entry(hass, entry)
    assert "2800" not in judo.reads
    assert entry.runtime_data.unit.last_update_success


# --- one register fails -------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        Reply(data="FF0001"),
        Reply(data=""),
        Reply(status=500),
        Reply(status=400),
        Reply(exc=TimeoutError()),
    ],
)
@pytest.mark.parametrize("register", EVERY_CYCLE)
async def test_one_failed_read_changes_nothing(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    register: str,
    reply: Reply,
) -> None:
    """Every value stays, the others are read, the module is still connected."""
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    keys = ("salt_range", "total_water", "soft_water", "daily_water", "live_flow")
    before = {key: value(hass, entry, key) for key in keys}
    judo.reads.clear()
    judo.once[register] = [reply]
    await next_cycle(hass, freezer)
    assert {key: value(hass, entry, key) for key in keys} == before
    assert connected(hass, entry) == STATE_ON
    assert judo.reads == EVERY_CYCLE


async def test_a_value_is_shown_for_an_hour_without_a_new_one(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """After that it is unknown, and comes back with the next answer."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers |= {"5600": "FF0001", "2800": "FF0001"}
    await cycles(hass, freezer, CYCLES_PER_HOUR)
    assert value(hass, entry, "salt_range") == "120"
    assert value(hass, entry, "total_water") == "100.0"
    assert value(hass, entry, "daily_water") == "0"
    await next_cycle(hass, freezer)
    for key in ("salt_range", "salt_storage_mass", "total_water", "daily_water"):
        assert value(hass, entry, key) == STATE_UNKNOWN
    assert value(hass, entry, "soft_water") == "80.0"
    judo.registers |= {"5600": default_registers()["5600"], "2800": le(100_040)}
    await next_cycle(hass, freezer)
    assert value(hass, entry, "salt_range") == "120"
    assert value(hass, entry, "total_water") == "100.04"
    assert value(hass, entry, "daily_water") == "40"


async def test_a_setting_is_shown_for_an_hour_after_it_was_due(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """It is read hourly: two hours after the last answer it is unknown."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.registers["5700"] = "FF0001"
    await cycles(hass, freezer, 2 * CYCLES_PER_HOUR)
    assert value(hass, entry, "salt_warning_threshold") == "14"
    await next_cycle(hass, freezer)
    assert value(hass, entry, "salt_warning_threshold") == STATE_UNKNOWN


@pytest.mark.parametrize("answer", ["00000000", "FFFFFFFF"])
async def test_a_counter_that_reads_as_nothing_is_no_reading(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, answer: str
) -> None:
    """The old value must not look current for ever."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers |= {"2800": answer, "2900": answer}
    await cycles(hass, freezer, CYCLES_PER_HOUR)
    assert value(hass, entry, "total_water") == "100.0"
    await next_cycle(hass, freezer)
    for key in ("total_water", "soft_water", "daily_water"):
        assert value(hass, entry, key) == STATE_UNKNOWN


async def test_a_setting_that_fails_keeps_its_value_and_is_asked_again(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """One failed hourly read does not cost the value for an hour (R13)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    await cycles(hass, freezer, CYCLES_PER_HOUR - 1)
    judo.once["5100"] = judo.once["5700"] = [Reply(data="FF0001")]
    judo.registers |= {"5100": "0800", "5700": "0A"}
    await next_cycle(hass, freezer)
    assert value(hass, entry, "target_hardness") == "15"
    assert value(hass, entry, "salt_warning_threshold") == "10"
    await next_cycle(hass, freezer)
    assert value(hass, entry, "target_hardness") == "8"


@pytest.mark.parametrize(("status", "pause"), [(400, 24), (500, 1)])
async def test_a_register_the_unit_does_not_know_is_left_out(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    status: int,
    pause: int,
) -> None:
    """HTTP 400 is final for a day; other failures count after three in a row."""
    judo.status["5700"] = status
    entry = make_entry()
    await setup_entry(hass, entry)
    await cycles(hass, freezer, 4)
    asked = 1 if status == 400 else 3
    assert judo.reads.count("5700") == asked
    assert value(hass, entry, "salt_warning_threshold") == STATE_UNKNOWN
    assert value(hass, entry, "target_hardness") == "15"
    # Asked again after the pause: firmware updates add commands.
    await cycles(hass, freezer, pause * CYCLES_PER_HOUR - 5)
    assert judo.reads.count("5700") == asked
    del judo.status["5700"]
    await cycles(hass, freezer, 4)
    assert value(hass, entry, "salt_warning_threshold") == "14"


async def test_a_register_that_had_a_value_is_never_left_out(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The unit knows it, whatever it answers now."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.status["5600"] = 400
    judo.reads.clear()
    await cycles(hass, freezer, 5)
    assert judo.reads.count("5600") == 5


async def test_failures_count_only_when_something_was_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A module answering everything empty (rate limit) marks nothing (V-1)."""
    for register in EVERY_HOUR[2:]:
        judo.registers[register] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert judo.reads.count("FF00") == 1
    await cycles(hass, freezer, 4)
    assert connected(hass, entry) == STATE_ON
    assert value(hass, entry, "salt_warning_threshold") == STATE_UNKNOWN
    assert "salt_warning_days" in entry.runtime_data.unit.without_value
    judo.registers |= default_registers()
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_ON
    assert value(hass, entry, "salt_warning_threshold") == "14"


@pytest.mark.parametrize(
    ("unit", "raw", "shown"),
    [("00", "0F00", "15"), ("02", "1B00", "15"), ("04", "0B01", "15"), ("09", "1", "")],
)
async def test_hardness_follows_the_unit_set_on_the_device(
    hass: HomeAssistant, judo: FakeJudo, unit: str, raw: str, shown: str
) -> None:
    """Register 2300 tells the unit; the sensor stays in °dH."""
    judo.registers |= {"2300": unit, "5100": raw if shown else "0F00"}
    entry = make_entry()
    await setup_entry(hass, entry)
    assert value(hass, entry, "target_hardness") == (shown or STATE_UNKNOWN)


async def test_a_hardness_that_is_not_answered(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Its unit alone is no value."""
    judo.registers["5100"] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert connected(hass, entry) == STATE_ON
    assert value(hass, entry, "target_hardness") == STATE_UNKNOWN


async def test_the_total_is_read_for_the_daily_water(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Also when the user disabled its sensor."""
    entry = make_entry()
    await setup_entry(hass, entry)
    er.async_get(hass).async_update_entity(
        entity_id(hass, entry, "sensor", "total_water"),
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await next_cycle(hass, freezer)
    judo.registers["2800"] = le(100_025)
    await next_cycle(hass, freezer)
    assert value(hass, entry, "daily_water") == "25"


async def test_hardness_waits_for_the_unit(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A wrong number for some minutes would stay in the statistics.

    A unit that does not know 2300 works in °dH.
    """
    judo.registers["2300"] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    await next_cycle(hass, freezer)
    assert value(hass, entry, "target_hardness") == STATE_UNKNOWN
    assert entry.runtime_data.unit.without_value == ["hardness_unit"]
    await next_cycle(hass, freezer)
    assert value(hass, entry, "target_hardness") == "15"


# --- the module does not answer -----------------------------------------------


async def test_a_silent_module_is_left_alone(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Three requests without an answer are enough: each takes its full timeout."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.broken |= set(default_registers())
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["5600", "2800", "FF00"]
    assert connected(hass, entry) == STATE_OFF
    assert value(hass, entry, "total_water") == STATE_UNAVAILABLE
    # Until it answers the type is asked first, and nothing else.
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["FF00"] * 2
    judo.broken.clear()
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_ON
    assert value(hass, entry, "total_water") == "100.0"


@pytest.mark.parametrize("silent", [("5600", "2800"), ("2800", "2900")])
async def test_registers_without_an_answer_do_not_hide_the_others(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    silent: tuple[str, ...],
) -> None:
    """The module tells who it is: it is only about these registers."""
    judo.broken |= set(silent)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert value(hass, entry, "target_hardness") == "15"
    assert judo.reads.count("FF00") == 1  # it has just told that
    # After three cycles they are asked hourly only.
    for _ in range(5):
        assert connected(hass, entry) == STATE_ON
        await next_cycle(hass, freezer)
    assert [judo.reads.count(register) for register in silent] == [3, 3]


@pytest.mark.parametrize("answer", ["", "FF0001", "00000000"])
async def test_a_softwell_without_a_counter_reading_is_still_there(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, answer: str
) -> None:
    """The soft water is the only register of most of its cycles."""
    judo.registers["FF00"] = "34"
    entry = make_entry(data={"model": "Softwell P"})
    await setup_counted(hass, entry, freezer)
    judo.registers["2900"] = answer
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["2900", "FF00", "0600"]
    await cycles(hass, freezer, CYCLES_PER_HOUR - 1)
    assert connected(hass, entry) == STATE_ON
    assert value(hass, entry, "soft_water") == "80.0"
    await next_cycle(hass, freezer)
    assert value(hass, entry, "soft_water") == STATE_UNKNOWN
    judo.registers["2900"] = le(80_050)
    await next_cycle(hass, freezer)
    assert value(hass, entry, "soft_water") == "80.05"
    judo.broken |= set(default_registers())
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["2900", "FF00", "FF00"]
    assert connected(hass, entry) == STATE_OFF


async def test_a_cycle_without_a_register_to_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The unit does not know the only one: then it is asked who it is."""
    judo.registers["FF00"] = "34"
    judo.status["2900"] = 400
    entry = make_entry(data={"model": "Softwell P"})
    await setup_entry(hass, entry)
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["FF00", "0600"]
    assert connected(hass, entry) == STATE_ON
    judo.broken.add("FF00")
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_OFF


@pytest.mark.parametrize("register", ["FF00", "0600"])
async def test_one_failed_read_after_an_outage(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, register: str
) -> None:
    """Type and number are asked twice: everything else depends on them."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.broken |= set(default_registers())
    await next_cycle(hass, freezer)
    judo.broken.clear()
    judo.once[register] = [Reply(data="")]
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_ON


async def test_an_answer_in_between_is_contact(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Only requests in a row without an answer mean that the module is gone."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.broken |= {"5600", "2900"}
    judo.reads.clear()
    await cycles(hass, freezer, 2)
    assert judo.reads == EVERY_CYCLE * 2
    assert connected(hass, entry) == STATE_ON
    # So is an answer without a value.
    judo.broken = {"2800"}
    judo.registers["5600"] = ""
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == EVERY_CYCLE


async def test_a_module_that_falls_silent_during_a_cycle(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """What it told before counts; the next cycle finds out that it is gone."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers["5600"] = le(24_000, 2) + le(115, 2)
    judo.broken |= set(default_registers()) - {"5600"}
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["5600", "2800", "2900", "FF00"]
    assert value(hass, entry, "salt_range") == "115"
    judo.broken.add("5600")
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_OFF


async def test_a_module_that_is_silent_when_the_check_is_due(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A failed hourly check is no answer."""
    entry = make_entry()
    await setup_entry(hass, entry)
    await cycles(hass, freezer, CYCLES_PER_HOUR - 1)
    judo.broken |= set(default_registers())
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["FF00", "FF00", "5600", "2800", "FF00"]
    assert connected(hass, entry) == STATE_OFF
    error = entry.runtime_data.unit.last_exception
    assert isinstance(error, UNREACHABLE)


async def test_an_error_of_the_module_is_not_called_unreachable(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Home Assistant logs that only as information."""
    judo.status["FF00"] = 500
    entry = make_entry()
    await setup_entry(hass, entry)
    assert type(entry.runtime_data.unit.last_exception) is UpdateFailed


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
    # The cancelled refresh released the module: this does not wait for it.
    async with asyncio.timeout(1):
        assert await async_get_api(hass, entry.data).get_number() == int(DEVICE_NUMBER)


# --- credentials --------------------------------------------------------------


def _reauth_flows(hass: HomeAssistant) -> list[Any]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def test_a_single_rejection_is_no_reason_to_ask_the_user(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The module rejects valid credentials while it restarts; polling goes on."""
    entry = make_entry()
    await setup_entry(hass, entry)
    for register in EVERY_CYCLE:
        judo.once[register] = [Reply(status=401)]
        await next_cycle(hass, freezer)
        assert connected(hass, entry) == STATE_ON
        assert value(hass, entry, "salt_range") == "120"
    assert _reauth_flows(hass) == []


async def test_lasting_rejections_ask_for_the_password(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Two requests per cycle go on, and the dialog is withdrawn when it works."""
    judo.status["FF00"] = 401
    entry = make_entry()
    await setup_entry(hass, entry)
    assert _reauth_flows(hass) == []
    await next_cycle(hass, freezer)
    assert len(_reauth_flows(hass)) == 1
    await cycles(hass, freezer, 2)
    assert judo.reads == ["FF00"] * 2 * 4
    assert entry.state is ConfigEntryState.LOADED
    (flow,) = _reauth_flows(hass)
    assert flow["context"]["entry_id"] == entry.entry_id

    del judo.status["FF00"]
    await next_cycle(hass, freezer)
    assert _reauth_flows(hass) == []
    assert connected(hass, entry) == STATE_ON


async def test_rejections_count_in_a_row(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A good cycle in between starts over, and so does an outage."""
    entry = make_entry()
    await setup_entry(hass, entry)
    for between in (set(), set(default_registers())):
        for _ in range(3):
            judo.status = dict.fromkeys(default_registers(), 401)
            await next_cycle(hass, freezer)
            assert connected(hass, entry) == STATE_OFF
            judo.status = {}
            judo.broken = between
            await next_cycle(hass, freezer)
            judo.broken = set()
    assert _reauth_flows(hass) == []


async def test_a_changed_password_costs_few_requests(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Every further one would be another failed login."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.status = dict.fromkeys(default_registers(), 401)
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["5600", "2800", "FF00"]
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["FF00"] * 2


# --- is it still this unit ----------------------------------------------------


@pytest.mark.parametrize("code", [*(f"{code:02X}" for code in OTHER_TYPES), "99"])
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
    entry = make_entry(data={CONF_MODEL: known} if known else None)
    await setup_entry(hass, entry)
    await next_cycle(hass, freezer)
    assert set(judo.reads) == {"FF00"}
    assert connected(hass, entry) == STATE_OFF
    assert f"0x{code}" in caplog.text
    found = issue(hass, entry)
    assert found is not None
    assert found.translation_key == "unsupported_device"
    assert found.translation_placeholders is not None
    assert found.translation_placeholders["type"].startswith(f"0x{code}")


async def test_another_unit_at_the_address_is_refused(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Two units swapped their addresses: no value of the other one is shown."""
    judo.registers["FF00"] = "42"
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    own = dict(judo.registers)
    judo.registers |= {"0600": le(87654321), "2800": le(900_000)}
    # Found within the hour; the module was away before, if only for a moment.
    judo.broken |= {"5600", "2800"}
    await next_cycle(hass, freezer)
    judo.broken.clear()
    judo.reads.clear()
    await cycles(hass, freezer, 2)
    assert judo.reads == ["FF00", "0600"] * 2
    assert value(hass, entry, "total_water") == STATE_UNAVAILABLE
    found = issue(hass, entry)
    assert found is not None
    assert found.translation_key == "wrong_device"
    assert found.translation_placeholders == {"title": entry.title, "host": HOST}
    assert not found.is_fixable

    # Nor does it get a command.
    with pytest.raises(HomeAssistantError) as refused:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "leakage_close")},
            blocking=True,
        )
    assert refused.value.translation_key == "wrong_device"
    assert judo.writes == []

    judo.registers = own
    await next_cycle(hass, freezer)
    assert value(hass, entry, "total_water") == "100.0"
    assert issue(hass, entry) is None
    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "leakage_close")},
        blocking=True,
    )
    assert judo.writes == ["3C00"]


@pytest.mark.parametrize(
    ("registers", "error"),
    [({"FF00": "44"}, "unsupported_device"), ({"0600": le(1)}, "wrong_device")],
)
async def test_no_command_before_the_unit_is_known(
    hass: HomeAssistant, judo: FakeJudo, registers: dict[str, str], error: str
) -> None:
    """After a restart the address may belong to another unit: it is checked first.

    The press does not ask again what the first refresh is just asking.
    """
    judo.registers |= registers
    judo.hold["FF00"] = asyncio.Event()
    entry = make_entry(data={CONF_MODEL: "i-soft K SAFE+"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    press = hass.async_create_background_task(
        hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "leakage_close")},
            blocking=True,
        ),
        "press",
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert judo.reads == ["FF00"]
    judo.hold["FF00"].set()
    with pytest.raises(HomeAssistantError) as refused:
        await press
    assert refused.value.translation_key == error
    assert judo.writes == []


CLOSE = "3C00"
OPEN = "3D00"


@pytest.mark.parametrize("register", ["FF00", "0600"])
@pytest.mark.parametrize(
    "reply",
    [
        Reply(exc=TimeoutError()),
        Reply(data=""),
        Reply(data="FF0004"),
        Reply(status=401),
    ],
)
async def test_a_command_right_after_the_start(
    hass: HomeAssistant, judo: FakeJudo, register: str, reply: Reply
) -> None:
    """After a power cut Home Assistant may be up before the module answers well.

    The check gets as many attempts as the command itself.
    """
    judo.registers["FF00"] = "42"
    judo.broken |= set(default_registers())
    entry = make_entry(data={CONF_MODEL: "i-soft K SAFE+"})
    await setup_entry(hass, entry)
    judo.broken.clear()
    judo.reads.clear()
    judo.once[register] = [reply] * 2
    await entry.runtime_data.unit.async_act(CLOSE)
    assert judo.writes == [CLOSE]
    assert judo.reads.count(register) == 3


async def test_a_silent_module_gets_no_command_after_the_start(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The user is told that it does not answer, not that it may have obeyed."""
    judo.broken |= set(default_registers())
    entry = make_entry(data={CONF_MODEL: "i-soft K SAFE+"})
    await setup_entry(hass, entry)
    judo.reads.clear()
    with pytest.raises(HomeAssistantError) as failed:
        await entry.runtime_data.unit.async_act(CLOSE)
    assert failed.value.translation_key == "action_not_sent"
    assert judo.reads == ["FF00"] * 3
    assert judo.writes == []


OTHER_UNITS = [
    ({"FF00": "44"}, "unsupported_device"),
    ({"0600": le(87654321)}, "wrong_device"),
]


@pytest.mark.parametrize(("registers", "error"), OTHER_UNITS)
@pytest.mark.parametrize("before", ["an outage", "a jump of a counter", "an hour"])
async def test_no_command_to_another_unit(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    registers: dict[str, str],
    error: str,
    before: str,
) -> None:
    """The addresses came back swapped, and no cycle has noticed it yet."""
    judo.registers["FF00"] = "42"
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    if before == "an outage":
        judo.broken |= set(default_registers())
        await cycles(hass, freezer, 2)
        judo.broken.clear()
        judo.registers |= registers
    elif before == "a jump of a counter":
        judo.registers |= registers | {"2800": le(900_000)}
        await next_cycle(hass, freezer)
    else:
        judo.registers |= registers
        await cycles(hass, freezer, CYCLES_PER_HOUR)
        assert connected(hass, entry) == STATE_OFF
    with pytest.raises(HomeAssistantError) as refused:
        await entry.runtime_data.unit.async_act(OPEN)
    assert refused.value.translation_key == error
    assert judo.writes == []
    # The right unit answers again: the press finds out, not the next cycle.
    judo.registers |= {"FF00": "42", "0600": default_registers()["0600"]}
    await entry.runtime_data.unit.async_act(OPEN)
    assert judo.writes == [OPEN]
    # From then on it is trusted as before.
    judo.broken |= set(default_registers())
    await cycles(hass, freezer, 2)
    judo.reads.clear()
    await entry.runtime_data.unit.async_act(CLOSE)
    assert judo.reads == ["FF00"]
    assert judo.writes == [OPEN, CLOSE]


async def test_a_command_after_an_outage_is_sent_without_an_answer_to_the_check(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The last unit that answered was the right one: closing is more important.

    After another unit had answered it is not.
    """
    judo.registers["FF00"] = "42"
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.broken |= set(default_registers())
    await cycles(hass, freezer, 2)
    judo.reads.clear()
    await entry.runtime_data.unit.async_act(CLOSE)
    assert judo.reads == ["FF00"]
    assert judo.writes == [CLOSE]

    judo.broken.clear()
    judo.registers["0600"] = le(87654321)
    await next_cycle(hass, freezer)
    judo.broken |= set(default_registers())
    with pytest.raises(HomeAssistantError) as refused:
        await entry.runtime_data.unit.async_act(CLOSE)
    assert refused.value.translation_key == "action_not_sent"
    assert judo.writes == [CLOSE]


async def test_a_command_in_normal_operation_asks_nothing(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Also when the hourly check is due: the next cycle does it."""
    judo.registers["FF00"] = "42"
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.reads.clear()
    freezer.tick(7200)
    await entry.runtime_data.unit.async_act(CLOSE)
    assert judo.reads == []
    assert judo.writes == [CLOSE]


async def test_a_command_does_not_wait_for_the_hourly_check(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Up to then the unit was the right one: only the running request goes first."""
    judo.registers["FF00"] = "42"
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.urls.clear()
    judo.hold["FF00"] = asyncio.Event()
    freezer.tick(3600)
    async_fire_time_changed(hass)
    while not judo.urls:
        await asyncio.sleep(0)
    closing = hass.async_create_task(entry.runtime_data.unit.async_act(CLOSE))
    for _ in range(20):
        await asyncio.sleep(0)
    judo.hold["FF00"].set()
    await closing
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [url.name for url in judo.urls[:3]] == ["FF00", CLOSE, "0600"]


async def test_values_of_another_unit_are_forgotten(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """They were read before the swap was noticed."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    own = dict(judo.registers)
    judo.registers |= {
        "0600": le(87654321),
        "2800": le(900_000),
        "5600": le(3000, 2) + le(9, 2),
    }
    await cycles(hass, freezer, 2)
    assert issue(hass, entry) is not None
    judo.registers = own
    judo.once["5600"] = [Reply(data="FF0001")]
    await next_cycle(hass, freezer)
    assert value(hass, entry, "salt_range") == STATE_UNKNOWN
    await next_cycle(hass, freezer)
    assert value(hass, entry, "salt_range") == "120"


async def test_a_jump_is_not_believed_while_the_check_fails(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The other values go on; the counter waits for an answer to who it is."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers["2800"] = le(900_000)
    await next_cycle(hass, freezer)
    judo.once["0600"] = [Reply(data="")] * 2
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_ON
    assert value(hass, entry, "total_water") == "100.0"
    await next_cycle(hass, freezer)
    assert value(hass, entry, "total_water") == "900.0"


async def test_disabling_the_entry_takes_its_issue_along(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The unit at the address is nobody's concern then."""
    judo.registers["0600"] = le(87654321)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert issue(hass, entry) is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert issue(hass, entry) is None


async def test_a_register_that_answers_at_last_is_not_called_missing(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The diagnostics name what the unit has never answered."""
    judo.registers |= {"5600": "", "5700": ""}
    entry = make_entry()
    await setup_entry(hass, entry)
    unit = entry.runtime_data.unit
    assert unit.without_value == ["salt", "salt_warning_days"]
    judo.registers["5700"] = "0E"
    await next_cycle(hass, freezer)
    assert unit.without_value == ["salt"]
    await next_cycle(hass, freezer)  # left out from now on
    judo.registers["5600"] = default_registers()["5600"]
    await cycles(hass, freezer, CYCLES_PER_HOUR)
    assert unit.without_value == []


async def test_another_type_is_asked_for_everything(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Also for what the former one did not know."""
    judo.registers["FF00"] = "43"
    judo.status["5600"] = 400
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.registers["FF00"] = "42"
    del judo.status["5600"]
    await cycles(hass, freezer, CYCLES_PER_HOUR)
    assert value(hass, entry, "salt_range") == "120"


async def test_the_device_gets_its_model_without_a_version(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Nor are there new entities that would bring it along."""
    judo.registers |= {"FF00": "34", "0100": ""}
    entry = make_entry()
    await setup_entry(hass, entry)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.model == "Softwell P"


async def test_another_type_starts_over(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """What was read as another family is not shown as a value of this one."""
    judo.registers |= {"FF00": "58", "0100": "0C0001"}
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.unit.software_version == "1.0.12"
    judo.registers |= {"FF00": "42", "0100": ""}
    await cycles(hass, freezer, CYCLES_PER_HOUR)
    assert entry.runtime_data.unit.software_version is None
    assert value(hass, entry, "salt_range") == "120"
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.model == "i-soft K SAFE+"


async def test_a_counter_that_jumps_is_a_reason_to_check_the_unit(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Two units swapped their addresses between two cycles: nothing failed.

    Without the check the second reading would confirm the other meter, and the
    difference would stay in the statistics.
    """
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    await next_cycle(hass, freezer)
    own = dict(judo.registers)
    judo.registers |= {"0600": le(87654321), "2800": le(900_000)}
    await cycles(hass, freezer, 3)
    assert connected(hass, entry) == STATE_OFF
    judo.registers = own
    await next_cycle(hass, freezer)
    assert value(hass, entry, "total_water") == "100.0"
    # The same unit with a new counter is accepted as before.
    judo.registers["2800"] = le(900_000)
    await cycles(hass, freezer, 2)
    assert value(hass, entry, "total_water") == "900.0"


async def test_the_unit_is_checked_every_hour(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Without any failure in between a swap is found with the hourly check."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers["0600"] = le(87654321)
    await cycles(hass, freezer, CYCLES_PER_HOUR - 2)
    assert connected(hass, entry) == STATE_ON
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_OFF


@pytest.mark.parametrize("register", ["FF00", "0600"])
@pytest.mark.parametrize(
    "reply", [Reply(data="FF0001"), Reply(data="FFFFFFFF"), Reply(exc=TimeoutError())]
)
async def test_a_failed_hourly_check_is_repeated(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    register: str,
    reply: Reply,
) -> None:
    """It answered in the last cycle: the values are read all the same.

    One failed read is repeated at once, two in the next cycle.
    """
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    await cycles(hass, freezer, CYCLES_PER_HOUR - 2)
    judo.once[register] = [reply] * 2
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_ON
    assert judo.reads[-len(EVERY_HOUR[2:]) :] == EVERY_HOUR[2:]
    judo.reads.clear()
    await next_cycle(hass, freezer)
    assert judo.reads == ["FF00", "0600", *EVERY_CYCLE]


@pytest.mark.parametrize("answer", ["", "zz", "FF0003"])
async def test_nothing_is_read_before_the_type_is_known(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, answer: str
) -> None:
    """Without a type no softener command is sent; the values follow its answer."""
    judo.registers["FF00"] = answer
    entry = make_entry(data={CONF_MODEL: "i-soft K"})
    await setup_entry(hass, entry)
    await cycles(hass, freezer, 4)
    assert set(judo.reads) == {"FF00"}
    assert connected(hass, entry) == STATE_OFF
    judo.registers["FF00"] = "43"
    await next_cycle(hass, freezer)
    assert connected(hass, entry) == STATE_ON


@pytest.mark.parametrize("unique_id", ["judo-0", "judo-4294967295", None])
async def test_a_number_that_is_none_is_not_compared(
    hass: HomeAssistant, judo: FakeJudo, unique_id: str | None
) -> None:
    """Earlier versions set up a unit that told no number; it stays readable."""
    entry = make_entry(unique_id=unique_id)
    await setup_entry(hass, entry)
    assert connected(hass, entry) == STATE_ON
    assert "0600" not in judo.reads


@pytest.mark.parametrize("code", sorted(SOFTENERS), ids=lambda c: f"{c:02X}")
async def test_every_softener_is_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, code: int
) -> None:
    """Every known type is read, with its model name on the device and the entry."""
    judo.registers["FF00"] = f"{code:02X}00"  # an i-soft Pro answers two bytes
    if SOFTENERS[code].family.salt_mass_bytes == 4:
        judo.registers["5600"] = le(25000, 4) + le(120, 2)
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    assert connected(hass, entry) == STATE_ON
    assert entry.data[CONF_MODEL] == SOFTENERS[code].name
    assert value(hass, entry, "soft_water") == "80.0"
    assert value(hass, entry, "daily_water") == "0"
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.model == SOFTENERS[code].name
    assert device.name == f"JUDO {SOFTENERS[code].name}"


# --- one module, several clients ----------------------------------------------


def _data(host: str, password: str = "pw") -> dict[str, str]:  # noqa: S107
    return {CONF_HOST: host, CONF_USERNAME: "a", CONF_PASSWORD: password}


async def _runs_at_once(hass: HomeAssistant, api: Any) -> bool:
    """Whether a request starts without waiting for the rate limit."""
    task = hass.async_create_background_task(api.get_type(), "type")
    for _ in range(20):
        await asyncio.sleep(0)
    done = task.done()
    task.cancel()
    return done


@pytest.mark.parametrize(
    ("first", "second", "current", "shared"),
    [
        (HOST, HOST, None, True),
        (HOST, f"https://{HOST}", None, True),
        ("judo.local", "JUDO.local:80", None, True),
        (HOST, "192.0.2.99", None, False),
        # The module of an entry that gets another address, or its name.
        (HOST, "192.0.2.99", HOST, True),
        (HOST, "192.0.2.99", "192.0.2.98", False),
    ],
)
async def test_clients_of_one_module_share_the_rate_limit(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    first: str,
    second: str,
    current: str | None,
    shared: bool,
) -> None:
    """A config flow's client waits for the coordinator's last request (J7)."""
    aioclient_mock.get(re.compile("FF00"), json={"data": "43"})
    with patch("custom_components.judo.api.MIN_API_GAP", 11.0):
        api = async_get_api(hass, _data(first))
        other = async_get_api(
            hass, _data(second, "c"), None if current is None else _data(current)
        )
        assert await _runs_at_once(hass, api)
        assert await _runs_at_once(hass, other) is not shared


async def test_a_module_keeps_its_own_rate_limit(hass: HomeAssistant) -> None:
    """Also when the entry of another one is changed to its address by mistake."""
    one = async_get_api(hass, _data(HOST))
    two = async_get_api(hass, _data("192.0.2.99"))
    checked = async_get_api(hass, _data("192.0.2.99"), _data(HOST))
    assert checked.throttle is two.throttle is not one.throttle


async def test_the_reload_after_a_new_address_keeps_the_rate_limit(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The next client for the new address waits for the config flow's request."""
    aioclient_mock.get(re.compile("FF00"), json={"data": "43"})
    with patch("custom_components.judo.api.MIN_API_GAP", 11.0):
        async_get_api(hass, _data(HOST))
        flow = async_get_api(hass, _data("192.0.2.99"), _data(HOST))
        assert await _runs_at_once(hass, flow)
        async_move_throttle(hass, _data(HOST), _data("192.0.2.99"))
        assert not await _runs_at_once(hass, async_get_api(hass, _data("192.0.2.99")))


async def test_the_certificate_of_the_module_is_not_checked(
    hass: HomeAssistant,
) -> None:
    """It is self-signed; for plain HTTP the setting does not matter."""
    with patch("custom_components.judo.coordinator.async_get_clientsession") as session:
        async_get_api(hass, _data(f"https://{HOST}"))
        async_get_api(hass, _data(HOST))
    assert [call.kwargs for call in session.call_args_list] == [
        {"verify_ssl": False},
        {"verify_ssl": True},
    ]


async def test_time_between_cycles(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The next cycle starts five minutes after the last one."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.reads.clear()
    freezer.tick(SCAN - 5)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert judo.reads == []
    freezer.tick(5)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert judo.reads == EVERY_CYCLE
