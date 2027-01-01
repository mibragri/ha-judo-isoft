"""Reading the unit: what is asked, how often, and what a failure means."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging
import math
import time
from typing import TYPE_CHECKING, Any, NoReturn

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    issue_registry as ir,
    update_coordinator,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import registers as reg
from .api import (
    ATTEMPTS,
    JudoApi,
    JudoApiAuthError,
    JudoApiConnectionError,
    JudoApiError,
    JudoApiRefusedError,
    JudoApiUnsupportedError,
    Throttle,
    module_url,
)
from .cloud import JudoCloud
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_MODEL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_WATER_L_PER_S,
)
from .counters import Counters
from .models import SOFTENERS, SOFTWELL, Family, Model, by_name, type_text

if TYPE_CHECKING:
    from .cloud_coordinator import JudoCloudCoordinator

_LOGGER = logging.getLogger(__name__)

MANUFACTURER = "JUDO Wasseraufbereitung"
HOUR = 3600.0
DAY = 24 * HOUR
# How long a value is shown after the last successful read.
KEEP_S = HOUR
WATER_WIDTH = 4  # bytes of the two water counters
# A register that never had a value is left out for an hour after this many failed
# reads in a row, and for a day when the unit says that it does not know it.
FAILED_READS = 3
# After this many requests in a row without an answer, or with a rejection, the
# module is asked who it is; without an answer to that it is left alone in this
# cycle, because every request could take the full timeout.
REQUESTS_IN_VAIN = 2
# Everything else depends on type and number: one failed read must not matter.
CHECK_ATTEMPTS = 2
# Ask the user for the password after this many cycles in a row that the module
# rejected; a single rejection happens while the module restarts.
REJECTED_CYCLES = 2
# Logged as information, not as an error; only since Home Assistant 2026.12.
UNREACHABLE: type[UpdateFailed] = getattr(
    update_coordinator, "UpdateFailedUnreachable", UpdateFailed
)
DATA_THROTTLES: HassKey[dict[str, Throttle]] = HassKey(f"{DOMAIN}_throttles")


@dataclass(slots=True)
class JudoRuntimeData:
    """What belongs to a loaded config entry."""

    unit: "JudoCoordinator"
    cloud: "JudoCloudCoordinator | None"
    counters: Counters


type JudoConfigEntry = ConfigEntry[JudoRuntimeData]


@dataclass(frozen=True, slots=True)
class Reading:
    """A register of the cycle."""

    register: reg.Register[Any]
    # A value is read again when it is this old.
    interval: float = 0
    # Read only while this sensor is enabled: nobody else sees the value.
    sensor: str | None = None


# In the order in which they are asked. Settings change only when someone edits
# them on the unit: no action of this integration touches them.
READINGS = {
    "salt": Reading(reg.SALT),
    "total": Reading(reg.TOTAL_WATER),
    "soft": Reading(reg.SOFT_WATER),
    "software_version": Reading(reg.SOFTWARE_VERSION, HOUR),
    "target_hardness": Reading(reg.TARGET_HARDNESS, HOUR),
    "hardness_unit": Reading(reg.HARDNESS_UNIT, HOUR),
    "salt_warning_days": Reading(reg.SALT_WARNING_DAYS, HOUR),
    "service_contact": Reading(reg.SERVICE_CONTACT, HOUR, "service_contact"),
    "operating_minutes": Reading(reg.OPERATING_MINUTES, sensor="operating_time"),
    "installation_date": Reading(
        reg.INSTALLATION_DATE, math.inf, sensor="installation_date"
    ),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class JudoData:
    """The values of the unit; None: not known, or not for an hour."""

    target_hardness: int | None
    salt_mass_kg: float | None
    salt_range_days: int | None
    salt_warning_days: int | None
    service_contact: str | None
    total_water_m3: float | None
    soft_water_m3: float | None
    daily_water_l: int | None
    daily_reset: datetime | None
    operating_days: float | None
    installation_date: date | None


def async_get_api(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    current: Mapping[str, Any] | None = None,
) -> JudoApi:
    """An API client for the module in data.

    Coordinator and config flows may talk to the same module at the same
    time (reconfigure, reauth, reload); they share one throttle per host so
    the module's rate limit holds for all of them. current is the entry that
    may get the address in data: its module may already answer there, or have a
    name as well as a number (see async_move_throttle).
    """
    throttles = hass.data.setdefault(DATA_THROTTLES, {})
    url = module_url(data[CONF_HOST])
    throttle = throttles.get(_host(data))
    if throttle is None and current is not None:
        throttle = throttles.get(_host(current))
    if throttle is None:
        throttle = throttles[_host(data)] = Throttle()
    return JudoApi(
        address=data[CONF_HOST],
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        # The certificate of the module is self-signed.
        session=async_get_clientsession(hass, verify_ssl=url.scheme != "https"),
        throttle=throttle,
    )


def async_move_throttle(
    hass: HomeAssistant, old: Mapping[str, Any], new: Mapping[str, Any]
) -> None:
    """The unit of an entry answers at another address: its throttle goes along."""
    throttles = hass.data.setdefault(DATA_THROTTLES, {})
    if (throttle := throttles.get(_host(old))) is not None:
        throttles.setdefault(_host(new), throttle)


def _host(data: Mapping[str, Any]) -> str:
    return module_url(data[CONF_HOST]).host or ""


def async_get_cloud(hass: HomeAssistant, data: Mapping[str, Any]) -> JudoCloud | None:
    """A client for myjudo.eu, if data has a cloud account and its password."""
    if not (data.get(CONF_CLOUD_USER) and data.get(CONF_CLOUD_PASSWORD)):
        return None
    return JudoCloud(
        username=data[CONF_CLOUD_USER],
        password=data[CONF_CLOUD_PASSWORD],
        session=async_get_clientsession(hass),
    )


def known_model(hass: HomeAssistant, entry: ConfigEntry) -> Model | None:
    """The model from the entry or the device registry; None until it is read."""
    if (model := by_name(entry.data.get(CONF_MODEL))) is not None:
        return model
    device = entry_device(
        dr.async_get(hass), (DOMAIN, device_number(entry)), entry.entry_id
    )
    return by_name(device.model) if device else None


def device_number(entry: ConfigEntry) -> str:
    """The device number the entry was created for (its unique id).

    It identifies the device from the start, before the module has answered.
    Every config flow sets a unique id; the entry id is kept as a fallback for
    entries of unknown origin.
    """
    if entry.unique_id is None:
        return entry.entry_id
    return entry.unique_id.removeprefix("judo-")


def unit_number(entry: ConfigEntry) -> int | None:
    """The device number to expect from the module; None if it is not known.

    Earlier versions set up a unit that told no number of its own.
    """
    try:
        number = int(device_number(entry))
    except ValueError:
        return None
    return number if 0 < number < 0xFFFFFFFF else None


def unit_issue_id(entry_id: str) -> str:
    """The repair issue raised when another unit answers at the address."""
    return f"wrong_unit_{entry_id}"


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


class JudoCoordinator(DataUpdateCoordinator[JudoData]):
    """Reads the unit.

    One request takes about eleven seconds, so a cycle takes its time. Each
    register counts on its own: one that fails keeps its last value for an hour
    and is asked again in the next cycle.
    """

    config_entry: JudoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: JudoConfigEntry,
        api: JudoApi,
        counters: Counters,
        model: Model | None,
    ) -> None:
        """Initialize the coordinator; model is what is known before the first read."""
        super().__init__(
            hass,
            _LOGGER,
            # With the entry, refreshes run as the entry's background tasks
            # and are cancelled on unload instead of holding the throttle.
            config_entry=config_entry,
            name=f"{DOMAIN} module",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.api = api
        self.counters = counters
        self.model = model
        # False as long as the model is only the stored name.
        self.model_confirmed = False
        self.type_code: int | None = None
        self.number = unit_number(config_entry)
        # Whether the unit of this entry answers at the address, as far as is
        # known: False at the start, after a failed cycle and after a jump of a
        # counter. Then type and number are asked before anything else.
        self._sure = False
        self._checked_at = 0.0  # monotonic
        self._checking = asyncio.Lock()
        # Another unit answered last time.
        self._refused = False
        # Name of the reading: the last value and when it was read (monotonic).
        self._values: dict[str, tuple[Any, float]] = {}
        # Registers without a value: failed reads in a row, and until when they
        # are left out (monotonic).
        self._failed: dict[str, int] = {}
        self._left_out: dict[str, float] = {}
        self._rejected = 0

    # --- the device ---

    @property
    def software_version(self) -> str | None:
        """The software version of the control unit, once it was read."""
        value: str | None = self._values.get("software_version", (None, 0))[0]
        return value

    @property
    def serial_number(self) -> str | None:
        """The number printed on the unit."""
        if self.number is None:
            return None
        family = self.model.family if self.model else SOFTWELL
        return str(family.serial_number(self.number))

    def _device_fields(self) -> dict[str, Any]:
        fields = {
            "identifiers": {(DOMAIN, device_number(self.config_entry))},
            "manufacturer": MANUFACTURER,
            "model": self.model.name if self.model else None,
            "name": f"JUDO {self.model.name}" if self.model else "JUDO",
            "serial_number": self.serial_number,
        }
        if self.software_version is not None:
            # None would remove the version the device registry has.
            fields["sw_version"] = self.software_version
        return fields

    @property
    def device_info(self) -> DeviceInfo:
        """Device identification used by all entities."""
        return DeviceInfo(**self._device_fields())

    def _update_device(self) -> None:
        """Store newly read device info; the entities registered the device."""
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.config_entry.entry_id, **self._device_fields()
        )

    @property
    def without_value(self) -> list[str]:
        """Names of the readings the unit has never answered, for diagnostics."""
        return sorted(self._left_out.keys() | self._failed.keys())

    # --- is it still this unit ---

    async def _check_unit(
        self, *, attempts: int, urgent: bool = False, hourly: bool = True
    ) -> bool:
        """Ask who answers, if that is in doubt or an hour old; whether it was asked.

        A command means something else on another device type (see models.py),
        and the address may have passed to another unit, which is refused.
        """
        if self._sure and not hourly:
            # Nor wait for the hourly check that may be running.
            return False
        async with self._checking:
            now = time.monotonic()
            if self._sure and not (hourly and now - self._checked_at >= HOUR):
                return False
            code = await _ask(lambda: self.api.get_type(urgent=urgent), attempts)
            if (model := SOFTENERS.get(code)) is None:
                self._refuse(
                    "unsupported_device",
                    type=type_text(code),
                )
            if self.number is not None:
                number = await _ask(
                    lambda: self.api.get_number(urgent=urgent), attempts
                )
                if number != self.number:
                    self._refuse("wrong_device", host=self.config_entry.data[CONF_HOST])
            self._checked_at = now
            self._accept(code, model)
            return True

    def _refuse(self, reason: str, **placeholders: str) -> NoReturn:
        """Nothing more is sent to the module until the right unit answers."""
        self._refused = True
        self._sure = False
        # Something of it may have been read before it was noticed.
        self._values.clear()
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            unit_issue_id(self.config_entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=reason,
            translation_placeholders={
                "title": self.config_entry.title,
                **placeholders,
            },
        )
        raise UpdateFailed(
            translation_domain=DOMAIN,
            translation_key=reason,
            translation_placeholders=placeholders,
        )

    def _accept(self, code: int, model: Model) -> None:
        """The unit told its type: entities and the stored name follow it."""
        self._refused = False
        self._sure = True
        ir.async_delete_issue(
            self.hass, DOMAIN, unit_issue_id(self.config_entry.entry_id)
        )
        self.type_code = code
        changed = self.model != model
        if not changed and self.model_confirmed:
            return
        self.model = model
        self.model_confirmed = True
        if changed:
            # What was read of another family may mean something else.
            self._values.clear()
            self._left_out.clear()
            self._update_device()
        if self.config_entry.data.get(CONF_MODEL) != model.name:
            # Known at the next start before the module answers.
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_MODEL: model.name},
            )
        # The entities follow at once, also when the rest of the cycle fails.
        self.async_update_listeners()

    # --- the cycle ---

    async def _async_update_data(self) -> JudoData:
        try:
            asked = await self._check_unit_or_go_on()
            assert self.model is not None  # known once the unit was checked
            family = self.model.family
            new = await self._read(family, answered=asked)
        except JudoApiAuthError as err:
            self._sure = False
            self._rejected += 1
            if self._rejected >= REJECTED_CYCLES:
                self.config_entry.async_start_reauth(self.hass)
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except JudoApiError as err:
            # Another unit may answer next time.
            self._sure = False
            self._rejected = 0
            away = isinstance(err, JudoApiConnectionError)
            raise (UNREACHABLE if away else UpdateFailed)(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._rejected = 0
        self._end_reauth()
        self._count(new, family)
        return self._data(family)

    async def _check_unit_or_go_on(self) -> bool:
        """Check the unit; whether it answered.

        While the last cycle was fine, a failed check does not stop this one: it
        is repeated in the next, and until then no jump of a counter is believed.
        """
        try:
            return await self._check_unit(attempts=CHECK_ATTEMPTS)
        except JudoApiAuthError:
            raise
        except JudoApiError as err:
            if not (self.model_confirmed and self.last_update_success):
                raise
            _LOGGER.debug("type and number not checked: %s", err)
            return False

    def _end_reauth(self) -> None:
        """The password works (again): nobody needs to enter one."""
        flows = self.hass.config_entries.flow
        for flow in list(
            self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})
        ):
            flows.async_abort(flow["flow_id"])

    async def _read(self, family: Family, *, answered: bool) -> set[str]:
        """Read what is due; the names of the readings that have a new value.

        answered: the module has just told who it is. Raises an error when it is gone:
        nothing new could be read, and it does not tell that either.
        """
        new: set[str] = set()
        failed: dict[str, JudoApiError] = {}
        gone: JudoApiError | None = None
        in_vain = 0
        for name, reading in READINGS.items():
            if not self._due(name, reading, family):
                continue
            try:
                value = await self.api.read(reading.register, family)
            except JudoApiError as err:
                _LOGGER.debug("no new value for %s: %s", name, err)
                failed[name] = err
                vain = isinstance(err, JudoApiConnectionError | JudoApiAuthError)
                in_vain = in_vain + 1 if vain else 0
                if in_vain == REQUESTS_IN_VAIN and not answered:
                    # Is the module gone, or is it only about these registers?
                    self._sure = False
                    try:
                        answered = await self._check_unit(attempts=1)
                    except JudoApiError as no_answer:
                        gone = no_answer
                        break
                continue
            in_vain = 0
            new.add(name)
            self._values[name] = (value, time.monotonic())
            self._failed.pop(name, None)
            self._left_out.pop(name, None)
            if name == "software_version":
                self._update_device()
        if gone and not new:
            raise gone
        if not new and not answered:
            # Often there is only one register to read, or none that it knows.
            self._sure = False
            await self._check_unit(attempts=CHECK_ATTEMPTS)
        for name, failure in failed.items():
            if not isinstance(failure, JudoApiAuthError):
                # A module may answer everything empty for a while (rate limit).
                self._leave_out(name, failure, counts=bool(new))
        return new

    def _due(self, name: str, reading: Reading, family: Family) -> bool:
        """Whether a register is read in this cycle."""
        sensor = reading.sensor
        if name == "total" and family.day_source != name:
            sensor = "total_water"
        if reading.register.command not in family.commands or (
            sensor is not None and sensor not in self.async_contexts()
        ):
            return False
        now = time.monotonic()
        if now < self._left_out.get(name, 0):
            return False
        return name not in self._values or (
            now - self._values[name][1] >= reading.interval
        )

    def _leave_out(self, name: str, err: JudoApiError, *, counts: bool) -> None:
        """Do not spend a request per cycle on a register the unit does not know."""
        if name in self._values:
            return
        failed = self._failed[name] = self._failed.get(name, 0) + counts
        unknown = isinstance(err, JudoApiUnsupportedError)
        if unknown or failed >= FAILED_READS:
            _LOGGER.debug("no value for %s from this unit", name)
            self._left_out[name] = time.monotonic() + (DAY if unknown else HOUR)
            del self._failed[name]

    def _count(self, new: set[str], family: Family) -> None:
        """Check the new readings of the counters (see daily.py)."""
        if not self._sure:
            # After a jump nobody has told yet whose counters these are.
            return
        now = dt_util.now()
        for name in new & {"total", "soft"}:
            jumped = self.counters.accept(
                name, self._values[name][0], now, MAX_WATER_L_PER_S, WATER_WIDTH
            )
            if name == family.day_source:
                self.counters.count_day(name, now, jumped=jumped)
            if self.counters.jumped(name):
                # It may be the meter of another unit: ask before it is confirmed.
                self._sure = False

    def _value(self, name: str) -> Any:
        """The last value of a reading, unless it has become too old."""
        if name not in self._values:
            return None
        value, at = self._values[name]
        if time.monotonic() - at > READINGS[name].interval + KEEP_S:
            return None
        return value

    def _cubic_metres(self, name: str) -> float | None:
        litres = self.counters.value(name)
        if litres is None or self._value(name) is None:
            return None
        return litres / 1000

    def _hardness(self) -> int | None:
        """The target hardness, once it is known which unit it is in."""
        value = self._value("target_hardness")
        unit = self._value("hardness_unit")
        if value is None or (unit is None and "hardness_unit" not in self._left_out):
            return None
        return reg.hardness_dh(value, unit)

    def _data(self, family: Family) -> JudoData:
        """What the entities show."""
        salt: reg.Salt | None = self._value("salt")
        minutes: int | None = self._value("operating_minutes")
        day = self.counters.day
        if (
            day is None
            or day.source != family.day_source
            or self._value(family.day_source) is None
        ):
            day = None
        reset = None
        if day is not None:
            reset = (
                dt_util.parse_datetime(day.since)
                if day.since
                else dt_util.start_of_local_day(day.day)
            )
        return JudoData(
            target_hardness=self._hardness(),
            salt_mass_kg=salt.mass_g / 1000 if salt else None,
            salt_range_days=salt.range_days if salt else None,
            salt_warning_days=self._value("salt_warning_days"),
            service_contact=self._value("service_contact"),
            total_water_m3=self._cubic_metres("total"),
            soft_water_m3=self._cubic_metres("soft"),
            daily_water_l=day.litres if day else None,
            daily_reset=reset,
            operating_days=minutes / 1440 if minutes is not None else None,
            installation_date=self._value("installation_date"),
        )

    # --- actions ---

    async def async_act(self, command: str) -> None:
        """Let the unit do something; a failure is reported to the user."""
        try:
            await self._check_unit_for_action()
        except JudoApiError as err:
            raise _user_error("action_not_sent", error=str(err)) from err
        assert self.model is not None  # known once the unit was checked
        if command not in self.model.family.commands:
            # A button from before the unit told its type.
            raise _user_error("unsupported_command", name=self.model.name)
        try:
            await self.api.act(command)
        except JudoApiAuthError as err:
            raise _user_error("invalid_auth") from err
        except (JudoApiUnsupportedError, JudoApiRefusedError) as err:
            raise _user_error("action_failed", error=str(err)) from err
        except JudoApiError as err:
            # It may have been carried out all the same.
            raise _user_error("action_unconfirmed", error=str(err)) from err

    async def _check_unit_for_action(self) -> None:
        """No command goes to another unit; one that closes the water is urgent.

        If the unit was the right one until it stopped answering, the command is
        sent even if nobody tells now who answers.
        """
        known = self.model_confirmed and not self._refused
        try:
            await self._check_unit(
                attempts=1 if known else ATTEMPTS, urgent=True, hourly=False
            )
        except JudoApiError as err:
            if not known:
                raise
            _LOGGER.debug("type and number not checked: %s", err)


async def _ask[T](read: Callable[[], Awaitable[T]], attempts: int) -> T:
    """Read something that everything else depends on, with several attempts."""
    while True:
        try:
            return await read()
        except JudoApiError:
            attempts -= 1
            if not attempts:
                raise


def _user_error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )
