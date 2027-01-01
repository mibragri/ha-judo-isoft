"""Entities that are gone, and what still uses them."""

from typing import Any

import pytest

from custom_components.judo.const import CONF_COMMISSIONING_DATE, DOMAIN
from custom_components.judo.repairs import async_create_fix_flow
from homeassistant.components.repairs import ConfirmRepairFlow
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import FakeCloud, FakeJudo, entity_id, make_entry, setup_entry
from .harness import MockConfigEntry


def _old_switch(hass: HomeAssistant, entry: MockConfigEntry) -> er.RegistryEntry:
    """The vacation switch of 0.3.4, which no unit can turn off."""
    return er.async_get(hass).async_get_or_create(
        "switch", DOMAIN, f"{entry.entry_id}_vacation_mode", config_entry=entry
    )


def _issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    return [
        i for (domain, _), i in ir.async_get(hass).issues.items() if domain == DOMAIN
    ]


async def _use(hass: HomeAssistant, domain: str, entity: str) -> None:
    """An automation or a script that turns on the entity."""
    action = {"action": "switch.turn_on", "target": {"entity_id": entity}}
    config: dict[str, Any]
    if domain == "script":
        config = {"script": {"away": {"sequence": [action]}}}
    else:
        trigger = {"trigger": "event", "event_type": "x"}
        config = {
            "automation": {"alias": "away", "triggers": [trigger], "actions": [action]}
        }
    assert await async_setup_component(hass, domain, config)


@pytest.mark.parametrize("domain", ["automation", "script"])
@pytest.mark.parametrize("by", ["entity_id", "id"])
async def test_a_removed_entity_that_is_still_used_is_told(
    hass: HomeAssistant, judo: FakeJudo, domain: str, by: str
) -> None:
    """The automation would fail silently from now on (A5)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    switch = _old_switch(hass, entry)
    await _use(hass, domain, getattr(switch, by))
    await setup_entry(hass, entry)
    assert er.async_get(hass).async_get(switch.entity_id) is None
    (issue,) = _issues(hass)
    assert issue.translation_key == "removed_entity"
    assert issue.is_fixable
    assert issue.is_persistent
    assert issue.translation_placeholders == {
        "entity_id": switch.entity_id,
        "used_by": f"- `{domain}.away`",
    }
    # It stays over a reload, until the user confirms it or removes the entry.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_issues(hass)) == 1
    assert isinstance(
        await async_create_fix_flow(hass, issue.issue_id, None), ConfirmRepairFlow
    )
    other = ("judo", "about another entry"), ("light", entry.entry_id)
    for issue_domain, issue_id in other:
        ir.async_create_issue(
            hass,
            issue_domain,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="x",
        )
    await hass.config_entries.async_remove(entry.entry_id)
    assert {*ir.async_get(hass).issues} == {*other}


@pytest.mark.parametrize("key", ["status", "days_in_service"])
async def test_the_message_goes_when_the_entity_is_back(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud, key: str
) -> None:
    """The user removed the cloud account and the date, and entered them again."""
    there = make_entry(cloud=True, options={CONF_COMMISSIONING_DATE: "2025-01-01"})
    without = make_entry()
    entry = make_entry(cloud=True, options=dict(there.options))
    await setup_entry(hass, entry)
    await _use(hass, "automation", entity_id(hass, entry, "sensor", key))
    for like, messages in ((without, 1), (there, 0)):
        hass.config_entries.async_update_entry(
            entry, data=dict(like.data), options=dict(like.options)
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(_issues(hass)) == messages


async def test_a_removed_entity_nobody_uses_is_not_told(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """No message without a reason."""
    entry = make_entry()
    entry.add_to_hass(hass)
    _old_switch(hass, entry)
    await _use(hass, "automation", "switch.another")
    await setup_entry(hass, entry)
    assert _issues(hass) == []


async def test_everything_that_uses_it_is_named(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Each in a line of its own."""
    entry = make_entry()
    entry.add_to_hass(hass)
    switch = _old_switch(hass, entry)
    await _use(hass, "script", switch.entity_id)
    await _use(hass, "automation", switch.entity_id)
    await setup_entry(hass, entry)
    (issue,) = _issues(hass)
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["used_by"] == (
        "- `automation.away`\n- `script.away`"
    )


async def test_automations_are_looked_up_once_all_are_loaded(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """During the start the automations may come after this integration."""
    hass.set_state(CoreState.starting)
    entry = make_entry()
    entry.add_to_hass(hass)
    switch = _old_switch(hass, entry)
    await setup_entry(hass, entry)
    await _use(hass, "automation", switch.entity_id)
    assert _issues(hass) == []
    await hass.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_issues(hass)) == 1
