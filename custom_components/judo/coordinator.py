"""DataUpdateCoordinator for the JUDO integration."""

from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    JudoApi,
    JudoApiAuthError,
    JudoApiConnectionError,
    JudoApiError,
    Throttle,
)
from .cloud import JudoCloud, JudoCloudAuthError, JudoCloudError
from .commissioning import days_in_service
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_REGENERATIONS_PER_S,
    MAX_WATER_L_PER_S,
)
from .daily import Counter, Ledger, advance, step

_LOGGER = logging.getLogger(__name__)

MANUFACTURER = "JUDO Wasseraufbereitung"
# Model 0.2.x stored for every device, because it never knew the real one.
LEGACY_MODEL = "Connectivity module"
# Register widths in bytes: their all-ones value is what a failed read returns.
WATER_WIDTH = 4
REGENERATIONS_WIDTH = 2
# The counters are written at most this often (and on unload and stop); an
# older time of the last read only widens the plausibility window.
LEDGER_SAVE_DELAY_S = 900
DATA_THROTTLES = f"{DOMAIN}_throttles"

type JudoConfigEntry = ConfigEntry[JudoCoordinator]


@dataclass(slots=True)
class JudoData:
    """Container for one coordinator update cycle."""

    software_version: str | None = None
    installation_date: datetime | None = None
    target_hardness: int | None = None
    salt_storage_mass_kg: float | None = None
    salt_range_days: int | None = None
    salt_warning_days: int | None = None
    service_contact: str | None = None
    total_water_m3: float | None = None
    soft_water_m3: float | None = None
    daily_total_l: int | None = None
    daily_reset: datetime | None = None
    operating_minutes: int | None = None
    # Set by the user, see CONF_COMMISSIONING_DATE.
    commissioning_date: date | None = None
    days_in_service: int | None = None

    # Cloud-derived (only populated when myjudo.eu credentials are configured).
    cloud_available: bool = False
    live_flow_l_per_h: int | None = None
    input_hardness_dh: int | None = None
    regeneration_count: int | None = None
    battery_backup_percent: int | None = None
    days_until_maintenance: int | None = None
    status: str | None = None
    # Raw values behind the status, for diagnostics only.
    cloud_raw: dict[str, Any] = field(default_factory=dict)


def async_get_api(hass: HomeAssistant, data: Mapping[str, Any]) -> JudoApi:
    """An API client for the module in data.

    Coordinator and config flows may talk to the same module at the same
    time (reconfigure, reauth, reload); they share one throttle per host so
    the module's rate limit holds for all of them.
    """
    host: str = data[CONF_HOST]
    throttles: dict[str, Throttle] = hass.data.setdefault(DATA_THROTTLES, {})
    throttle = throttles.setdefault(host.lower(), Throttle())
    return JudoApi(
        host=host,
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        session=async_get_clientsession(hass),
        throttle=throttle,
    )


async def async_write(action: Awaitable[None]) -> None:
    """Run a write on the module; a failure is reported to the user."""
    try:
        await action
    except JudoApiError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="write_failed",
            translation_placeholders={"error": str(err)},
        ) from err


def device_number(entry: ConfigEntry) -> str:
    """The device number the entry was created for (its unique id).

    It identifies the device from the start, before the module has answered.
    """
    if entry.unique_id is None:
        return entry.entry_id
    return entry.unique_id.removeprefix("judo-")


def entry_device(
    dev_reg: dr.DeviceRegistry, identifier: tuple[str, str], entry_id: str
) -> dr.DeviceEntry | None:
    """The config entry's device with the identifier.

    Home Assistant 2026.8 made a device belong to exactly one config entry,
    with identifiers unique per entry, and deprecated the global lookup.
    Earlier releases only have the global lookup, and a device could belong
    to several entries.
    """
    if hasattr(dev_reg, "async_get_device_by_identifier"):
        return dev_reg.async_get_device_by_identifier(identifier, entry_id)
    device = dev_reg.async_get_device(identifiers={identifier})
    if device is None or entry_id not in device.config_entries:
        return None
    return device


def device_is_shared(device: dr.DeviceEntry, entry_id: str) -> bool:
    """Whether the device also belongs to other entries (before 2026.8 only)."""
    if hasattr(device, "config_entry_id"):
        return False
    return device.config_entries != {entry_id}


def day_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Storage for the counters and today's count, so a restart keeps them."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.daily_baseline")


class JudoCoordinator(DataUpdateCoordinator[JudoData]):
    """Centrally fetches all values with controlled throttling."""

    config_entry: JudoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: JudoConfigEntry,
        api: JudoApi,
        *,
        model: str | None,
        cloud: JudoCloud | None = None,
        commissioning_date: date | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # With the entry, refreshes run as the entry's background tasks
            # and are cancelled on unload instead of holding the throttle.
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.api = api
        self.cloud = cloud
        self.commissioning_date = commissioning_date
        self.model = model
        self.device_number = device_number(config_entry)
        # Read once; retried every cycle until the read succeeded.
        self._software_version: str | None = None
        self._installation_date: datetime | None = None
        self._installation_date_read = False
        self._store = day_store(hass, config_entry.entry_id)
        self._ledger: Ledger | None = None
        self._save_scheduled = False
        # Counter values the sensors had before the restart (see seed_counter).
        self._seeds: dict[str, Counter] = {}
        self._cloud_issue_raised = False

    @property
    def device_info(self) -> DeviceInfo:
        """Device identification used by all entities."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.device_number)},
            manufacturer=MANUFACTURER,
            model=self.model,
            name=self._device_name,
            serial_number=self.device_number,
            sw_version=self._software_version,
        )

    @property
    def _device_name(self) -> str:
        return f"JUDO {self.model}" if self.model else "JUDO"

    def seed_counter(self, key: str, value: int, at: float) -> None:
        """A counter sensor's state before the restart.

        Used when the stored counters have no value for it (an installation
        upgraded from 0.2.x, or a lost storage file), so its first reading is
        checked against the last published value.
        """
        self._seeds[key] = Counter(value, at)

    async def _load_ledger(self) -> Ledger:
        """Counters and today's count as stored before the last restart."""
        if self._ledger is None:
            try:
                stored = await self._store.async_load()
            except Exception:  # an unreadable file must not take every sensor down
                _LOGGER.warning(
                    "stored counters could not be loaded, starting over", exc_info=True
                )
                stored = None
            ledger = Ledger.from_stored(stored, "total")
            self._ledger = Ledger(ledger.day, self._seeds | ledger.counters)
        return self._ledger

    def _save_ledger(self, ledger: Ledger) -> None:
        """Schedule a write; the ledger changes every cycle (time of the read)."""
        self._ledger = ledger
        if not self._save_scheduled:
            self._save_scheduled = True
            self._store.async_delay_save(self._ledger_data, LEDGER_SAVE_DELAY_S)

    def _ledger_data(self) -> dict[str, Any]:
        """The data a (delayed) write stores: always the latest ledger."""
        self._save_scheduled = False
        assert self._ledger is not None  # set before any write is scheduled
        return self._ledger.as_stored()

    async def async_flush(self) -> None:
        """Write the latest counters now (unload)."""
        if self._ledger is not None:
            await self._store.async_save(self._ledger_data())

    async def _load_static(self) -> None:
        """Read the device info that does not change, until each read succeeded."""
        if self.model is None:
            try:
                _, model = await self.api.get_device_type()
            except (JudoApiAuthError, JudoApiConnectionError):
                # No answer at all: end the cycle now instead of waiting
                # for every remaining read to time out.
                raise
            except JudoApiError as err:
                _LOGGER.debug("device type unavailable: %s", err)
            else:
                self.model = model
                dr.async_get(self.hass).async_get_or_create(
                    config_entry_id=self.config_entry.entry_id,
                    identifiers={(DOMAIN, self.device_number)},
                    model=model,
                    name=self._device_name,
                )
        if self._software_version is None:
            try:
                self._software_version = await self.api.get_software_version()
            except (JudoApiAuthError, JudoApiConnectionError):
                # No answer at all: end the cycle now instead of waiting
                # for every remaining read to time out.
                raise
            except JudoApiError as err:
                _LOGGER.debug("software version unavailable: %s", err)
            else:
                # The entities registered the device before the first refresh.
                dr.async_get(self.hass).async_get_or_create(
                    config_entry_id=self.config_entry.entry_id,
                    identifiers={(DOMAIN, self.device_number)},
                    sw_version=self._software_version,
                )
        if not self._installation_date_read:
            try:
                self._installation_date = await self.api.get_installation_date()
            except (JudoApiAuthError, JudoApiConnectionError):
                # No answer at all: end the cycle now instead of waiting
                # for every remaining read to time out.
                raise
            except JudoApiError as err:
                _LOGGER.debug("installation date unavailable: %s", err)
            else:
                self._installation_date_read = True

    async def _async_update_data(self) -> JudoData:
        data = JudoData(commissioning_date=self.commissioning_date)
        if self.commissioning_date is not None:
            data.days_in_service = days_in_service(
                self.commissioning_date, dt_util.now().date()
            )
        try:
            await self._load_static()
            data.target_hardness = await self.api.get_target_hardness()
            salt = await self.api.get_salt()
            try:
                data.salt_warning_days = await self.api.get_salt_warning_days()
            except JudoApiAuthError:
                raise
            except JudoApiError:
                data.salt_warning_days = None
            try:
                data.service_contact = await self.api.get_service_contact()
            except JudoApiAuthError:
                raise
            except JudoApiError:
                data.service_contact = None
            total_l = await self.api.get_total_water_l()
            soft_l = await self.api.get_soft_water_l()
            operating = await self.api.get_operating_time()
        except JudoApiAuthError as err:
            # Starts the reauthentication flow.
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except JudoApiError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        data.software_version = self._software_version
        data.installation_date = self._installation_date
        data.salt_storage_mass_kg = salt["storage_mass_g"] / 1000
        data.salt_range_days = salt["range_days"]
        data.operating_minutes = (
            operating["days"] * 1440 + operating["hours"] * 60 + operating["minutes"]
        )

        # Only plausible counter values are published (see daily.py).
        ledger = await self._load_ledger()
        now = dt_util.now()
        at = now.timestamp()
        counters = dict(ledger.counters)
        total, jumped = step(
            counters.get("total"), total_l, at, MAX_WATER_L_PER_S, WATER_WIDTH
        )
        soft, _ = step(counters.get("soft"), soft_l, at, MAX_WATER_L_PER_S, WATER_WIDTH)
        counters["total"], counters["soft"] = total, soft
        meter = ledger.day
        if total.value is not None:
            meter = advance(
                meter,
                now.date().isoformat(),
                total.value,
                now.isoformat(),
                jumped=jumped,
            )
            data.total_water_m3 = total.value / 1000
            data.daily_total_l = meter.litres
            data.daily_reset = (
                dt_util.parse_datetime(meter.since)
                if meter.since
                else dt_util.start_of_local_day(date.fromisoformat(meter.date))
            )
        if soft.value is not None:
            data.soft_water_m3 = soft.value / 1000

        if self.cloud is not None:
            await self._update_cloud(self.cloud, data, counters, at)

        self._save_ledger(Ledger(meter, counters))
        return data

    async def _update_cloud(
        self,
        cloud: JudoCloud,
        data: JudoData,
        counters: dict[str, Counter],
        at: float,
    ) -> None:
        """Add the cloud values; a cloud failure leaves the local values alone."""
        try:
            state = await cloud.get_state()
        except JudoCloudAuthError:
            self._cloud_auth_failed()
            return
        except JudoCloudError as err:
            _LOGGER.debug("cloud unavailable: %s", err)
            return
        self._cloud_auth_ok()
        data.cloud_available = True
        data.live_flow_l_per_h = state.get("live_flow_l_per_h")
        data.input_hardness_dh = state.get("input_hardness_dh")
        data.battery_backup_percent = state.get("battery_backup_percent")
        data.days_until_maintenance = state.get("days_until_maintenance")
        data.status = state.get("status_text")
        if (regenerations := state.get("regeneration_count")) is not None:
            counter = counters["regenerations"] = step(
                counters.get("regenerations"),
                regenerations,
                at,
                MAX_REGENERATIONS_PER_S,
                REGENERATIONS_WIDTH,
            )[0]
            data.regeneration_count = counter.value
        data.cloud_raw = {
            key: state[key]
            for key in (
                "holiday_mode_raw",
                "water_lock_raw",
                "water_lock_active",
                "regeneration_active",
                "index_792_hex",
            )
            if state.get(key) is not None
        }

    @property
    def _cloud_issue_id(self) -> str:
        return f"cloud_auth_failed_{self.config_entry.entry_id}"

    def _cloud_auth_failed(self) -> None:
        """Raise a repair issue once instead of a warning every cycle."""
        if self._cloud_issue_raised:
            return
        _LOGGER.warning("myjudo.eu rejected the cloud credentials")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._cloud_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="cloud_auth_failed",
            translation_placeholders={"title": self.config_entry.title},
        )
        self._cloud_issue_raised = True

    def _cloud_auth_ok(self) -> None:
        if self._cloud_issue_raised:
            _LOGGER.info("myjudo.eu accepts the cloud credentials again")
            self._cloud_issue_raised = False
        # Also clears an issue left by the coordinator before a reload.
        ir.async_delete_issue(self.hass, DOMAIN, self._cloud_issue_id)
