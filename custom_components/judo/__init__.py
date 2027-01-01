"""JUDO Water Treatment integration."""

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from .cloud_coordinator import JudoCloudCoordinator, cloud_issue_id
from .const import CONF_COMMISSIONING_DATE, CONF_MODEL, DOMAIN
from .coordinator import (
    JudoConfigEntry,
    JudoCoordinator,
    JudoRuntimeData,
    async_get_api,
    async_get_cloud,
    device_is_shared,
    device_number,
    entry_device,
    known_model,
    unit_issue_id,
)
from .counters import Counters, async_remove_counters

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
]

# Before 0.3.0 every installation registered its device under this
# identifier, because the entities were created before the module answered.
LEGACY_DEVICE_IDENTIFIER = (DOMAIN, "judo")


async def async_setup_entry(hass: HomeAssistant, entry: JudoConfigEntry) -> bool:
    """Set up JUDO integration from a config entry.

    The module allows one request about every eleven seconds, so a full refresh
    takes one to two minutes. Setup does not wait for it: the entities appear
    at once as 'unknown' and get their values when the first refresh in the
    background is done. While the module does not answer, the entry stays loaded:
    Connected shows off, the sensors are unavailable until the module answers
    again, and the stored counters keep guarding the next readings.
    """
    counters = Counters(hass, entry.entry_id)
    await counters.async_load()
    unit = JudoCoordinator(
        hass, entry, async_get_api(hass, entry.data), counters, known_model(hass, entry)
    )
    client = async_get_cloud(hass, entry.data)
    cloud = JudoCloudCoordinator(hass, entry, client, unit) if client else None
    entry.runtime_data = JudoRuntimeData(unit, cloud, counters)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    settings = _settings(entry)

    async def updated(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
        """Reload when the user changed something, in whichever form."""
        if _settings(entry) != settings:
            if entry.options != settings[1]:
                _follow_commissioning_date(hass, entry)
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(updated))
    for coordinator in (unit, cloud):
        if coordinator is not None:
            entry.async_create_background_task(
                hass, coordinator.async_refresh(), name=f"{coordinator.name} first"
            )
    return True


def _settings(entry: ConfigEntry) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the user entered; the model is stored by the integration itself."""
    return {**entry.data, CONF_MODEL: None}, dict(entry.options)


def _follow_commissioning_date(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
    """Show the installation date only when it is the one the user entered.

    The default only applies when the entity is first registered. An entity
    the user disabled stays disabled.
    """
    ent_reg = er.async_get(hass)
    off = er.RegistryEntryDisabler.INTEGRATION
    before, after = (off, None) if entry.options else (None, off)
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if (
            entity.unique_id == f"{entry.entry_id}_installation_date"
            and entity.disabled_by is before
        ):
            ent_reg.async_update_entity(entity.entity_id, disabled_by=after)


async def async_unload_entry(hass: HomeAssistant, entry: JudoConfigEntry) -> bool:
    """Unload a config entry; the counters are written first."""
    await entry.runtime_data.counters.async_close()
    # What is still true is found again; a disabled entry has no issues.
    ir.async_delete_issue(hass, DOMAIN, unit_issue_id(entry.entry_id))
    ir.async_delete_issue(hass, DOMAIN, cloud_issue_id(entry.entry_id))
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
    """Remove the stored counters and all repair issues along with the entry."""
    await async_remove_counters(hass, entry.entry_id)
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and entry.entry_id in issue_id:
            ir.async_delete_issue(hass, domain, issue_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an entry created by an earlier version.

    1.1 -> 1.2 (0.3.0):
    - the device moves from the shared legacy identifier to the device
      number; entities and their unique ids stay, so history is kept;
    - the commissioning date moves from the entry data to the options.
    """
    if entry.version > 1:
        # Written by a newer version of the integration (downgrade).
        return False
    if entry.minor_version < 2:
        _migrate_device(hass, entry, dr.async_get(hass))
        data = dict(entry.data)
        options = dict(entry.options)
        if (commissioning := data.pop(CONF_COMMISSIONING_DATE, None)) is not None:
            options[CONF_COMMISSIONING_DATE] = commissioning
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=2
        )
        _LOGGER.debug("migrated %s to version 1.2", entry.title)
    return True


def _migrate_device(
    hass: HomeAssistant, entry: ConfigEntry, dev_reg: dr.DeviceRegistry
) -> None:
    """Give the entry's device its own identifier (the device number)."""
    legacy = entry_device(dev_reg, LEGACY_DEVICE_IDENTIFIER, entry.entry_id)
    if legacy is None:
        return
    identifier = (DOMAIN, device_number(entry))
    target = entry_device(dev_reg, identifier, entry.entry_id)
    if target is None and not device_is_shared(legacy, entry.entry_id):
        # The usual case: rename in place; area, name and the device id stay.
        dev_reg.async_update_device(legacy.id, new_identifiers={identifier})
        return
    if target is None:
        # Before Home Assistant 2026.8 several installations shared the legacy
        # device; this entry gets a device of its own.
        target = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={identifier},
            manufacturer=legacy.manufacturer,
            model=legacy.model,
            name=legacy.name,
        )
        # What the user set on the shared device applies to this one too.
        dev_reg.async_update_device(
            target.id,
            area_id=legacy.area_id,
            name_by_user=legacy.name_by_user,
            labels=set(legacy.labels),
        )
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_device(
        ent_reg, legacy.id, include_disabled_entities=True
    ):
        if entity.config_entry_id == entry.entry_id:
            ent_reg.async_update_entity(entity.entity_id, device_id=target.id)
    if device_is_shared(legacy, entry.entry_id):
        # Before 2026.8 only: the other installations keep the legacy device,
        # and removing an entry from a device is the API for that.
        dev_reg.async_update_device(legacy.id, remove_config_entry_id=entry.entry_id)
    else:
        dev_reg.async_remove_device(legacy.id)
