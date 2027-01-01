"""Tests for the sensors."""

import asyncio
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.const import CONF_COMMISSIONING_DATE, DOMAIN
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_FRIENDLY_NAME,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import (
    FakeCloud,
    FakeJudo,
    cloud_payload,
    cloud_registers,
    default_registers,
    entity_id,
    le,
    make_entry,
    next_cycle,
    setup_counted,
    setup_entry,
    state,
)
from .harness import async_fire_time_changed

# key: (name, state, unit, device class, state class, diagnostic, enabled by default)
LOCAL: dict[str, tuple[Any, ...]] = {
    "target_hardness": (
        *("Target water hardness", "8", "°dH", None, "measurement"),
        *(True, True),
    ),
    "salt_storage_mass": (
        *("Salt remaining", "21.75", "kg", "weight", "measurement"),
        *(False, True),
    ),
    "salt_range": ("Salt range", "17", "d", "duration", "measurement", False, True),
    "salt_warning_threshold": (
        *("Salt warning threshold", "20", "d", "duration", None),
        *(True, True),
    ),
    "service_contact": (
        *("Service contact", "+49 7195 692517", None, None, None),
        *(True, False),
    ),
    "total_water": (
        *("Total water", "1057.516", "m³", "water", "total_increasing"),
        *(False, True),
    ),
    "soft_water": (
        *("Soft water", "56.366", "m³", "water", "total_increasing"),
        *(False, True),
    ),
    "operating_time": (
        *("Operating time", "117.504166666667", "d", "duration", None),
        *(True, False),
    ),
    "daily_water": (
        *("Daily water consumption", "0", "L", "water", "total"),
        *(False, True),
    ),
    "installation_date": (
        *("Installation date", "2023-11-14", None, "date", None),
        *(True, False),
    ),
}
CLOUD: dict[str, tuple[Any, ...]] = {
    "live_flow": (
        *("Live flow", "598", "L/h", "volume_flow_rate", "measurement"),
        *(False, True),
    ),
    "input_hardness": (
        *("Input water hardness", "20", "°dH", None, "measurement"),
        *(False, True),
    ),
    "regeneration_count": (
        *("Regenerations", "1127", None, None, "total_increasing"),
        *(True, True),
    ),
    "battery_backup": (
        *("Battery backup", "80", "%", "battery", "measurement"),
        *(True, True),
    ),
    "days_until_maintenance": (
        *("Days until maintenance", "354", "d", "duration", None),
        *(True, True),
    ),
    "status": ("Status", "vacation", None, "enum", None, False, True),
}
# JUDO's own examples, see test_registers.py.
DOCUMENTED = {
    "5100": "0800",
    "5600": "F6541100",
    "5700": "14",
    "5800": "2B343920373139352036393235313720",
    "2800": "EC221000",
    "2900": "2EDC0000",
    "2500": "060C7500",
}


def _sensors(hass: HomeAssistant, entry_id: str) -> dict[str, er.RegistryEntry]:
    """The registered sensors by key."""
    return {
        found.unique_id.removeprefix(f"{entry_id}_"): found
        for found in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if found.domain == "sensor"
    }


PRECISION = {
    "salt_storage_mass": 1,
    "total_water": 2,
    "soft_water": 2,
    "operating_time": 1,
}


async def test_every_sensor(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    entity_registry_enabled_by_default: None,
) -> None:
    """Name, value, unit, classes and category of each sensor."""
    judo.registers |= {"FF00": "42", **DOCUMENTED}
    cloud.payload = cloud_payload(
        flow=598, regenerations=1127, maintenance_hours=8508, valve=1, variant=3
    )
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    sensors = _sensors(hass, entry.entry_id)
    assert set(sensors) == set(LOCAL | CLOUD)
    for key, expected in (LOCAL | CLOUD).items():
        current = state(hass, entry, "sensor", key)
        attributes = current.attributes
        category = sensors[key].entity_category
        assert (
            attributes[ATTR_FRIENDLY_NAME].removeprefix("JUDO i-soft K SAFE+ "),
            current.state,
            attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            attributes.get(ATTR_DEVICE_CLASS),
            attributes.get("state_class"),
            category is not None and category.value == "diagnostic",
        ) == expected[:-1], key
    assert state(hass, entry, "sensor", "status").attributes["options"] == [
        *("normal", "regenerating", "vacation", "valve_locked", "leakage_alarm")
    ]
    for key, digits in PRECISION.items():
        options = sensors[key].options["sensor"]
        assert options["suggested_display_precision"] == digits, key
    reset = state(hass, entry, "sensor", "daily_water").attributes["last_reset"]
    assert reset == "2026-10-12T05:05:00-07:00"


async def test_defaults_of_a_new_installation(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """What is unreliable, private or rarely set is off."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    for key, found in _sensors(hass, entry.entry_id).items():
        enabled = (LOCAL | CLOUD)[key][-1]
        by = None if enabled else er.RegistryEntryDisabler.INTEGRATION
        assert found.disabled_by is by, key


SOFTWELL = {
    *("total_water", "soft_water", "operating_time", "daily_water"),
    "installation_date",
}
NO_BATTERY = set(CLOUD) - {"battery_backup"}


@pytest.mark.parametrize(
    ("code", "local", "of_the_cloud"),
    [
        ("42", set(LOCAL), set(CLOUD)),
        ("43", set(LOCAL), set(CLOUD)),
        ("58", set(LOCAL), {"regeneration_count", "battery_backup"}),
        ("6E", set(LOCAL), {"regeneration_count", "battery_backup"}),
        ("34", SOFTWELL, NO_BATTERY),
        ("49", SOFTWELL, NO_BATTERY),
    ],
)
async def test_a_unit_has_only_the_sensors_it_has_values_for(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    code: str,
    local: set[str],
    of_the_cloud: set[str],
) -> None:
    """Also after an update from a version that gave all to every unit."""
    judo.registers["FF00"] = code
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    for key in LOCAL | CLOUD:
        er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry
        )
    await setup_entry(hass, entry)
    assert set(_sensors(hass, entry.entry_id)) == local | of_the_cloud


async def test_total_water_of_a_softwell(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """New installations do not get a sensor that stays unknown (issue 10).

    Today's water is counted from the soft water, which a Softwell counts.
    """
    judo.registers |= {"FF00": "34", "2800": "00000000"}
    entry = make_entry(data={"model": "Softwell P"})
    await setup_counted(hass, entry, freezer)
    total = _sensors(hass, entry.entry_id)["total_water"]
    assert total.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    judo.registers["2900"] = le(80_120)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "soft_water").state == "80.12"
    assert state(hass, entry, "sensor", "daily_water").state == "120"


async def test_an_i_soft_pro(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    entity_registry_enabled_by_default: None,
) -> None:
    """Its answers have another layout; these were recorded from one."""
    judo.registers |= {
        "FF00": "5800",
        "0100": "110401",
        "0E00": "0D0507E9",
        "2500": "0E150209",
    }
    cloud.payload = cloud_payload(dt="0x58")
    cloud_registers(cloud.payload)["232"] = {"data": "640BB80BA0"}
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    assert state(hass, entry, "sensor", "installation_date").state == "2025-05-13"
    assert state(hass, entry, "sensor", "operating_time").state.startswith("521.8")
    assert state(hass, entry, "sensor", "battery_backup").state == "100"


async def test_sensors_without_data_are_unknown(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Before the first refresh every sensor is unknown, the cloud ones too."""
    judo.hold["5600"] = cloud.hold = asyncio.Event()
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for key in ("total_water", "daily_water", "live_flow", "regeneration_count"):
        assert state(hass, entry, "sensor", key).state == STATE_UNKNOWN
    judo.hold["5600"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "salt_range").state == "120"
    assert state(hass, entry, "sensor", "live_flow").state == "120"


async def test_operating_time_of_an_upgraded_installation(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The former text sensor stays enabled and now reports days."""
    entry = make_entry()
    entry.add_to_hass(hass)
    old = er.async_get(hass).async_get_or_create(
        "sensor", "judo", f"{entry.entry_id}_operating_time", config_entry=entry
    )
    await setup_entry(hass, entry)
    operating = hass.states.get(old.entity_id)
    assert operating is not None
    assert operating.attributes[ATTR_UNIT_OF_MEASUREMENT] == "d"
    assert float(operating.state) == pytest.approx((100 * 1440 + 3 * 60 + 5) / 1440)


async def test_the_users_date_replaces_the_one_of_the_unit(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """Both sensors are there without the module and count on without it."""
    entry = make_entry(
        options={CONF_COMMISSIONING_DATE: "2025-10-12"}, data={"model": "i-soft K"}
    )
    await setup_entry(hass, entry)
    assert "0E00" not in judo.reads
    judo.broken |= set(default_registers())
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "salt_range").state == STATE_UNAVAILABLE
    installed = state(hass, entry, "sensor", "installation_date")
    assert installed.state == "2025-10-12"
    assert installed.attributes[ATTR_DEVICE_CLASS] == "date"
    assert installed.attributes[ATTR_FRIENDLY_NAME].endswith("Installation date")
    days = state(hass, entry, "sensor", "days_in_service")
    assert days.state == "365"
    assert days.attributes[ATTR_DEVICE_CLASS] == "duration"
    assert days.attributes[ATTR_UNIT_OF_MEASUREMENT] == "d"
    assert days.attributes[ATTR_FRIENDLY_NAME].endswith("Days in service")
    freezer.move_to("2026-10-13 07:00:00+00:00")  # midnight of the time zone
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, entry, "sensor", "days_in_service").state == "366"
    installation_date = er.async_get(hass).async_get(installed.entity_id)
    assert installation_date is not None
    assert installation_date.disabled_by is None
    assert entity_id(hass, entry, "sensor", "days_in_service")
