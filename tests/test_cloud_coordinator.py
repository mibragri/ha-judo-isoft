"""Tests for reading myjudo.eu."""

import asyncio
from datetime import timedelta
import logging

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo.const import DOMAIN
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from .conftest import (
    CLOUD_USER,
    FakeCloud,
    FakeJudo,
    cloud_payload,
    cloud_registers,
    default_registers,
    entity_id,
    make_entry,
    next_cycle,
    setup_counted,
    setup_entry,
    state,
)
from .harness import async_fire_time_changed

REJECTED = {"status": "error", "data": "login failed"}
CLOUD_KEYS = (
    *("live_flow", "input_hardness", "regeneration_count", "battery_backup"),
    *("days_until_maintenance", "status"),
)


async def test_a_cloud_failure_leaves_the_local_sensors(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A broken cloud only takes its own sensors (J9), and says so once."""
    entry = make_entry(cloud=True)
    await setup_counted(hass, entry, freezer)
    assert state(hass, entry, "sensor", "live_flow").state == "120"
    cloud.data_body = "<html>maintenance</html>"
    await next_cycle(hass, freezer)
    cloud.down = True
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "total_water").state == "100.0"
    for key in CLOUD_KEYS:
        assert state(hass, entry, "sensor", key).state == STATE_UNAVAILABLE
    messages = [r for r in caplog.records if "the answer is not JSON" in r.message]
    assert len([r for r in messages if r.levelno >= logging.INFO]) == 1
    assert "ClientConnectionError" not in caplog.text
    cloud.data_body = None
    cloud.down = False
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "live_flow").state == "120"


async def test_a_module_failure_leaves_the_cloud_sensors(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The cloud is asked on, and a closed valve is seen also then (A1)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    judo.broken |= set(default_registers())
    cloud.payload = cloud_payload(valve=0x80, flow=7)
    await next_cycle(hass, freezer)
    await next_cycle(hass, freezer)
    assert state(hass, entry, "sensor", "salt_range").state == STATE_UNAVAILABLE
    assert state(hass, entry, "sensor", "live_flow").state == "7"
    assert state(hass, entry, "sensor", "status").state == "leakage_alarm"


async def test_the_cloud_needs_no_answer_of_the_module_at_all(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Also after a restart while the module is away."""
    judo.broken |= set(default_registers())
    entry = make_entry(cloud=True, data={"model": "i-soft K SAFE+"})
    cloud.payload = cloud_payload(valve=0x80)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "status").state == "valve_locked"


async def test_rejected_credentials(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Tried again after an hour, then daily; a repair issue from the second time.

    JUDO rejected valid accounts for hours during its maintenance: a single
    rejection is neither final nor worth a message.
    """
    cloud.login_answer = REJECTED
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    issue_id = f"cloud_auth_failed_{entry.entry_id}"
    issues = ir.async_get(hass)

    async def after(hours: float) -> None:
        freezer.tick(timedelta(hours=hours))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    await after(0.9)
    assert cloud.logins == 1
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    await after(0.2)
    assert cloud.logins == 2
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"title": entry.title}
    assert issue.translation_key == "cloud_auth_failed"
    assert not issue.is_fixable
    await after(23)
    assert cloud.logins == 2
    await after(1.1)
    assert cloud.logins == 3
    await after(24.1)
    assert cloud.logins == 4
    error = entry.runtime_data.cloud.last_exception
    assert error.translation_key == "cloud_invalid_auth"
    cloud.login_answer = {"status": "ok", "token": "tok-2"}
    await after(24.1)
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert state(hass, entry, "sensor", "live_flow").state == "120"
    requests = len(cloud.urls)
    await next_cycle(hass, freezer)
    assert len(cloud.urls) == requests + 1
    # Weeks later a single rejection is the first again.
    cloud.login_answer = REJECTED
    cloud.expire_next = True
    await after(24)
    assert not entry.runtime_data.cloud.last_update_success
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_an_account_without_a_password_is_not_used(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """0.2.x could store that; its sensors stay until the account is removed."""
    entry = make_entry(data={"cloud_user": CLOUD_USER})
    entry.add_to_hass(hass)
    old = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_status", config_entry=entry
    )
    await setup_entry(hass, entry)
    assert entry.runtime_data.cloud is None
    assert cloud.urls == []
    assert er.async_get(hass).async_get(old.entity_id) is not None


async def test_a_reload_tries_rejected_credentials_again(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Reconfigure reloads the entry; the issue goes when the account works."""
    cloud.login_answer = REJECTED
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    await entry.runtime_data.cloud.async_refresh()
    issue_id = f"cloud_auth_failed_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    cloud.login_answer = {"status": "ok", "token": "tok-2"}
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("gone", ["removed", "without_cloud"])
async def test_the_repair_issue_goes_with_the_account(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud, gone: str
) -> None:
    """No issue is left for an entry or an account that no longer exists (V-7)."""
    cloud.login_answer = REJECTED
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    await entry.runtime_data.cloud.async_refresh()
    issue_id = f"cloud_auth_failed_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    if gone == "removed":
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        data = {k: v for k, v in entry.data.items() if not k.startswith("cloud_")}
        hass.config_entries.async_update_entry(entry, data=data)
        await hass.async_block_till_done(wait_background_tasks=True)
        left = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        assert not [e for e in left if e.unique_id.endswith(CLOUD_KEYS)]
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def _press_regeneration(hass: HomeAssistant, entity: str) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity}, blocking=True
    )


async def test_an_action_does_not_send_rejected_credentials(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Every press would be another failed login."""
    cloud.login_answer = REJECTED
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    await _press_regeneration(hass, entity_id(hass, entry, "button", "regeneration"))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.logins == 1


async def test_a_rejection_after_an_action_is_the_first_one(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The request a minute later must not count as the one an hour later.

    Status is what shows that the valve has closed: it must not be gone for a day.
    """
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    cloud.expire_next = True
    cloud.login_answer = REJECTED
    logins = cloud.logins
    await _press_regeneration(hass, entity_id(hass, entry, "button", "regeneration"))
    await hass.async_block_till_done(wait_background_tasks=True)
    for seconds, more in ((60, 1), (3500, 1), (60, 2)):
        freezer.tick(seconds)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert cloud.logins == logins + more
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"cloud_auth_failed_{entry.entry_id}"
        )
        assert (issue is not None) is (more == 2)


async def test_a_single_rejection_is_forgotten(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The next one, months later, is a first one again."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    for _ in range(2):
        cloud.expire_next = True
        cloud.login_answer = REJECTED
        await entry.runtime_data.cloud.async_refresh()
        cloud.login_answer = {"status": "ok", "token": "tok-1"}
        await entry.runtime_data.cloud.async_refresh()
    issues = ir.async_get(hass)
    assert not issues.async_get_issue(DOMAIN, f"cloud_auth_failed_{entry.entry_id}")


async def test_nothing_is_asked_after_unload(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Neither the running refresh nor the one a minute later survives (V-7)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    button = entity_id(hass, entry, "button", "regeneration")
    requests = len(cloud.urls)
    cloud.hold = asyncio.Event()
    await _press_regeneration(hass, button)
    await _press_regeneration(hass, button)  # replaces the follow-up of the first
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    cloud.hold.set()
    freezer.tick(3600)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(cloud.urls) == requests + 1  # the second waited for the first


async def test_a_unit_without_the_regeneration_register(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Only that sensor stays unknown."""
    del cloud_registers(cloud.payload)["791"]
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    assert state(hass, entry, "sensor", "regeneration_count").state == STATE_UNKNOWN
    assert state(hass, entry, "sensor", "live_flow").state == "120"


async def test_an_account_without_its_password_keeps_the_sensors(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """0.2.x stored such entries: they come back when the password is entered."""
    entry = make_entry(data={"cloud_user": "user@example.com"})
    entry.add_to_hass(hass)
    flow = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_live_flow", config_entry=entry
    )
    await setup_entry(hass, entry)
    assert er.async_get(hass).async_get(flow.entity_id) is not None
    assert cloud.urls == []
