"""Tests for the action buttons."""

import asyncio

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.cloud_coordinator import FOLLOW_UP_S
from custom_components.judo.const import CONF_MODEL, DOMAIN
from custom_components.judo.models import SOFTENERS, SOFTWELL
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import (
    FakeCloud,
    FakeJudo,
    Reply,
    cloud_payload,
    default_registers,
    entity_id,
    make_entry,
    next_cycle,
    setup_entry,
    state,
)
from .harness import MockConfigEntry, async_fire_time_changed

WITH_VALVE = "42"  # i-soft K SAFE+
WITHOUT_VALVE = "43"  # i-soft K: 3C00 only sets the leakage alarm


def _buttons(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Keys of the buttons that are registered and can be pressed."""
    ent_reg = er.async_get(hass)
    keys = set()
    for key in ("regeneration", "leakage_close", "leakage_open", "vacation_start"):
        eid = ent_reg.async_get_entity_id(
            BUTTON_DOMAIN, DOMAIN, f"{entry.entry_id}_{key}"
        )
        if eid is not None:
            assert hass.states.get(eid) is not None
            keys.add(key)
    return keys


ACTIONS = [
    ("regeneration", "350000"),
    ("leakage_close", "3C00"),
    ("leakage_open", "3D00"),
    ("vacation_start", "4100"),
]


async def press(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> None:
    """Press a button and wait for the answer of the module."""
    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id(hass, entry, "button", key)},
        blocking=True,
    )


@pytest.mark.parametrize(("key", "command"), ACTIONS)
async def test_press_sends_the_command(
    hass: HomeAssistant, judo: FakeJudo, key: str, command: str
) -> None:
    """Each button sends its command once and reads nothing."""
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.reads.clear()
    await press(hass, entry, key)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert judo.writes == [command]
    assert judo.reads == []


@pytest.mark.parametrize(("key", "command"), ACTIONS)
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (Reply(data="FF0004"), "action_failed"),
        (Reply(status=400), "action_failed"),
        (Reply(status=401), "invalid_auth"),
        # It may have been carried out all the same.
        (Reply(status=500), "action_unconfirmed"),
        (Reply(status=429), "action_unconfirmed"),
        (Reply(exc=TimeoutError()), "action_unconfirmed"),
    ],
)
async def test_failed_press_raises(
    hass: HomeAssistant,
    judo: FakeJudo,
    key: str,
    command: str,
    reply: Reply,
    error: str,
) -> None:
    """A failure is reported to the user, not swallowed (J5)."""
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.once[command] = [reply] * 3
    with pytest.raises(HomeAssistantError) as raised:
        await press(hass, entry, key)
    assert raised.value.translation_key == error


async def test_actions_work_after_a_failed_refresh(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """A leak automation must reach the valve even when the last refresh failed (I1)."""
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.broken |= set(default_registers())
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == STATE_UNAVAILABLE
    assert state(hass, entry, "button", "leakage_close").state != STATE_UNAVAILABLE
    await press(hass, entry, "leakage_close")
    assert judo.writes == ["3C00"]


@pytest.mark.parametrize("code", ["49", "43"])
async def test_a_button_of_a_wrong_stored_type_sends_nothing(
    hass: HomeAssistant, judo: FakeJudo, code: str
) -> None:
    """0.3.4 took type 0x49 for an i-soft K SAFE+: it is an OptiLine Z, no valve.

    Its valve buttons are there until the unit has told its type.
    """
    judo.registers["FF00"] = code
    judo.hold["FF00"] = asyncio.Event()
    entry = make_entry(data={CONF_MODEL: "i-soft K SAFE+"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    pressing = hass.async_create_background_task(
        press(hass, entry, "leakage_close"), "press"
    )
    for _ in range(20):
        await asyncio.sleep(0)
    judo.hold.pop("FF00").set()
    with pytest.raises(HomeAssistantError) as refused:
        await pressing
    assert refused.value.translation_key == "unsupported_command"
    assert judo.writes == []


async def test_a_second_regeneration_is_refused_while_the_first_waits(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Two presses in a row would regenerate twice; afterwards it works again."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.hold["350000"] = asyncio.Event()
    first = hass.async_create_task(press(hass, entry, "regeneration"))
    while not judo.writes:
        await asyncio.sleep(0)
    with pytest.raises(HomeAssistantError) as raised:
        await press(hass, entry, "regeneration")
    assert raised.value.translation_key == "action_pending"
    judo.hold["350000"].set()
    await first
    assert judo.writes == ["350000"]
    await press(hass, entry, "regeneration")
    assert judo.writes == ["350000"] * 2


async def test_closing_the_valve_waits_for_no_other_button(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """A regeneration that hangs must not keep a leak automation from the valve.

    The client sends one request at a time, the valve first; here the second
    press must at least reach it. myjudo.eu is asked in the background (V-4).
    """
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    cloud.hold = asyncio.Event()
    judo.hold["350000"] = asyncio.Event()
    presses = [
        hass.async_create_task(press(hass, entry, key))
        for key in ("regeneration", "leakage_close", "leakage_close")
    ]
    for _ in range(100):
        await asyncio.sleep(0)
    judo.hold["350000"].set()
    async with asyncio.timeout(1):
        await asyncio.gather(*presses)
    assert judo.writes == ["350000", "3C00", "3C00"]
    cloud.hold.set()
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("key", [key for key, _ in ACTIONS])
@pytest.mark.parametrize("fails", [False, True])
async def test_the_cloud_shows_the_result_of_every_action(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    key: str,
    fails: bool,
) -> None:
    """No local register does: it is asked at once and again a minute later.

    Also after a failure, because the command may have arrived.
    """
    judo.registers["FF00"] = WITH_VALVE
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "status").state == "normal"
    requests = len(cloud.urls)
    judo.reads.clear()
    if fails:
        judo.status |= {command: 500 for _, command in ACTIONS}
        with pytest.raises(HomeAssistantError):
            await press(hass, entry, key)
    else:
        await press(hass, entry, key)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(cloud.urls) == requests + 1
    cloud.payload = cloud_payload(valve=0x80)
    freezer.tick(FOLLOW_UP_S)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(cloud.urls) == requests + 2
    assert state(hass, entry, "sensor", "status").state == "valve_locked"
    assert judo.reads == []


# From JUDO's command lists: 3C closes the valve on these types. On the other
# i-soft models it only sets the leakage alarm, and the Softwell does not know it.
VALVE_TYPES = {
    *(0x33, 0x57, 0x42, 0x67),  # i-soft SAFE+, i-soft K SAFE+
    *(0x4B, 0x4C, 0x58, 0x69, 0x6E),  # i-soft Pro
    *(0x4E, 0x51, 0x56),  # not in the list, named SAFE
}
# The i-soft Pro wants flags and a duration with the command, the XL has none.
VACATION_TYPES = VALVE_TYPES - {0x4B, 0x4C, 0x58, 0x69, 0x6E}
REGENERATION = {"regeneration"}
LEAKAGE = {"leakage_close", "leakage_open"}
VACATION = {"vacation_start"}
EVERY = REGENERATION | LEAKAGE | VACATION


@pytest.mark.parametrize("code", sorted(SOFTENERS))
async def test_a_unit_has_only_the_buttons_it_knows(
    hass: HomeAssistant, judo: FakeJudo, code: int
) -> None:
    """A press that does not do what it says must not look like a success."""
    judo.registers["FF00"] = f"{code:02X}"
    entry = make_entry()
    await setup_entry(hass, entry)
    # The Softwell list has a row for the regeneration, but no command in it.
    expected = set() if SOFTENERS[code].family == SOFTWELL else set(REGENERATION)
    if code in VALVE_TYPES:
        expected |= LEAKAGE
    if code in VACATION_TYPES:
        expected |= VACATION
    assert _buttons(hass, entry) == expected


async def test_buttons_are_there_before_the_module_answers(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """After a restart a leak automation reaches the valve at once."""
    judo.broken |= set(default_registers())
    entry = make_entry(data={CONF_MODEL: "i-soft K SAFE+"})
    await setup_entry(hass, entry)
    assert _buttons(hass, entry) == EVERY


async def test_leakage_buttons_of_an_earlier_version_are_removed(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Up to 0.3.3 every unit had them."""
    entry = make_entry(data={CONF_MODEL: "i-soft K"})
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    for key in LEAKAGE:
        ent_reg.async_get_or_create(
            BUTTON_DOMAIN, DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry
        )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _buttons(hass, entry) == REGENERATION


async def test_buttons_stay_while_the_type_is_not_read(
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


async def test_buttons_come_although_nothing_else_is_read(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The type is enough, also when the other registers keep failing."""
    judo.registers["FF00"] = WITH_VALVE
    judo.broken |= set(default_registers())
    entry = make_entry()
    await setup_entry(hass, entry)
    assert _buttons(hass, entry) == set()
    judo.broken -= {"FF00", "0600"}
    await next_cycle(hass, freezer)
    assert _buttons(hass, entry) == EVERY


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
    assert _buttons(hass, entry) == REGENERATION | LEAKAGE
    assert entry.data[CONF_MODEL] == "i-soft Pro XL 140"
    assert entry.runtime_data.unit.model == SOFTENERS[0x69]
    await next_cycle(hass, freezer)  # added once, not in every cycle
    assert _buttons(hass, entry) == REGENERATION | LEAKAGE
    assert "unique IDs" not in caplog.text


async def test_buttons_follow_the_type(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The type of the same unit is corrected; it is asked after every failed cycle.

    Every cycle fails, so nothing but the changed type reports to the buttons.
    """
    judo.registers["FF00"] = WITH_VALVE
    judo.broken |= set(default_registers()) - {"FF00", "0600"}
    entry = make_entry()
    await setup_entry(hass, entry)
    for code, expected in ((WITHOUT_VALVE, REGENERATION), (WITH_VALVE, EVERY)):
        judo.registers["FF00"] = code
        await next_cycle(hass, freezer)
        assert _buttons(hass, entry) == expected


@pytest.mark.parametrize("code", [WITH_VALVE, WITHOUT_VALVE])
async def test_the_vacation_switch_is_removed(
    hass: HomeAssistant, judo: FakeJudo, code: str
) -> None:
    """Up to 0.3.4 a switch: no unit has a command for its off (issue #9)."""
    judo.registers["FF00"] = code
    entry = make_entry()
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    eid = ent_reg.async_get_or_create(
        "switch", DOMAIN, f"{entry.entry_id}_vacation_mode", config_entry=entry
    ).entity_id
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ent_reg.async_get(eid) is None
    assert hass.states.get(eid) is None
    assert judo.writes == []
