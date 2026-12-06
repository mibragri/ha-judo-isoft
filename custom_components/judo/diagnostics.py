"""Diagnostics support for JUDO."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import CONF_CLOUD_PASSWORD, CONF_CLOUD_USER
from .coordinator import JudoConfigEntry

# Title and unique id contain the device number; the service contact may be
# a person's phone number.
TO_REDACT = {
    CONF_HOST,
    CONF_PASSWORD,
    CONF_CLOUD_USER,
    CONF_CLOUD_PASSWORD,
    "token",
    "title",
    "unique_id",
    "device_number",
    "service_contact",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: JudoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    return async_redact_data(
        {
            "entry": {
                "title": entry.title,
                "unique_id": entry.unique_id,
                "version": f"{entry.version}.{entry.minor_version}",
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            "device": {
                "model": coordinator.model,
                "device_number": coordinator.device_number,
            },
            "cloud_configured": coordinator.cloud is not None,
            "last_update_success": coordinator.last_update_success,
            # Includes the raw cloud values behind the status sensor.
            "data": asdict(coordinator.data) if coordinator.data else None,
        },
        TO_REDACT,
    )
