"""Counters that feed statistics publish only plausible readings (J1, J2)."""

from freezegun.api import FrozenDateTimeFactory

from custom_components.judo.coordinator import day_store
from homeassistant.core import HomeAssistant

from .conftest import (
    FakeCloud,
    FakeJudo,
    cloud_payload,
    le,
    make_entry,
    next_cycle,
    setup_entry,
    state,
)


async def test_bad_reads_never_reach_the_water_counters(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A single 0 or garbage read keeps the last plausible value."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "soft_water").state == "80.0"

    judo.registers["2800"] = le(0)
    judo.registers["2900"] = le(0xFFFFFFFF)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "soft_water").state == "80.0"
    assert state(hass, entry, "sensor", "daily_water").state == "0"

    judo.registers["2800"] = le(100_010)
    judo.registers["2900"] = le(80_008)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.01"
    assert state(hass, entry, "sensor", "soft_water").state == "80.008"
    assert state(hass, entry, "sensor", "daily_water").state == "10"


async def test_confirmed_restart_is_published(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Two consecutive low reads mean the counter really restarted."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.registers["2800"] = le(100_050)
    await next_cycle(hass, freezer)
    judo.registers["2800"] = le(3)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.05"
    judo.registers["2800"] = le(5)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "0.005"
    assert state(hass, entry, "sensor", "daily_water").state == "50"


async def test_plausibility_survives_a_restart(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """After a reload the first reading is still checked against the stored one."""
    entry = make_entry()
    await setup_entry(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    judo.registers["2800"] = le(0xFFFFFFFF)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_upgrade_from_0_2_9_guards_the_first_reading(
    hass: HomeAssistant, judo: FakeJudo, hass_storage: dict
) -> None:
    """0.2.9 stored only the day meter; its last reading guards the total counter."""
    entry = make_entry()
    hass_storage[f"judo.{entry.entry_id}.daily_baseline"] = {
        "version": 1,
        "key": f"judo.{entry.entry_id}.daily_baseline",
        "data": {
            "date": "2000-01-01",
            "base_l": 99_000,
            "last_l": 100_000,
            "low": False,
            "since": None,
        },
    }
    judo.registers["2800"] = le(0xFFFFFFFF)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_unreadable_store_starts_over(
    hass: HomeAssistant, judo: FakeJudo, hass_storage: dict
) -> None:
    """A broken storage file must not take the sensors down."""
    entry = make_entry()
    hass_storage[f"judo.{entry.entry_id}.daily_baseline"] = {"version": 99, "data": {}}
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_regeneration_counter_is_checked(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The cloud's regeneration counter gets the same plausibility check."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "regeneration_count").state == "500"
    cloud.payload = cloud_payload(regenerations=0)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "500"
    cloud.payload = cloud_payload(regenerations=501)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "501"


async def test_removing_the_entry_removes_the_stored_counters(
    hass: HomeAssistant, judo: FakeJudo, hass_storage: dict
) -> None:
    """Nothing is left behind when the integration is removed."""
    entry = make_entry()
    await setup_entry(hass, entry)
    key = day_store(hass, entry.entry_id).key
    assert key in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
