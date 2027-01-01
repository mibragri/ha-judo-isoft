"""Sensor entities for JUDO."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    Platform,
    UnitOfMass,
    UnitOfTime,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .cloud_coordinator import JudoCloudCoordinator
from .commissioning import days_in_service, parse_date
from .const import (
    CONF_CLOUD_USER,
    CONF_COMMISSIONING_DATE,
    REG_SALT,
    REG_SALT_WARNING_DAYS,
    REG_SERVICE_CONTACT,
    REG_TARGET_HARDNESS,
    STATUS_OPTIONS,
)
from .coordinator import JudoConfigEntry, JudoCoordinator, JudoData
from .entity import JudoEntity, JudoEntityBase, async_follow_model
from .models import PRO, PRO_XL, SOFTWELL, Family
from .removed import async_entity_is_back, async_remove_entity

# Values come from the coordinators; nothing is fetched per entity.
PARALLEL_UPDATES = 0

DEGREES_DH = "°dH"


@dataclass(kw_only=True, frozen=True)
class JudoSensorDescription(SensorEntityDescription):
    """Describes a sensor that the module has the value for."""

    value_fn: Callable[[JudoData], StateType | date]
    last_reset_fn: Callable[[JudoData], datetime | None] | None = None
    # Without this command the unit has no such value; None: every unit has it.
    command: str | None = None
    # Counter that feeds statistics: its key in counters.Counters and the factor
    # from the published value to the raw reading. Its last state seeds the
    # plausibility check after a restart without stored counters.
    counter: str | None = None
    scale: int = 1


@dataclass(kw_only=True, frozen=True)
class JudoCloudSensorDescription(SensorEntityDescription):
    """Describes a sensor that only myjudo.eu has the value for."""

    value_fn: Callable[[JudoCloudCoordinator], StateType]
    # Units that have no such value, as far as is known. That a Softwell tells its
    # flow where an i-soft does is not confirmed: JUDO's app does not show it there.
    not_for: frozenset[Family] = frozenset()
    counter: str | None = None


@dataclass(kw_only=True, frozen=True)
class JudoOwnDateDescription(SensorEntityDescription):
    """Describes a sensor that follows from the date the user entered."""

    value_fn: Callable[[date], StateType | date]


SENSORS: tuple[JudoSensorDescription, ...] = (
    JudoSensorDescription(
        key="target_hardness",
        translation_key="target_hardness",
        native_unit_of_measurement=DEGREES_DH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        command=REG_TARGET_HARDNESS,
        value_fn=lambda d: d.target_hardness,
    ),
    JudoSensorDescription(
        # What is left; the key is from a time when it was taken for the capacity.
        key="salt_storage_mass",
        translation_key="salt_storage_mass",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        command=REG_SALT,
        value_fn=lambda d: d.salt_mass_kg,
    ),
    JudoSensorDescription(
        key="salt_range",
        translation_key="salt_range",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        command=REG_SALT,
        value_fn=lambda d: d.salt_range_days,
    ),
    JudoSensorDescription(
        key="salt_warning_threshold",
        translation_key="salt_warning_threshold",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        command=REG_SALT_WARNING_DAYS,
        value_fn=lambda d: d.salt_warning_days,
    ),
    JudoSensorDescription(
        key="service_contact",
        translation_key="service_contact",
        entity_category=EntityCategory.DIAGNOSTIC,
        # Rarely entered on the unit, and may be a person's number.
        entity_registry_enabled_default=False,
        command=REG_SERVICE_CONTACT,
        value_fn=lambda d: d.service_contact,
    ),
    JudoSensorDescription(
        key="total_water",
        translation_key="total_water",
        counter="total",
        scale=1000,
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda d: d.total_water_m3,
    ),
    JudoSensorDescription(
        key="soft_water",
        translation_key="soft_water",
        counter="soft",
        scale=1000,
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda d: d.soft_water_m3,
    ),
    JudoSensorDescription(
        key="operating_time",
        translation_key="operating_time",
        # What the unit counts; on some it started later than the unit itself.
        device_class=SensorDeviceClass.DURATION,
        # Days natively, so installations that had the text sensor show days too.
        native_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.operating_days,
    ),
    JudoSensorDescription(
        key="daily_water",
        translation_key="daily_water",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        # Counted from a water counter; last_reset marks the start of the day,
        # so the first value after midnight is added to the statistics in full.
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: d.daily_water_l,
        last_reset_fn=lambda d: d.daily_reset,
    ),
)


# The device's own date, which is not reliable.
DEVICE_DATE = JudoSensorDescription(
    key="installation_date",
    translation_key="installation_date",
    device_class=SensorDeviceClass.DATE,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
    value_fn=lambda d: d.installation_date,
)
# With the date the user entered instead.
OWN_DATE_SENSORS: tuple[JudoOwnDateDescription, ...] = (
    JudoOwnDateDescription(
        key="installation_date",
        translation_key="installation_date",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda commissioned: commissioned,
    ),
    JudoOwnDateDescription(
        key="days_in_service",
        translation_key="days_in_service",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        value_fn=lambda commissioned: days_in_service(
            commissioned, dt_util.now().date()
        ),
    ),
)

_PRO = frozenset({PRO, PRO_XL})
CLOUD_SENSORS: tuple[JudoCloudSensorDescription, ...] = (
    JudoCloudSensorDescription(
        key="live_flow",
        translation_key="live_flow",
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        native_unit_of_measurement=UnitOfVolumeFlowRate.LITERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        not_for=_PRO,
        value_fn=lambda c: c.data.live_flow_l_per_h,
    ),
    JudoCloudSensorDescription(
        key="input_hardness",
        translation_key="input_hardness",
        native_unit_of_measurement=DEGREES_DH,
        state_class=SensorStateClass.MEASUREMENT,
        not_for=_PRO,
        value_fn=lambda c: c.data.input_hardness_dh,
    ),
    JudoCloudSensorDescription(
        key="regeneration_count",
        translation_key="regeneration_count",
        counter="regenerations",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        # Checked like the water counters, see counters.Counters.
        value_fn=lambda c: c.unit.counters.value("regenerations"),
    ),
    JudoCloudSensorDescription(
        key="battery_backup",
        translation_key="battery_backup",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        not_for=frozenset({SOFTWELL}),
        value_fn=lambda c: c.data.battery_percent,
    ),
    JudoCloudSensorDescription(
        key="days_until_maintenance",
        translation_key="days_until_maintenance",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        not_for=_PRO,
        value_fn=lambda c: c.data.days_until_maintenance,
    ),
    JudoCloudSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        not_for=_PRO,
        value_fn=lambda c: c.data.status,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of a config entry."""
    unit, cloud = entry.runtime_data.unit, entry.runtime_data.cloud
    commissioned = parse_date(entry.options.get(CONF_COMMISSIONING_DATE))
    if commissioned is not None:
        async_add_entities(
            JudoOwnDateSensor(unit, desc, commissioned) for desc in OWN_DATE_SENSORS
        )
        async_entity_is_back(hass, entry, Platform.SENSOR, "days_in_service")
    else:
        async_remove_entity(hass, entry, Platform.SENSOR, "days_in_service")

    def create(desc: JudoSensorDescription) -> JudoSensor:
        return (JudoCounterSensor if desc.counter else JudoSensor)(unit, desc)

    async_follow_model(
        hass,
        entry,
        Platform.SENSOR,
        SENSORS if commissioned is not None else (*SENSORS, DEVICE_DATE),
        lambda desc, family: desc.command is None or desc.command in family.commands,
        create,
        async_add_entities,
    )
    if cloud is not None:
        async_follow_model(
            hass,
            entry,
            Platform.SENSOR,
            CLOUD_SENSORS,
            lambda desc, family: family not in desc.not_for,
            lambda desc: (JudoCloudCounterSensor if desc.counter else JudoCloudSensor)(
                cloud, desc
            ),
            async_add_entities,
        )
    elif not entry.data.get(CONF_CLOUD_USER):
        for cloud_desc in CLOUD_SENSORS:
            async_remove_entity(hass, entry, Platform.SENSOR, cloud_desc.key)


class JudoSensor(JudoEntity, SensorEntity):
    """A value of the unit."""

    entity_description: JudoSensorDescription

    def __init__(
        self, coordinator: JudoCoordinator, description: JudoSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        # Tells the coordinator which values are wanted: entities that are
        # disabled never subscribe.
        self.coordinator_context = description.key
        if description.key == "total_water" and coordinator.model is not None:
            # A Softwell has the register, but answers it with 0.
            self._attr_entity_registry_enabled_default = (
                coordinator.model.family != SOFTWELL
            )

    @property
    def native_value(self) -> StateType | date:
        """The current value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def last_reset(self) -> datetime | None:
        """Start of the current count, for the daily consumption."""
        fn = self.entity_description.last_reset_fn
        if fn is None or self.coordinator.data is None:
            return None
        return fn(self.coordinator.data)


class JudoCloudSensor(JudoEntityBase[JudoCloudCoordinator], SensorEntity):
    """A value from myjudo.eu; unavailable when that fails, not when the module does."""

    entity_description: JudoCloudSensorDescription

    def __init__(
        self, coordinator: JudoCloudCoordinator, description: JudoCloudSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, coordinator.unit, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> StateType:
        """The current value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator)


class JudoOwnDateSensor(JudoEntity, SensorEntity):
    """A value that follows from the user's date, whether the module answers or not."""

    entity_description: JudoOwnDateDescription
    _always_available = True

    def __init__(
        self,
        coordinator: JudoCoordinator,
        description: JudoOwnDateDescription,
        commissioned: date,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._commissioned = commissioned

    async def async_added_to_hass(self) -> None:
        """Count a new day also while the module does not answer."""
        await super().async_added_to_hass()

        @callback
        def new_day(_now: datetime) -> None:
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_time_change(self.hass, new_day, hour=0, minute=0, second=0)
        )

    @property
    def native_value(self) -> StateType | date:
        """The current value."""
        return self.entity_description.value_fn(self._commissioned)


class _CounterMixin(RestoreSensor):
    """A counter that feeds statistics; its last value survives restarts."""

    async def _seed(self, unit: JudoCoordinator, key: str, scale: int) -> None:
        """Hand the last published native value to the plausibility check.

        The native value, not the state: the state is in the user's display
        unit (litres or gallons instead of m³).
        """
        last_state = await self.async_get_last_state()
        last = await self.async_get_last_sensor_data()
        if last_state is None or last is None:
            return
        unit_of_measurement = self.entity_description.native_unit_of_measurement
        if last.native_unit_of_measurement != unit_of_measurement:
            return
        native = last.native_value
        # The sensors publish numbers; an unknown state is stored as None.
        if not isinstance(native, (int, float)):
            return
        if (value := round(native * scale)) > 0:
            unit.counters.seed(key, value, last_state.last_updated.timestamp())


class JudoCounterSensor(JudoSensor, _CounterMixin):
    """A water counter."""

    async def async_added_to_hass(self) -> None:
        """Seed the plausibility check."""
        await super().async_added_to_hass()
        desc = self.entity_description
        assert desc.counter is not None  # only then this class is used
        await self._seed(self.coordinator, desc.counter, desc.scale)


class JudoCloudCounterSensor(JudoCloudSensor, _CounterMixin):
    """The number of regenerations."""

    async def async_added_to_hass(self) -> None:
        """Seed the plausibility check."""
        await super().async_added_to_hass()
        desc = self.entity_description
        assert desc.counter is not None  # only then this class is used
        await self._seed(self.coordinator.unit, desc.counter, 1)
