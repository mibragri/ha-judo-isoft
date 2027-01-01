"""Diagnostics support for JUDO."""

from dataclasses import asdict
import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .api import module_url
from .cloud_coordinator import JudoCloudCoordinator
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    REG_DEVICE_NUMBER,
    REG_SERVICE_CONTACT,
)
from .coordinator import JudoConfigEntry, JudoCoordinator

# Title and unique id contain the device number; the service contact may be
# a person's phone number.
TO_REDACT = {
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_CLOUD_USER,
    CONF_CLOUD_PASSWORD,
    "title",
    "unique_id",
    "service_contact",
}
# The same in the text of an error: an address, or what a register answered.
_PRIVATE = re.compile(
    rf"\d+\.\d+\.\d+\.\d+|(?<=({REG_DEVICE_NUMBER}|{REG_SERVICE_CONTACT}): ).+"
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: JudoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    unit, cloud = entry.runtime_data.unit, entry.runtime_data.cloud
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
                # The type decides what is read, and how.
                "type": None if unit.type_code is None else f"0x{unit.type_code:02X}",
                "model": unit.model.name if unit.model else None,
                "software_version": unit.software_version,
            },
            "module": _state(unit) | {"not_answered": unit.without_value},
            "cloud": None if cloud is None else _state(cloud),
        },
        TO_REDACT,
    )


def _state(coordinator: JudoCoordinator | JudoCloudCoordinator) -> dict[str, Any]:
    """The values and, when reading them failed last, why."""
    error = None if coordinator.last_update_success else coordinator.last_exception
    host = str(module_url(coordinator.config_entry.data[CONF_HOST]).host)
    return {
        "last_update_success": coordinator.last_update_success,
        "last_error": None
        if error is None
        else _PRIVATE.sub(
            REDACTED, re.sub(re.escape(host), REDACTED, str(error), flags=re.IGNORECASE)
        ),
        "data": None if coordinator.data is None else asdict(coordinator.data),
    }
