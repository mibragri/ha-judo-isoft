"""Sensor entities for JUDO."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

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
    UnitOfMass,
    UnitOfTime,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .const import STATUS_OPTIONS
from .coordinator import JudoConfigEntry, JudoCoordinator, JudoData
from .entity import JudoEntity

# Values come from the coordinator; nothing is fetched per entity.
PARALLEL_UPDATES = 0

DEGREES_DH = "°dH"


@dataclass(kw_only=True, frozen=True)
class JudoSensorDescription(SensorEntityDescription):
    """Describes a JUDO sensor."""

    value_fn: Callable[[JudoData], StateType | date | datetime]
    last_reset_fn: Callable[[JudoData], datetime | None] | None = None
    # Value comes from the optional cloud relay: unavailable when it fails.
    cloud: bool = False
    # Counter that feeds statistics: its ledger key in the coordinator and the
    # factor from the published value to the raw reading. Its last state seeds
    # the plausibility check after a restart without stored counters.
    counter: str | None = None
    scale: int = 1


def _installation_date(data: JudoData) -> date | None:
    """The date the user entered wins over the device's own, unreliable one."""
    if data.commissioning_date is not None:
        return data.commissioning_date
    if data.installation_date is None:
        return None
    return dt_util.as_local(data.installation_date).date()


SENSORS: tuple[JudoSensorDescription, ...] = (
    JudoSensorDescription(
        key="target_hardness",
        translation_key="target_hardness",
        native_unit_of_measurement=DEGREES_DH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.target_hardness,
    ),
    JudoSensorDescription(
        key="salt_storage_mass",
        translation_key="salt_storage_mass",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.salt_storage_mass_kg,
    ),
    JudoSensorDescription(
        key="salt_range",
        translation_key="salt_range",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.salt_range_days,
    ),
    JudoSensorDescription(
        key="salt_warning_threshold",
        translation_key="salt_warning_threshold",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.salt_warning_days,
    ),
    JudoSensorDescription(
        key="service_contact",
        translation_key="service_contact",
        entity_category=EntityCategory.DIAGNOSTIC,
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
        # Device counter whose meaning depends on the model (see README).
        device_class=SensorDeviceClass.DURATION,
        # Days natively, so installations that had the text sensor show days too.
        native_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: (
            None if d.operating_minutes is None else d.operating_minutes / 1440
        ),
    ),
    JudoSensorDescription(
        key="daily_water",
        translation_key="daily_water",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        # Counted from the total counter; last_reset marks the start of the day,
        # so the first value after midnight is added to the statistics in full.
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: d.daily_total_l,
        last_reset_fn=lambda d: d.daily_reset,
    ),
    JudoSensorDescription(
        key="installation_date",
        translation_key="installation_date",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_installation_date,
    ),
)

# Only added when the user has entered a commissioning date.
COMMISSIONING_SENSORS: tuple[JudoSensorDescription, ...] = (
    JudoSensorDescription(
        key="days_in_service",
        translation_key="days_in_service",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        value_fn=lambda d: d.days_in_service,
    ),
)

# Sensors that depend on the cloud relay (myjudo.eu). Only added when cloud
# credentials are configured.
CLOUD_SENSORS: tuple[JudoSensorDescription, ...] = (
    JudoSensorDescription(
        key="live_flow",
        translation_key="live_flow",
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        native_unit_of_measurement=UnitOfVolumeFlowRate.LITERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        cloud=True,
        value_fn=lambda d: d.live_flow_l_per_h,
    ),
    JudoSensorDescription(
        key="input_hardness",
        translation_key="input_hardness",
        native_unit_of_measurement=DEGREES_DH,
        state_class=SensorStateClass.MEASUREMENT,
        cloud=True,
        value_fn=lambda d: d.input_hardness_dh,
    ),
    JudoSensorDescription(
        key="regeneration_count",
        translation_key="regeneration_count",
        counter="regenerations",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        cloud=True,
        value_fn=lambda d: d.regeneration_count,
    ),
    JudoSensorDescription(
        key="battery_backup",
        translation_key="battery_backup",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        cloud=True,
        value_fn=lambda d: d.battery_backup_percent,
    ),
    JudoSensorDescription(
        key="days_until_maintenance",
        translation_key="days_until_maintenance",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        cloud=True,
        value_fn=lambda d: d.days_until_maintenance,
    ),
    JudoSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        cloud=True,
        value_fn=lambda d: d.status,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JudoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of a config entry."""
    coordinator = entry.runtime_data
    descriptions = list(SENSORS)
    if coordinator.commissioning_date is not None:
        descriptions.extend(COMMISSIONING_SENSORS)
    else:
        # Without the user's date only the device's unreliable one is left.
        descriptions = [
            replace(desc, entity_registry_enabled_default=False)
            if desc.key == "installation_date"
            else desc
            for desc in descriptions
        ]
    if coordinator.cloud is not None:
        descriptions.extend(CLOUD_SENSORS)
    async_add_entities(
        (JudoCounterSensor if desc.counter else JudoSensor)(coordinator, desc)
        for desc in descriptions
    )


class JudoSensor(JudoEntity, SensorEntity):
    """A value of the unit."""

    entity_description: JudoSensorDescription

    def __init__(
        self, coordinator: JudoCoordinator, description: JudoSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Cloud values are unavailable while the cloud relay fails."""
        available = super().available
        data = self.coordinator.data
        if not available or not self.entity_description.cloud or data is None:
            return available
        return data.cloud_available

    @property
    def native_value(self) -> StateType | date | datetime:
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


class JudoCounterSensor(JudoSensor, RestoreSensor):
    """A counter that feeds statistics; its last value survives restarts."""

    async def async_added_to_hass(self) -> None:
        """Hand the last published native value to the plausibility check.

        The native value, not the state: the state is in the user's display
        unit (litres or gallons instead of m³).
        """
        await super().async_added_to_hass()
        desc = self.entity_description
        last_state = await self.async_get_last_state()
        last = await self.async_get_last_sensor_data()
        if last_state is None or last is None or desc.counter is None:
            return
        if last.native_unit_of_measurement != desc.native_unit_of_measurement:
            return
        native = last.native_value
        if not isinstance(native, (int, float, Decimal, str)):
            return
        try:
            value = round(float(native) * desc.scale)
        except ValueError:  # "unknown" or "unavailable"
            return
        if value > 0:
            self.coordinator.seed_counter(
                desc.counter, value, last_state.last_updated.timestamp()
            )
