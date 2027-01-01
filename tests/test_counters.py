"""Counters that feed statistics publish only plausible readings (J1, J2, C1, M1, M2)."""

import asyncio
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.counters import SAVE_DELAY_S
from custom_components.judo.daily import DROP_CONFIRM_READS, DROP_CONFIRM_S
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNKNOWN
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
from .harness import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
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
    for _ in range(int(DROP_CONFIRM_S // SCAN)):
        await next_cycle(hass, freezer)
        assert state(hass, entry, "sensor", key).state == value
        assert state(hass, entry, "sensor", "daily_water").state == "0"
    for _ in range(2 * DROP_CONFIRM_READS):  # too old to be shown, not replaced
        await next_cycle(hass, freezer)
        assert state(hass, entry, "sensor", key).state == STATE_UNKNOWN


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


async def test_a_confirmed_jump_is_not_todays_water(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The meter follows it, the day goes on from there."""
    entry = make_entry()
    await setup_counted(hass, entry, freezer)
    for reading, total, today in (
        (100_050, "100.05", "50"),
        (900_000, "100.05", "50"),
        (900_010, "900.01", "50"),
        (900_030, "900.03", "70"),
    ):
        judo.registers["2800"] = le(reading)
        await next_cycle(hass, freezer)
        assert state(hass, entry, "sensor", "total_water").state == total
        assert state(hass, entry, "sensor", "daily_water").state == today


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


async def test_a_stored_counter_counts_more_than_the_last_state(
    hass: HomeAssistant, judo: FakeJudo, hass_storage: dict[str, Any]
) -> None:
    """The state may be older, for example after a crash."""
    entry = make_entry()
    entry.add_to_hass(hass)
    _restore(hass, entry, {"total_water": ("1.0", 1.0, "m³")})
    key = f"judo.{entry.entry_id}.daily_baseline"
    counters = {"total": {"value": 99_990, "at": 1791806000.0}}
    hass_storage[key] = {"version": 1, "key": key, "data": {"counters": counters}}
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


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
    hass: HomeAssistant, judo: FakeJudo, hass_storage: dict[str, Any]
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
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A broken storage file must not take the sensors down."""
    entry = make_entry()
    hass_storage[f"judo.{entry.entry_id}.daily_baseline"] = {"version": 99, "data": {}}
    await setup_counted(hass, entry, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_removing_the_entry_removes_the_stored_counters(
    hass: HomeAssistant, judo: FakeJudo, hass_storage: dict[str, Any]
) -> None:
    """Nothing is left behind when the integration is removed."""
    entry = make_entry()
    await setup_entry(hass, entry)
    key = f"judo.{entry.entry_id}.daily_baseline"
    await hass.config_entries.async_unload(entry.entry_id)
    assert key in hass_storage  # flushed on unload
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_counters_are_saved_in_batches_and_on_unload(
    hass: HomeAssistant,
    judo: FakeJudo,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Not every cycle writes the file; unload writes the latest state (L2)."""
    entry = make_entry()
    key = f"judo.{entry.entry_id}.daily_baseline"
    await setup_counted(hass, entry, freezer)
    assert key not in hass_storage
    for _ in range(int(SAVE_DELAY_S // SCAN)):
        await next_cycle(hass, freezer)
    saved = hass_storage[key]["data"]["counters"]["total"]["at"]
    judo.registers["2800"] = le(100_010)
    await next_cycle(hass, freezer)
    assert hass_storage[key]["data"]["counters"]["total"]["at"] == saved
    for _ in range(int(SAVE_DELAY_S // SCAN)):
        await next_cycle(hass, freezer)
    assert hass_storage[key]["data"]["last_l"] == 100_010
    judo.registers["2800"] = le(100_020)
    await next_cycle(hass, freezer)
    await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[key]["data"]["last_l"] == 100_020


async def test_a_refresh_outliving_the_entry_writes_nothing(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A cloud refresh still running at removal does not bring the file back (J3-5)."""
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    cloud.hold = asyncio.Event()
    requests = len(cloud.urls)
    refresh = hass.async_create_background_task(
        entry.runtime_data.cloud.async_refresh(), "refresh"
    )
    while len(cloud.urls) == requests:
        await asyncio.sleep(0)
    await hass.config_entries.async_remove(entry.entry_id)
    key = f"judo.{entry.entry_id}.daily_baseline"
    assert key not in hass_storage
    cloud.payload = cloud_payload(regenerations=501)
    cloud.hold.set()
    await refresh
    freezer.tick(SAVE_DELAY_S + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_an_older_cloud_answer_does_not_lower_the_count(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """501 stays, also after a failed request and a reload (V-3, I02)."""
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    seen: list[str] = []
    eid = entity_id(hass, entry, "sensor", "regeneration_count")

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == eid and event.data["new_state"] is not None:
            seen.append(event.data["new_state"].state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    cloud.payload = cloud_payload(regenerations=501)
    await next_cycle(hass, freezer)
    cloud.payload = cloud_payload(regenerations=500)
    await next_cycle(hass, freezer)
    cloud.down = True
    await next_cycle(hass, freezer)
    cloud.down = False
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "regeneration_count").state == "501"
    assert seen[0] == "501"
    assert "500" not in seen


async def test_a_new_unit_has_not_regenerated_yet(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """0 is shown once it is confirmed, and 1 after the first regeneration."""
    cloud.payload = cloud_payload(regenerations=0)
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "regeneration_count").state == STATE_UNKNOWN
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "0"
    await next_cycle(hass, freezer)
    cloud.payload = cloud_payload(regenerations=1)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "regeneration_count").state == "1"


@pytest.mark.parametrize(
    ("counters", "count"),
    [
        ({"soft": {"value": 79_990, "at": 1791806000.0}}, "0"),
        # Its first reading waits for a second one: until then there is no count.
        ({}, STATE_UNKNOWN),
    ],
)
async def test_an_update_moves_the_day_of_a_softwell_to_the_soft_water(
    hass: HomeAssistant,
    judo: FakeJudo,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    counters: dict[str, Any],
    count: str,
) -> None:
    """Today's count of the total counter does not continue with the other one."""
    judo.registers["FF00"] = "34"
    entry = make_entry()
    key = f"judo.{entry.entry_id}.daily_baseline"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "date": "2026-10-12",
            "base_l": 1_000,
            "last_l": 1_050,
            "since": None,
            "counters": counters,
        },
    }
    await setup_entry(hass, entry)
    daily = state(hass, entry, "sensor", "daily_water")
    assert daily.state == count
    if count == STATE_UNKNOWN:
        await next_cycle(hass, freezer)
        daily = state(hass, entry, "sensor", "daily_water")
        assert daily.state == "0"
        return
    assert daily.attributes["last_reset"] == "2026-10-12T05:00:00-07:00"
