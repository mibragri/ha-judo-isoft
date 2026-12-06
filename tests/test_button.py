"""Tests for the action buttons."""

import asyncio

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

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
