"""Counters that feed statistics publish only plausible readings (J1, J2, C1, M1, M2)."""

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.judo.coordinator import day_store
from custom_components.judo.daily import DROP_CONFIRM_READS, DROP_CONFIRM_S
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from .conftest import (
    SCAN,
    FakeCloud,
    FakeJudo,
    cloud_payload,
    le,
    make_entry,
    next_cycle,
    setup_counted,
    setup_entry,
    state,
)


async def test_first_reading_waits_for_a_second(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Without earlier state nothing is published from a single reading (M2)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "daily_water").state == STATE_UNKNOWN
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "soft_water").state == "80.0"
    assert state(hass, entry, "sensor", "daily_water").state == "0"


async def test_bad_reads_never_reach_the_water_counters(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A single 0 or garbage read keeps the last plausible value."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers["2800"] = le(0)
    judo.registers["2900"] = le(0xFFFFFFF0)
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


@pytest.mark.parametrize("bad", [0, 0xFFFFFFFF])
@pytest.mark.parametrize(
    ("register", "key", "value"),
    [("2800", "total_water", "100.0"), ("2900", "soft_water", "80.0")],
)
async def test_identical_bad_reads_are_never_published(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    bad: int,
    register: str,
    key: str,
    value: str,
) -> None:
    """The same failed read twice (or for hours) is not a restart (C1)."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers[register] = le(bad)
    for _ in range(2 * DROP_CONFIRM_READS + int(DROP_CONFIRM_S // SCAN)):
        await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", key).state == value
    assert state(hass, entry, "sensor", "daily_water").state == "0"


@pytest.mark.parametrize("bad", [0, 0xFFFF])
async def test_identical_bad_regeneration_reads_are_never_published(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    bad: int,
) -> None:
    """The cloud counter's failed reads (2-byte register) are ignored too (C1)."""
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "500"
    cloud.payload = cloud_payload(regenerations=bad)
    await next_cycle(hass, freezer)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "500"
    cloud.payload = cloud_payload(regenerations=501)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "501"


async def test_a_drop_is_published_only_when_stable_for_an_hour(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A genuine counter restart needs an hour and six consistent reads (C1)."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    judo.registers["2800"] = le(100_050)
    await next_cycle(hass, freezer)
    cycles = int(DROP_CONFIRM_S // SCAN)  # the series starts at the first low read
    for n in range(cycles):
        judo.registers["2800"] = le(3 + n)
        await next_cycle(hass, freezer)
        assert state(hass, entry, "sensor", "total_water").state == "100.05"
    judo.registers["2800"] = le(3 + cycles)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == f"{(3 + cycles) / 1000}"
    # The drop is not consumption: today's count keeps its 50 L.
    assert state(hass, entry, "sensor", "daily_water").state == "50"


async def test_plausibility_survives_a_restart(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """After a reload the first reading is still checked against the stored one."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    await hass.config_entries.async_unload(entry.entry_id)
    judo.registers["2800"] = le(0xFFFFFFF0)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_last_states_seed_the_counters_without_storage(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Lost counter storage: the sensors' last states guard the first reading (M2)."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ids = {
        key: ent_reg.async_get_or_create(
            "sensor", "judo", f"{entry.entry_id}_{key}", config_entry=entry
        ).entity_id
        for key in ("total_water", "soft_water", "regeneration_count")
    }
    mock_restore_cache(
        hass,
        [
            State(ids["total_water"], "99.99"),
            State(ids["soft_water"], "unknown"),
            State(ids["regeneration_count"], "499"),
        ],
    )
    judo.registers["2900"] = le(0xFFFFFFF0)
    cloud.payload = cloud_payload(regenerations=500)
    await setup_entry(hass, entry)
    # Seeded and plausible: published at once.
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "regeneration_count").state == "500"
    # No usable last state: the first reading (here garbage) waits.
    assert state(hass, entry, "sensor", "soft_water").state == STATE_UNKNOWN


async def test_implausible_first_reading_after_a_seed_is_held(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A seeded counter rejects a first reading far above its last state (M2)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    eid = (
        er.async_get(hass)
        .async_get_or_create(
            "sensor", "judo", f"{entry.entry_id}_total_water", config_entry=entry
        )
        .entity_id
    )
    mock_restore_cache(hass, [State(eid, "1.0")])
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "1.0"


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
    judo.registers["2800"] = le(0xFFFFFFF0)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_unreadable_store_starts_over(
    hass: HomeAssistant,
    judo: FakeJudo,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A broken storage file must not take the sensors down."""
    entry = make_entry()
    hass_storage[f"judo.{entry.entry_id}.daily_baseline"] = {"version": 99, "data": {}}
    await setup_counted(hass, entry, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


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


async def test_a_zero_last_state_is_no_seed(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A last state of 0 is what a failed read showed; it guards nothing."""
    entry = make_entry()
    entry.add_to_hass(hass)
    eid = (
        er.async_get(hass)
        .async_get_or_create(
            "sensor", "judo", f"{entry.entry_id}_total_water", config_entry=entry
        )
        .entity_id
    )
    mock_restore_cache(hass, [State(eid, "0.0")])
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNKNOWN
