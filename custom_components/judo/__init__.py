"""JUDO Water Treatment integration."""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import JudoApiAuthError, JudoApiError
from .cloud import JudoCloud
from .commissioning import parse_date
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_COMMISSIONING_DATE,
    DOMAIN,
)
from .coordinator import (
    JudoCoordinator,
    async_get_api,
    day_store,
    device_is_shared,
    device_number,
    entry_device,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
]

# Before 0.3.0 every installation registered its device under this
# identifier, because the entities were created before the module answered.
LEGACY_DEVICE_IDENTIFIER = (DOMAIN, "judo")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up JUDO integration from a config entry.

    The connectivity module's firmware rate-limits API requests to ~11s
    apart, so a full refresh takes 2-3 minutes. Setup only checks that the
    module answers (one request, which also gives the model) and runs the
    first refresh in the background: entities appear immediately as
    'unknown' and populate as the throttled refresh progresses.
    """
    api = async_get_api(hass, entry.data)
    try:
        _, model = await api.get_device_type()
    except JudoApiAuthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        ) from err
    except JudoApiError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        ) from err

    cloud: JudoCloud | None = None
    if entry.data.get(CONF_CLOUD_USER) and entry.data.get(CONF_CLOUD_PASSWORD):
        cloud = JudoCloud(
            username=entry.data[CONF_CLOUD_USER],
            password=entry.data[CONF_CLOUD_PASSWORD],
            session=async_get_clientsession(hass),
        )
    coordinator = JudoCoordinator(
        hass,
        entry,
        api,
        model=model,
        cloud=cloud,
        commissioning_date=parse_date(entry.data.get(CONF_COMMISSIONING_DATE)),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), name="judo first refresh"
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the stored counters along with the entry."""
    await day_store(hass, entry.entry_id).async_remove()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an entry created by an earlier version.

    1.1 -> 1.2: the device moves from the shared legacy identifier to the
    device number. Entities and their unique ids stay, so history is kept.
    """
    if entry.version > 1:
        # Written by a newer version of the integration (downgrade).
        return False
    if entry.minor_version < 2:
        _migrate_device(hass, entry, dr.async_get(hass))
        hass.config_entries.async_update_entry(entry, minor_version=2)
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
        if legacy.area_id is not None:
            dev_reg.async_update_device(target.id, area_id=legacy.area_id)
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_device(
        ent_reg, legacy.id, include_disabled_entities=True
    ):
        if entity.config_entry_id == entry.entry_id:
            ent_reg.async_update_entity(entity.entity_id, device_id=target.id)
    dev_reg.async_update_device(legacy.id, remove_config_entry_id=entry.entry_id)
