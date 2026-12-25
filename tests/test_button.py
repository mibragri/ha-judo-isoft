"""Tests for the action buttons."""

import asyncio

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.judo.const import CONF_MODEL, DOMAIN, SOFTENER_TYPES
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import (
    FakeCloud,
    FakeJudo,
    cloud_payload,
    default_registers,
    entity_id,
    make_entry,
    next_cycle,
    setup_counted,
    setup_entry,
    state,
)

WITH_VALVE = "42"  # i-soft K SAFE+
WITHOUT_VALVE = "43"  # i-soft K: 3C00 only sets the leakage alarm


def _leakage_buttons(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Keys of the leakage buttons that are registered and can be pressed."""
    ent_reg = er.async_get(hass)
    keys = set()
    for key in ("leakage_close", "leakage_open"):
        eid = ent_reg.async_get_entity_id(
            BUTTON_DOMAIN, DOMAIN, f"{entry.entry_id}_{key}"
        )
        if eid is not None:
            assert hass.states.get(eid) is not None
            keys.add(key)
    return keys


async def _regenerate(
    hass: HomeAssistant, entry: MockConfigEntry, *, wait: bool = True
) -> None:
    """Press the regeneration button; wait for its cloud refresh unless told not to."""
    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "regeneration")},
        blocking=True,
    )
    if wait:
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    ("key", "register"),
    [
        ("regeneration", "350000"),
        ("leakage_close", "3C00"),
        ("leakage_open", "3D00"),
    ],
)
async def test_press_writes_the_register(
    hass: HomeAssistant, judo: FakeJudo, key: str, register: str
) -> None:
    """Each button writes its register once."""
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry()
    await setup_entry(hass, entry)
    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id(hass, entry, "button", key)},
        blocking=True,
    )
    assert judo.writes == [register]


@pytest.mark.parametrize(
    ("key", "register"),
    [
        ("regeneration", "350000"),
        ("leakage_close", "3C00"),
        ("leakage_open", "3D00"),
    ],
)
async def test_failed_press_raises(
    hass: HomeAssistant, judo: FakeJudo, key: str, register: str
) -> None:
    """A failed write is reported to the user, not swallowed (J5)."""
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.status[register] = 500
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id(hass, entry, "button", key)},
            blocking=True,
        )
    assert err.value.translation_key == "write_failed"


async def test_actions_work_after_a_failed_refresh(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A leak automation must reach the valve even when the last refresh failed (I1)."""
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.broken.add("2800")
    await next_cycle(hass, freezer)
    assert hass.states.get(entity_id(hass, entry, "sensor", "total_water")).state == (
        STATE_UNAVAILABLE
    )
    button = entity_id(hass, entry, "button", "leakage_close")
    switch = entity_id(hass, entry, "switch", "vacation_mode")
    assert hass.states.get(button).state != STATE_UNAVAILABLE
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: button}, blocking=True
    )
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: switch}, blocking=True
    )
    assert judo.writes == ["3C00", "4100"]


async def test_regeneration_without_cloud_reads_nothing(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """No local register shows a started regeneration: no refresh (J3-8)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    reads = len(judo.reads)
    await _regenerate(hass, entry)
    assert judo.writes == ["350000"]
    assert len(judo.reads) == reads


async def test_regeneration_refreshes_only_the_cloud(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The cloud shows the regeneration; the module is not read again (J3-8)."""
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    reads = len(judo.reads)
    cloud.payload = cloud_payload(regenerating=True, regenerations=501)
    await _regenerate(hass, entry)
    assert len(judo.reads) == reads
    assert state(hass, entry, "sensor", "status").state == "regenerating"
    assert state(hass, entry, "sensor", "regeneration_count").state == "501"
    assert state(hass, entry, "sensor", "total_water").state == "100.0"


async def test_regeneration_keeps_a_failed_cycle_failed(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The cloud refresh does not make stale local values look fresh (J3-8)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    judo.broken.add("2800")
    await next_cycle(hass, freezer)
    cloud.payload = cloud_payload(regenerating=True)
    await _regenerate(hass, entry)
    assert state(hass, entry, "binary_sensor", "connectivity").state == STATE_OFF
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNAVAILABLE


async def test_regeneration_with_the_cloud_down_changes_nothing(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """A failed cloud refresh leaves the shown values alone (J3-8)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    cloud.down = True
    await _regenerate(hass, entry)
    assert state(hass, entry, "sensor", "status").state == "normal"


async def test_regeneration_before_any_values(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Without a first cycle there is nothing to add the cloud values to."""
    judo.broken |= set(default_registers())
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    await _regenerate(hass, entry)
    assert judo.writes == ["350000"]
    assert entry.runtime_data.data is None


async def test_other_actions_do_not_wait_for_the_cloud(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The cloud refresh after a press runs in the background (V-4).

    Presses of this platform go one at a time; a leak automation closing the
    valve must not wait for myjudo.eu.
    """
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    cloud.hold = asyncio.Event()
    requests = len(cloud.urls)
    async with asyncio.timeout(1):
        await _regenerate(hass, entry, wait=False)
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id(hass, entry, "button", "leakage_close")},
            blocking=True,
        )
    assert judo.writes == ["350000", "3C00"]
    assert len(cloud.urls) == requests + 1  # the refresh still waits
    cloud.hold.set()
    await hass.async_block_till_done(wait_background_tasks=True)


# From JUDO's command list: 3C closes the valve on these types. On the other
# i-soft models it only sets the leakage alarm, and the Softwell does not know it.
VALVE_TYPES = {
    *(0x33, 0x57, 0x42, 0x67, 0x49),  # i-soft SAFE+, i-soft K SAFE+
    *(0x4B, 0x4C, 0x58, 0x69, 0x6E),  # i-soft Pro
    *(0x4E, 0x51, 0x56),  # not in the list, named SAFE
}
BOTH = {"leakage_close", "leakage_open"}


@pytest.mark.parametrize("code", sorted(SOFTENER_TYPES))
async def test_leakage_buttons_only_with_a_valve(
    hass: HomeAssistant, judo: FakeJudo, code: int
) -> None:
    """A press that only sets an alarm must not look like a closed valve."""
    judo.registers["FF00"] = f"{code:02X}"
    entry = make_entry()
    await setup_entry(hass, entry)
    assert _leakage_buttons(hass, entry) == (BOTH if code in VALVE_TYPES else set())
    assert entity_id(hass, entry, "button", "regeneration")


async def test_leakage_buttons_are_there_before_the_module_answers(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """After a restart a leak automation reaches the valve at once."""
    judo.broken |= set(default_registers())
    entry = make_entry(data={CONF_MODEL: "i-soft K SAFE+"})
    await setup_entry(hass, entry)
    assert _leakage_buttons(hass, entry) == BOTH


async def test_leakage_buttons_of_an_earlier_version_are_removed(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Up to 0.3.3 every unit had them."""
    entry = make_entry(data={CONF_MODEL: "i-soft K"})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    for key in BOTH:
        ent_reg.async_get_or_create(
            BUTTON_DOMAIN, DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry
        )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _leakage_buttons(hass, entry) == set()


async def test_leakage_buttons_stay_while_the_type_is_not_read(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Nothing is removed on the word of a stored name; the unit decides."""
    judo.broken |= set(default_registers())
    entry = make_entry(data={CONF_MODEL: "Unknown (0x69)"})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_or_create(
        BUTTON_DOMAIN, DOMAIN, f"{entry.entry_id}_leakage_close", config_entry=entry
    ).entity_id
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ent_reg.async_get(eid) is not None


async def test_leakage_buttons_come_although_the_cycle_fails(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The type is enough, also when another register keeps failing."""
    judo.registers["FF00"] = WITH_VALVE
    judo.broken |= {"FF00", "2800"}
    entry = make_entry()
    await setup_entry(hass, entry)
    assert _leakage_buttons(hass, entry) == set()
    judo.broken = {"2800"}
    await next_cycle(hass, freezer)
    assert not entry.runtime_data.last_update_success
    assert _leakage_buttons(hass, entry) == BOTH


async def test_the_unit_corrects_the_stored_model(
    hass: HomeAssistant,
    judo: FakeJudo,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """0.3.2 stored "Unknown (0x69)" for a Pro XL; it has a valve and a name now."""
    judo.registers["FF00"] = "69"
    entry = make_entry(data={CONF_MODEL: "Unknown (0x69)"})
    await setup_entry(hass, entry)
    assert _leakage_buttons(hass, entry) == BOTH
    assert entry.data[CONF_MODEL] == "i-soft Pro XL 140"
    assert entry.runtime_data.model == "i-soft Pro XL 140"
    await next_cycle(hass, freezer)  # added once, not in every cycle
    assert _leakage_buttons(hass, entry) == BOTH
    assert "unique IDs" not in caplog.text
