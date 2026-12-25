"""DataUpdateCoordinator for the JUDO integration."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import logging
import time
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
    JudoApiEmptyError,
    JudoApiError,
    Throttle,
)
from .cloud import JudoCloud, JudoCloudAuthError, JudoCloudError
from .commissioning import days_in_service
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_MODEL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_REGENERATIONS_PER_S,
    MAX_WATER_L_PER_S,
    REG_INSTALLATION_DATE,
    REG_OPERATING_HOURS,
    REG_SALT_WARNING_DAYS,
    REG_SERVICE_CONTACT,
    REG_SW_VERSION,
    SOFTENER_TYPES,
    VALVE_MODELS,
    VALVE_TYPES,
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
# Settings (target hardness, salt warning, service contact) change only when
# someone edits them on the unit (no write of this integration touches them):
# read on the first cycle and then at most this often.
SETTINGS_INTERVAL_S = 3600
# A register the cycle can do without that answers empty this many times in a
# row is taken as unsupported by the model and not read again until reload.
UNSUPPORTED_AFTER = 3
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


def async_get_cloud(hass: HomeAssistant, data: Mapping[str, Any]) -> JudoCloud | None:
    """A client for myjudo.eu, if data has a cloud account and its password."""
    if not (data.get(CONF_CLOUD_USER) and data.get(CONF_CLOUD_PASSWORD)):
        return None
    return JudoCloud(
        username=data[CONF_CLOUD_USER],
        password=data[CONF_CLOUD_PASSWORD],
        session=async_get_clientsession(hass),
    )


def device_number(entry: ConfigEntry) -> str:
    """The device number the entry was created for (its unique id).

    It identifies the device from the start, before the module has answered.
    Every config flow sets a unique id; the entry id is kept as a fallback for
    entries of unknown origin.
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


def cloud_issue_id(entry_id: str) -> str:
    """The repair issue raised when myjudo.eu rejects the entry's credentials."""
    return f"cloud_auth_failed_{entry_id}"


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
        # Whether the unit can shut the water off. None: not known, as long as
        # the unit has not answered and the stored name does not say so.
        self.has_valve: bool | None = True if model in VALVE_MODELS else None
        self.device_number = device_number(config_entry)
        # Read once; retried every cycle until the register answered.
        self._software_version: str | None = None
        self._installation_date: datetime | None = None
        # Registers that answered (with a value, or with none where that is
        # allowed), and empty answers in a row (see _optional).
        self._answered: set[str] = set()
        self._empty: dict[str, int] = {}
        self._empty_this_cycle: set[str] = set()
        self._target_hardness: int | None = None
        self._salt_warning_days: int | None = None
        self._service_contact: str | None = None
        # When the settings were read (monotonic seconds); None: not yet.
        self._settings_read_at: float | None = None
        self._store = day_store(hass, config_entry.entry_id)
        self._ledger: Ledger | None = None
        self._save_scheduled = False
        self._closed = False
        # Counter values the sensors had before the restart (see seed_counter).
        self._seeds: dict[str, Counter] = {}
        self._cloud_rejected = False

    @property
    def device_info(self) -> DeviceInfo:
        """Device identification used by all entities."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.device_number)},
            manufacturer=MANUFACTURER,
            model=self.model,
            name=self._device_name,
            # Entries without a unique id are identified by their entry id,
            # which is no serial number.
            serial_number=None
            if self.config_entry.unique_id is None
            else self.device_number,
            sw_version=self._software_version,
        )

    @property
    def _device_name(self) -> str:
        return f"JUDO {self.model}" if self.model else "JUDO"

    def seed_counter(self, key: str, value: int, at: float) -> None:
        """A counter sensor's state before the restart.

        Used when the stored counters have no value for it (a lost storage
        file), so its first reading is checked against the last published
        value. 0.2.x sensors kept no restore data; after that upgrade only the
        total counter is guarded, by the stored day count (Ledger.from_stored).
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
        """Schedule a write; the ledger changes every cycle (time of the read).

        Nothing is written once the entry is unloaded: a refresh that outlives
        it (an action's) would overwrite the newer counters of a reload, or
        bring back the file of a removed entry.
        """
        if self._closed:
            return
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
        """Write the latest counters now, and nothing after that (unload)."""
        self._closed = True
        if self._ledger is not None:
            await self._store.async_save(self._ledger_data())

    async def _optional[T](
        self, register: str, read: Callable[[], Awaitable[T]]
    ) -> T | None:
        """Read a value the cycle can do without; None when there is none.

        A register that answered empty UNSUPPORTED_AFTER times in a row, in
        cycles that otherwise succeeded, is not read again: in a failing cycle
        the module may answer everything empty (rate limit). Auth and
        connection errors still end the cycle: the module did not answer at
        all, and every remaining read would time out as well.
        """
        if self._empty.get(register, 0) >= UNSUPPORTED_AFTER:
            return None
        try:
            value = await read()
        except (JudoApiAuthError, JudoApiConnectionError):
            raise
        except JudoApiEmptyError:
            self._empty_this_cycle.add(register)
            _LOGGER.debug("register %s answered empty", register)
            return None
        except JudoApiError as err:
            _LOGGER.debug("no value from register %s: %s", register, err)
            return None
        self._empty.pop(register, None)
        self._answered.add(register)
        return value

    def _update_device(self, **changes: Any) -> None:
        """Store newly read device info; the entities registered the device."""
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, self.device_number)},
            **changes,
        )

    async def _check_device_type(self) -> None:
        """Refuse a unit that is not a known softener, before any other command.

        A command means something else on another device type (see
        SOFTENER_TYPES): the type is read, not taken from the entry, because the
        address may have passed to another unit. No answer ends the cycle.
        """
        code, name = await self.api.get_device_type()
        if code not in SOFTENER_TYPES:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="unsupported_device",
                translation_placeholders={"code": f"0x{code:02X}", "name": name},
            )
        if self.model != name:
            self.model = name
            self._update_device(model=self.model, name=self._device_name)
            # Known at the next start before the module answers.
            self.hass.config_entries.async_update_entry(
                self.config_entry, data={**self.config_entry.data, CONF_MODEL: name}
            )
        if self.has_valve is not (has_valve := code in VALVE_TYPES):
            self.has_valve = has_valve
            # The buttons follow at once, also when the rest of the cycle fails.
            self.async_update_listeners()

    async def _load_static(self) -> None:
        """Read the device info that does not change, until each read answered."""
        if REG_SW_VERSION not in self._answered:
            version = await self._optional(
                REG_SW_VERSION, self.api.get_software_version
            )
            if version is not None:
                self._software_version = version
                self._update_device(sw_version=version)
        if REG_INSTALLATION_DATE not in self._answered:
            self._installation_date = await self._optional(
                REG_INSTALLATION_DATE, self.api.get_installation_date
            )

    def _settings_due(self) -> bool:
        """Whether the settings are read in this cycle (see SETTINGS_INTERVAL_S)."""
        return (
            self._settings_read_at is None
            or time.monotonic() - self._settings_read_at >= SETTINGS_INTERVAL_S
        )

    async def _load_settings(self) -> None:
        """Read the settings; only after _check_device_type in the same cycle."""
        now = time.monotonic()
        self._target_hardness = await self.api.get_target_hardness()
        self._salt_warning_days = await self._optional(
            REG_SALT_WARNING_DAYS, self.api.get_salt_warning_days
        )
        self._service_contact = await self._optional(
            REG_SERVICE_CONTACT, self.api.get_service_contact
        )
        self._settings_read_at = now

    async def async_write(self, action: Awaitable[None]) -> None:
        """Run a write on the module; a failure is reported to the user."""
        try:
            await action
        except JudoApiError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def _async_update_data(self) -> JudoData:
        data = JudoData()
        self._empty_this_cycle.clear()
        if self.commissioning_date is not None:
            data.days_in_service = days_in_service(
                self.commissioning_date, dt_util.now().date()
            )
        try:
            if settings_due := self._settings_due():
                await self._check_device_type()
            await self._load_static()
            if settings_due:
                await self._load_settings()
            salt = await self.api.get_salt()
            total_l = await self.api.get_total_water_l()
            soft_l = await self.api.get_soft_water_l()
            operating = (
                await self._optional(REG_OPERATING_HOURS, self.api.get_operating_time)
                # Nobody sees the value while its sensor is disabled.
                if "operating_time" in self.async_contexts()
                else None
            )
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
        for register in self._empty_this_cycle:
            self._empty[register] = self._empty.get(register, 0) + 1

        data.software_version = self._software_version
        data.installation_date = self._installation_date
        data.target_hardness = self._target_hardness
        data.salt_warning_days = self._salt_warning_days
        data.service_contact = self._service_contact
        data.salt_storage_mass_kg = salt["storage_mass_g"] / 1000
        data.salt_range_days = salt["range_days"]
        if operating is not None:
            data.operating_minutes = (
                operating["days"] * 1440
                + operating["hours"] * 60
                + operating["minutes"]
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

        state = await self._cloud_state()
        # A cloud refresh may have stored a newer count during the wait.
        # Keep it on failure and check any older answer against it.
        assert self._ledger is not None  # loaded above
        if (newest := self._ledger.counters.get("regenerations")) is not None:
            counters["regenerations"] = newest
        if state is not None:
            _apply_cloud(data, state, counters, at)

        self._save_ledger(Ledger(meter, counters))
        return data

    async def async_refresh_cloud(self) -> None:
        """Fetch only the cloud values, for an action only the cloud shows.

        They are added to the latest data, without reading the module. A
        failure changes nothing; the next cycle reports it.
        """
        state = await self._cloud_state()
        if state is None or self.data is None:
            return
        # Taken after the request, so a cycle that finished meanwhile is kept.
        data = replace(self.data)
        assert self._ledger is not None  # loaded by the cycle that set data
        counters = dict(self._ledger.counters)
        _apply_cloud(data, state, counters, dt_util.now().timestamp())
        self._save_ledger(replace(self._ledger, counters=counters))
        # Not async_set_updated_data: that would mark a failed local cycle
        # as successful and restart the poll interval.
        self.data = data
        self.async_update_listeners()

    async def _cloud_state(self) -> dict[str, Any] | None:
        """The cloud values; None without a cloud, while it fails, or after unload.

        A cloud failure never affects the local values.
        """
        if self.cloud is None or self._cloud_rejected or self._closed:
            return None
        try:
            state = await self.cloud.get_state()
        except JudoCloudAuthError:
            self._cloud_auth_failed()
            return None
        except JudoCloudError as err:
            _LOGGER.debug("cloud unavailable: %s", err)
            return None
        # Clears an issue left by the coordinator before a reload.
        ir.async_delete_issue(self.hass, DOMAIN, self._cloud_issue_id)
        return state

    @property
    def _cloud_issue_id(self) -> str:
        return cloud_issue_id(self.config_entry.entry_id)

    def _cloud_auth_failed(self) -> None:
        """Stop asking the cloud and raise a repair issue.

        The same credentials would be rejected every cycle; reconfigure
        reloads the entry with new ones.
        """
        self._cloud_rejected = True
        _LOGGER.warning(
            "myjudo.eu rejected the cloud credentials; the cloud is not asked"
            " again until the entry is reconfigured or reloaded"
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._cloud_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="cloud_auth_failed",
            translation_placeholders={"title": self.config_entry.title},
        )


def _apply_cloud(
    data: JudoData, state: dict[str, Any], counters: dict[str, Counter], at: float
) -> None:
    """Add the cloud values; the regeneration counter is checked like the others."""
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
