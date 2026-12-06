"""Tests for the sensors."""

import asyncio

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.const import CONF_COMMISSIONING_DATE
from homeassistant.components.sensor import ATTR_OPTIONS, SensorDeviceClass
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import (
    FakeCloud,
    FakeJudo,
    cloud_payload,
    entity_id,
    make_entry,
    setup_entry,
    state,
)


async def test_status_is_an_enum_with_translated_states(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The status sensor reports one of its options (J13)."""
    cloud.payload = cloud_payload(mode=3)
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    status = state(hass, entry, "sensor", "status")
    assert status.state == "leakage_protection"
    assert status.attributes[ATTR_OPTIONS] == [
        "normal",
        "regenerating",
        "valve_locked",
        "leakage_protection",
    ]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_installation_date_is_the_local_date(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The device timestamp is shown as a date in Home Assistant's time zone (J14)."""
    await hass.config.async_set_time_zone("America/Los_Angeles")
    judo.registers["0E00"] = f"{1700017200:08X}"  # 2023-11-15 03:00 UTC
    entry = make_entry()
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "installation_date").state == "2023-11-14"


async def test_entity_defaults_for_new_installations(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Unreliable device values are disabled, diagnostics are categorised."""
    entry = make_entry()
    await setup_entry(hass, entry)
    ent_reg = er.async_get(hass)
    for key in ("operating_time", "installation_date"):
        registered = ent_reg.async_get(entity_id(hass, entry, "sensor", key))
        assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    for platform, key in (
        ("binary_sensor", "connectivity"),
        ("sensor", "target_hardness"),
        ("sensor", "operating_time"),
    ):
        registered = ent_reg.async_get(entity_id(hass, entry, platform, key))
        assert registered.entity_category is EntityCategory.DIAGNOSTIC
    salt = state(hass, entry, "sensor", "salt_range")
    assert salt.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.DURATION
    assert salt.state == "120"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_operating_time_is_a_duration(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Days, hours and minutes become one duration, shown in days."""
    entry = make_entry()
    await setup_entry(hass, entry)
    operating = state(hass, entry, "sensor", "operating_time")
    assert operating.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTime.DAYS
    assert float(operating.state) == pytest.approx((100 * 1440 + 3 * 60 + 5) / 1440)


async def test_commissioning_date_adds_days_in_service(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """With the user's date the installation date is enabled and days are counted."""
    freezer.move_to("2026-10-12 12:00:00+00:00")
    entry = make_entry(options={CONF_COMMISSIONING_DATE: "2025-10-12"})
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "installation_date").state == "2025-10-12"
    assert state(hass, entry, "sensor", "days_in_service").state == "365"


async def test_sensors_without_data_are_unknown(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Before the first refresh every sensor is unknown, the cloud ones too."""
    judo.hold["5100"] = asyncio.Event()
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for key in ("total_water", "daily_water", "live_flow"):
        assert state(hass, entry, "sensor", key).state == STATE_UNKNOWN
    judo.hold["5100"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "salt_range").state == "120"


async def test_missing_optional_registers(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Salt warning and service contact are optional on some models."""
    judo.registers["5700"] = ""
    judo.status["5800"] = 500
    entry = make_entry()
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "salt_warning_threshold").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "service_contact").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "salt_range").state == "120"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_no_installation_date_at_all(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Without the user's date and an empty device date the sensor is unknown."""
    judo.registers["0E00"] = ""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "installation_date").state == STATE_UNKNOWN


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
    assert operating.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTime.DAYS
    assert float(operating.state) == pytest.approx((100 * 1440 + 3 * 60 + 5) / 1440)


async def test_status_without_mode_data_is_unknown(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """No all-clear while nothing about the valve is known (J3-6)."""
    payload = cloud_payload()
    for index in ("791", "792"):
        del payload["data"][0]["data"][0]["data"][index]
    cloud.payload = payload
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "status").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "live_flow").state == "120"
