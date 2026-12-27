"""Sensors for the Salus RT310i thermostat."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SalusConfigEntry
from .const import (
    ATTR_FROST_TEMP,
    ATTR_RELAY,
    ATTR_RSSI,
    ATTR_SETPOINT,
)
from .coordinator import SalusState
from .entity import SalusEntity

PARALLEL_UPDATES = 0


def _temperature(name: str) -> Callable[[SalusState], float | None]:
    def read(state: SalusState) -> float | None:
        raw = state.number(name)
        return None if raw is None else raw / 100

    return read


def _heating_rate(state: SalusState) -> int | None:
    if state.value(ATTR_RELAY) == "":
        return None
    return 100 if state.flag(ATTR_RELAY) else 0


def _rssi(state: SalusState) -> int | None:
    try:
        return int(state.value(ATTR_RSSI).split()[0])
    except (IndexError, ValueError):
        return None


@dataclass(frozen=True, kw_only=True)
class SalusSensorDescription(SensorEntityDescription):
    value_fn: Callable[[SalusState], float | int | datetime | None]


SENSORS: tuple[SalusSensorDescription, ...] = (
    SalusSensorDescription(
        key="room_temperature",
        translation_key="room_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=lambda state: state.room_temperature,
    ),
    SalusSensorDescription(
        key="target_temperature",
        translation_key="target_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        value_fn=_temperature(ATTR_SETPOINT),
    ),
    # The relay as a number: long-term statistics only cover numeric sensors, and
    # their hourly mean is then the share of the hour spent heating.
    SalusSensorDescription(
        key="heating_rate",
        translation_key="heating_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=_heating_rate,
    ),
    SalusSensorDescription(
        key="frost_protection_temperature",
        translation_key="frost_protection_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_temperature(ATTR_FROST_TEMP),
    ),
    SalusSensorDescription(
        key="signal_strength",
        translation_key="signal_strength",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_rssi,
    ),
    SalusSensorDescription(
        key="last_report",
        translation_key="last_report",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.last_report,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SalusConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities(
        SalusSensor(coordinator, description)
        for coordinator in entry.runtime_data.coordinators
        for description in SENSORS
    )


class SalusSensor(SalusEntity, SensorEntity):
    entity_description: SalusSensorDescription

    def __init__(self, coordinator, description: SalusSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | int | datetime | None:
        return self.entity_description.value_fn(self.coordinator.data)
