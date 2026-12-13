"""Counters that feed statistics publish only plausible readings (J1, J2, C1, M1, M2)."""

import asyncio
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.judo.coordinator import LEDGER_SAVE_DELAY_S, day_store
from custom_components.judo.daily import DROP_CONFIRM_READS, DROP_CONFIRM_S
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import entity_registry as er

from .conftest import (
    SCAN,
    FakeCloud,
    FakeJudo,
    cloud_payload,
    entity_id,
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


def _restore(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    last: dict[str, tuple[str, Any, str | None]],
) -> None:
    """Restore data of counter sensors: key -> (state, native value, native unit)."""
    ent_reg = er.async_get(hass)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(
                    ent_reg.async_get_or_create(
                        "sensor", "judo", f"{entry.entry_id}_{key}", config_entry=entry
                    ).entity_id,
                    shown,
                ),
                {"native_value": value, "native_unit_of_measurement": unit},
            )
            for key, (shown, value, unit) in last.items()
        ],
    )


async def test_last_states_seed_the_counters_without_storage(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Lost counter storage: the sensors' last values guard the first reading (M2)."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    _restore(
        hass,
        entry,
        {
            "total_water": ("99.99", 99.99, "m³"),
            "soft_water": ("unknown", None, "m³"),
            "regeneration_count": ("499", 499, None),
        },
    )
    judo.registers["2900"] = le(0xFFFFFFF0)
    cloud.payload = cloud_payload(regenerations=500)
    await setup_entry(hass, entry)
    # Seeded and plausible: published at once.
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "regeneration_count").state == "500"
    # No usable last value: the first reading (here garbage) waits.
    assert state(hass, entry, "sensor", "soft_water").state == STATE_UNKNOWN


async def test_seed_uses_the_native_value_not_the_display_unit(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A user showing water in litres must not get a seed 1000 times too high (L1)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    _restore(
        hass,
        entry,
        {
            "total_water": ("99990.0", 99.99, "m³"),
            "soft_water": ("21133.7", 79.995, "m³"),
        },
    )
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    assert state(hass, entry, "sensor", "soft_water").state == "80.0"


@pytest.mark.parametrize(
    "last",
    [
        ("0.0", 0.0, "m³"),
        ("100.0", 100.0, "L"),
    ],
)
async def test_unusable_last_values_are_no_seed(
    hass: HomeAssistant, judo: FakeJudo, last: tuple[str, Any, str | None]
) -> None:
    """0 or a foreign native unit guards nothing."""
    entry = make_entry()
    entry.add_to_hass(hass)
    _restore(hass, entry, {"total_water": last})
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNKNOWN


async def test_implausible_first_reading_after_a_seed_is_held(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A seeded counter rejects a first reading far above its last value (M2)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    _restore(hass, entry, {"total_water": ("1.0", 1.0, "m³")})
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
    await hass.config_entries.async_unload(entry.entry_id)
    assert key in hass_storage  # flushed on unload
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_counters_are_saved_in_batches_and_on_unload(
    hass: HomeAssistant,
    judo: FakeJudo,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Not every cycle writes the file; unload writes the latest state (L2)."""
    entry = make_entry()
    key = f"judo.{entry.entry_id}.daily_baseline"
    await setup_counted(hass, entry, freezer)
    assert key not in hass_storage
    for _ in range(int(LEDGER_SAVE_DELAY_S // SCAN)):
        await next_cycle(hass, freezer)
    saved = hass_storage[key]["data"]["counters"]["total"]["at"]
    judo.registers["2800"] = le(100_020)
    await next_cycle(hass, freezer)
    assert hass_storage[key]["data"]["counters"]["total"]["at"] == saved
    await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[key]["data"]["last_l"] == 100_020


@pytest.mark.parametrize("from_button", [True, False])
async def test_a_refresh_outliving_the_entry_writes_nothing(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
    from_button: bool,
) -> None:
    """A cloud refresh still running at removal does not bring the file back (J3-5).

    The button's refresh is an entry task and is cancelled (V-4); one started
    otherwise finishes, but the removed entry's coordinator writes nothing.
    """
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    key = day_store(hass, entry.entry_id).key
    cloud.hold = asyncio.Event()
    requests = len(cloud.urls)
    if from_button:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "regeneration")},
            blocking=True,
        )
    else:
        refresh = hass.async_create_task(entry.runtime_data.async_refresh_cloud())
    for _ in range(100):
        await asyncio.sleep(0)
    assert len(cloud.urls) == requests + 1  # the refresh waits for the cloud
    await hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage
    cloud.payload = cloud_payload(regenerations=501)
    cloud.hold.set()
    if not from_button:
        await refresh
    freezer.tick(LEDGER_SAVE_DELAY_S + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert key not in hass_storage


@pytest.mark.parametrize("cloud_fails", [False, True])
async def test_a_cycle_does_not_lower_a_newer_regeneration_count(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
    cloud_fails: bool,
) -> None:
    """A cycle that waited for the cloud keeps the newest count (V-3, I02).

    A cloud refresh stores 501 while the cycle waits. An older cloud answer
    must not publish 500 again, even after a failed request and reload.
    """
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    coordinator = entry.runtime_data
    eid = entity_id(hass, entry, "sensor", "regeneration_count")
    seen: list[str] = []

    @callback
    def _record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == eid and event.data["new_state"] is not None:
            seen.append(event.data["new_state"].state)
            # The next successful request gets an older snapshot.
            cloud.payload = cloud_payload(regenerations=500)

    hass.bus.async_listen(EVENT_STATE_CHANGED, _record)
    cloud.hold = asyncio.Event()
    refresh = hass.async_create_task(coordinator.async_refresh_cloud())
    for _ in range(50):
        await asyncio.sleep(0)
    judo.reads.clear()
    cycle = hass.async_create_task(coordinator.async_refresh())
    for _ in range(200):
        await asyncio.sleep(0)
    assert judo.reads[-1] == "2900"  # the cycle waits for the cloud
    cloud.payload = cloud_payload(regenerations=501)
    # FakeCloud checks connectivity on arrival, before waiting on hold.
    # The refresh is already connected and the cycle is still queued.
    cloud.down = cloud_fails
    cloud.hold.set()
    cloud.hold = None
    await refresh
    await cycle
    assert seen[0] == "501"
    if cloud_fails:
        assert seen[-1] == STATE_UNAVAILABLE
        # Unload flushes the failed cycle's ledger before the next read.
        await hass.config_entries.async_unload(entry.entry_id)
        key = day_store(hass, entry.entry_id).key
        assert hass_storage[key]["data"]["counters"]["regenerations"]["value"] == 501
        cloud.down = False
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "regeneration_count").state == "501"
    assert "500" not in seen
