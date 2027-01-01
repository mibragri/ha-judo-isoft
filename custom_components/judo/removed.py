"""Removing entities, with a hint when something still uses them."""

from homeassistant.components.automation import automations_with_entity
from homeassistant.components.script import scripts_with_entity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN
from .coordinator import JudoConfigEntry


def _issue_id(entry: JudoConfigEntry, platform: Platform, key: str) -> str:
    """The repair issue for a removed entity that is still used."""
    return f"removed_entity_{entry.entry_id}_{platform}_{key}"


@callback
def async_entity_is_back(
    hass: HomeAssistant, entry: JudoConfigEntry, platform: Platform, key: str
) -> None:
    """The user entered the cloud account or the date again."""
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry, platform, key))


@callback
def async_remove_entity(
    hass: HomeAssistant, entry: JudoConfigEntry, platform: Platform, key: str
) -> None:
    """Remove an entity the unit does not have, also one of an earlier version."""
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
    if entity_id is None or (entity := ent_reg.async_get(entity_id)) is None:
        return
    ent_reg.async_remove(entity_id)

    @callback
    def check(hass: HomeAssistant) -> None:
        """Automations and scripts are all known only once Home Assistant runs."""
        used_by = sorted(
            {
                user
                # Made in the editor they may use the id of the registry.
                for name in (entity_id, entity.id)
                for users in (automations_with_entity, scripts_with_entity)
                for user in users(hass, name)
            }
        )
        if used_by:
            ir.async_create_issue(
                hass,
                DOMAIN,
                _issue_id(entry, platform, key),
                # Confirmed by the user: the entity is gone at the next check.
                is_fixable=True,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="removed_entity",
                translation_placeholders={
                    "entity_id": entity_id,
                    "used_by": "\n".join(f"- `{user}`" for user in used_by),
                },
            )

    entry.async_on_unload(async_at_started(hass, check))
