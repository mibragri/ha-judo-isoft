"""JUDO Water Treatment integration."""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud import JudoCloud
from .commissioning import parse_date
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_COMMISSIONING_DATE,
    CONF_MODEL,
    DOMAIN,
)
from .coordinator import (
    LEGACY_MODEL,
    JudoConfigEntry,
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


async def async_setup_entry(hass: HomeAssistant, entry: JudoConfigEntry) -> bool:
    """Set up JUDO integration from a config entry.

    The connectivity module's firmware rate-limits API requests to ~11s
    apart, so a full refresh takes 2-3 minutes. Setup does not wait for the
    module: entities appear immediately as 'unknown' and populate as the
    throttled first refresh progresses in the background. While the module
    does not answer, the entry stays loaded: Connected shows off, the
    sensors are unavailable until the module answers again, and the stored
    counters keep guarding the next readings. Rejected credentials start a
    reauthentication from the refresh.
    """
    api = async_get_api(hass, entry.data)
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
        model=_known_model(hass, entry),
        cloud=cloud,
        commissioning_date=parse_date(entry.options.get(CONF_COMMISSIONING_DATE)),
    )
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), name="judo first refresh"
    )
    return True


def _known_model(hass: HomeAssistant, entry: JudoConfigEntry) -> str | None:
    """The model from the entry or the device registry; None until it is read."""
    if model := entry.data.get(CONF_MODEL):
        return str(model)
    device = entry_device(
        dr.async_get(hass), (DOMAIN, device_number(entry)), entry.entry_id
    )
    if device is None or device.model in (None, LEGACY_MODEL):
        return None
    return device.model


async def _async_options_updated(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
    """Reload when the commissioning date changed in the options.

    Reconfigure and reauth reload the entry themselves.
    """
    date = parse_date(entry.options.get(CONF_COMMISSIONING_DATE))
    if date == entry.runtime_data.commissioning_date:
        return
    if date is not None:
        _enable_installation_date(hass, entry)
    hass.config_entries.async_schedule_reload(entry.entry_id)


def _enable_installation_date(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
    """Enable the installation date the integration disabled for lack of a date.

    The default only applies when the entity is first registered. An entity
    the user disabled stays disabled.
    """
    ent_reg = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if (
            registered.unique_id == f"{entry.entry_id}_installation_date"
            and registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        ):
            ent_reg.async_update_entity(registered.entity_id, disabled_by=None)


async def async_unload_entry(hass: HomeAssistant, entry: JudoConfigEntry) -> bool:
    """Unload a config entry; the counters are written first."""
    await entry.runtime_data.async_flush()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: JudoConfigEntry) -> None:
    """Remove the stored counters along with the entry."""
    await day_store(hass, entry.entry_id).async_remove()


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
