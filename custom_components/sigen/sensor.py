"""Sensor platform for Sigenergy ESS integration."""

from __future__ import annotations
import logging
from datetime import date, timedelta
from time import monotonic
from typing import Any, Optional, cast
from decimal import Decimal, InvalidOperation

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import (  # pylint: disable=syntax-error
    ConfigEntry,
)
from homeassistant.const import (
    CONF_NAME,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .modbusregisterdefinitions import (
    ALARM_CODES,
    ENUM_SENSOR_STATES,
)
from .coordinator import SigenergyDataUpdateCoordinator
from .device_registry_compat import parent_device_info
from .calculated_sensor import (
    SigenergyCalculations as SC,
    SigenergyCalculatedSensors as SCS,
    SigenergyIntegrationSensor,
    SigenergyLifetimeDailySensor,
)
from .static_sensor import StaticSensors as SS
from .static_sensor import COORDINATOR_DIAGNOSTIC_SENSORS # Import the new descriptions
from .common import generate_sigen_entity, generate_device_id, SigenergySensorEntityDescription
from .const import (
    DOMAIN,
    DEVICE_TYPE_PLANT,
    DEVICE_TYPE_INVERTER,
    DEVICE_TYPE_AC_CHARGER,
    DEVICE_TYPE_DC_CHARGER,
    CONF_SLAVE_ID,
    CONF_INVERTER_HAS_DCCHARGER,
)
from .sigen_entity import SigenergyEntity
from .alarm import ALARM_REGISTER_GROUPS, alarm_state_attributes, unknown_alarm_value

_LOGGER = logging.getLogger(__name__)

# Daily energy sensor keys where a transient zero during reconnection should be
# suppressed (reported as unavailable) rather than accepted as valid data.
# These sensors use TOTAL_INCREASING, so a false zero causes phantom energy spikes.
_PROTECTED_DAILY_ENERGY_KEYS = frozenset({
    "plant_daily_pv_energy",
    "plant_daily_battery_charge_energy",
    "plant_daily_battery_discharge_energy",
    "inverter_daily_pv_energy",
    "inverter_ess_daily_charge_energy",
    "inverter_ess_daily_discharge_energy",
})

# Lifetime energy sensor keys where zero is never a legitimate reset after a
# positive reading has been observed. Keep these separate from daily counters:
# daily counters may reset around midnight, while lifetime counters must not.
# These sensors use the total_increasing state class, so a transient zero
# followed by the previous value would add the whole count to the statistics.
_PROTECTED_LIFETIME_ENERGY_KEYS = frozenset({
    "plant_accumulated_pv_energy",
    "plant_accumulated_consumed_energy",
    *(f"plant_smart_load_{index}_total_consumption" for index in range(1, 25)),
    "plant_total_generation_of_third_party_inverter",
    "plant_accumulated_battery_charge_energy",
    "plant_accumulated_battery_discharge_energy",
    "plant_total_charged_energy_of_the_evdc",
    "plant_total_discharged_energy_of_the_evdc",
    "plant_accumulated_grid_import_energy",
    "plant_accumulated_grid_export_energy",
    "plant_total_energy_output_of_oil_fueled_generator",
    "plant_total_charged_energy_of_the_evac",
    "plant_total_generation_of_self_pv",
    "inverter_accumulated_pv_energy",
    "inverter_ess_accumulated_charge_energy",
    "inverter_ess_accumulated_discharge_energy",
    "ac_charger_total_energy_consumed",
    "dc_charger_total_charging_capacity",
    "dc_charger_total_discharging_capacity",
})

# Legitimate midnight resets are allowed within ±20 minutes of 00:00.
_DAILY_RESET_WINDOW = timedelta(minutes=20)

# Until a lifetime counter has shown a positive value since startup, a zero is
# published only after it has persisted this long. Recorder statistics already
# hold the previous total, so a brief zero after a restart would otherwise be
# counted as a meter reset and the whole total counted again when it returns.
_LIFETIME_ZERO_CONFIRM_SECONDS = 300.0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Sigenergy sensor platform."""
    coordinator: SigenergyDataUpdateCoordinator = hass.data[DOMAIN][
        config_entry.entry_id
    ]["coordinator"]
    plant_name = config_entry.data[CONF_NAME]
    entities_to_add = []

    # Helper to add entities to the list
    def add_entities_for_device(device_name, device_conn,
                                entity_descriptions, entity_class, device_type, **kwargs):
        entities_to_add.extend(
            generate_sigen_entity(
                plant_name,
                device_name,
                device_conn,
                coordinator,
                entity_class,
                entity_descriptions,
                device_type,
                **kwargs,
            )
        )

    # Plant Sensors
    add_entities_for_device(None, None, SS.PLANT_SENSORS, SigenergySensor, DEVICE_TYPE_PLANT)
    
    # Add calculated plant sensors (all use regular SigenergySensor class)
    add_entities_for_device(None, None, SCS.PLANT_SENSORS, SigenergySensor, DEVICE_TYPE_PLANT, hass=hass)
    
    # Add lifetime-based daily sensors with the special sensor class
    add_entities_for_device(None, None, SCS.PLANT_LIFETIME_DAILY_SENSORS, SigenergyLifetimeDailySensor, DEVICE_TYPE_PLANT, hass=hass)
    
    add_entities_for_device(None, None, SCS.PLANT_INTEGRATION_SENSORS, SigenergyIntegrationSensor, DEVICE_TYPE_PLANT, hass=hass)
    add_entities_for_device(None, None, list(COORDINATOR_DIAGNOSTIC_SENSORS), CoordinatorDiagnosticSensor, DEVICE_TYPE_PLANT)

    # Inverter and related sensors
    for device_name, device_conn in coordinator.hub.inverter_connections.items():
        add_entities_for_device(device_name, device_conn, SS.INVERTER_SENSORS, SigenergySensor, DEVICE_TYPE_INVERTER)
        add_entities_for_device(device_name, device_conn, SCS.INVERTER_SENSORS, SigenergySensor, DEVICE_TYPE_INVERTER)
        add_entities_for_device(device_name, device_conn, SCS.INVERTER_INTEGRATION_SENSORS, SigenergyIntegrationSensor, DEVICE_TYPE_INVERTER, hass=hass)

        # PV Strings
        inverter_data = (coordinator.data or {}).get("inverters", {}).get(device_name, {})
        pv_string_count = inverter_data.get("inverter_pv_string_count", 0)
        if isinstance(pv_string_count, (int, float)) and pv_string_count > 0:
            for pv_idx in range(1, int(pv_string_count) + 1):
                try:
                    pv_string_name = f"{device_name} PV{pv_idx}"
                    parent_inverter_id = f"{coordinator.hub.config_entry.entry_id}_{generate_device_id(device_name)}"
                    pv_string_id = f"{parent_inverter_id}_pv{pv_idx}"
                    pv_device_info = DeviceInfo(
                        identifiers={(DOMAIN, pv_string_id)},
                        name=pv_string_name,
                        manufacturer="Sigenergy",
                        model="PV String",
                        **parent_device_info(
                            hass,
                            config_entry.entry_id,
                            (DOMAIN, parent_inverter_id),
                        ),
                    )
                    add_entities_for_device(device_name, device_conn, SS.PV_STRING_SENSORS, PVStringSensor, DEVICE_TYPE_INVERTER, hass=hass, device_info=pv_device_info, pv_string_idx=pv_idx)
                    add_entities_for_device(device_name, device_conn, SCS.PV_STRING_SENSORS, PVStringSensor, DEVICE_TYPE_INVERTER, hass=hass, device_info=pv_device_info, pv_string_idx=pv_idx)
                    add_entities_for_device(device_name, device_conn, SCS.PV_INTEGRATION_SENSORS, SigenergyIntegrationSensor, DEVICE_TYPE_INVERTER, hass=hass, device_info=pv_device_info, pv_string_idx=pv_idx)
                except Exception as ex:
                    _LOGGER.exception("Error creating sensors for PV string %d of inverter %s: %s", pv_idx, device_name, ex)

        # DC Charger
        if device_conn.get(CONF_INVERTER_HAS_DCCHARGER, False):
            if "dc charger" not in device_name.lower():
                dc_name = f"{device_name} DC Charger"
            else:
                dc_name = device_name
            parent_inverter_id = f"{coordinator.hub.config_entry.entry_id}_{generate_device_id(device_name)}"
            dc_id = f"{parent_inverter_id}_dc_charger"
            dc_device_info = DeviceInfo(
                identifiers={(DOMAIN, dc_id)},
                name=dc_name,
                manufacturer="Sigenergy",
                model="DC Charger",
                **parent_device_info(
                    hass,
                    config_entry.entry_id,
                    (DOMAIN, parent_inverter_id),
                ),
            )
            add_entities_for_device(device_name, device_conn, SS.DC_CHARGER_SENSORS, SigenergySensor, DEVICE_TYPE_DC_CHARGER, device_info=dc_device_info)

    # AC Charger Sensors
    for ac_charger_name, ac_details in coordinator.hub.ac_charger_connections.items():
        slave_id = ac_details.get(CONF_SLAVE_ID)
        if slave_id is None:
            _LOGGER.warning("Missing slave ID for AC charger '%s', skipping.", ac_charger_name)
            continue
        
        # Combine sensor descriptions for AC chargers
        ac_charger_sensors = SS.AC_CHARGER_SENSORS + SCS.AC_CHARGER_SENSORS
        add_entities_for_device(
            ac_charger_name,
            ac_details,
            ac_charger_sensors,
            SigenergySensor,
            DEVICE_TYPE_AC_CHARGER,
        )

    if entities_to_add:
        async_add_entities(entities_to_add)
        _LOGGER.debug("Added %d sensor entities", len(entities_to_add))
        entity_unique_ids = [entity._attr_unique_id for entity in entities_to_add if hasattr(entity, '_attr_unique_id')]
        _LOGGER.debug("Added sensor entity unique IDs: %s", ", ".join(entity_unique_ids))
        
        # Mark sensors as initialized so calculated sensors can start executing
        coordinator.mark_sensors_initialized()
    else:
        _LOGGER.debug("No sensor entities to add.")


class SigenergySensor(SigenergyEntity, SensorEntity):
    """Representation of a Sigenergy sensor."""

    entity_description: SigenergySensorEntityDescription

    def __init__(
        self,
        coordinator: SigenergyDataUpdateCoordinator,
        description: SensorEntityDescription | SigenergySensorEntityDescription,
        name: str,
        device_type: str,
        device_id: Optional[str] = None,
        device_name: str = "",
        device_info: Optional[DeviceInfo] = None,
        pv_string_idx: Optional[int] = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(
            coordinator=coordinator,
            description=description,
            name=name,
            device_type=device_type,
            device_id=device_id,
            device_name=device_name,
            device_info=device_info,
            pv_string_idx=pv_string_idx,
        )
        self._round_digits = (
            description.round_digits
            if isinstance(description, SigenergySensorEntityDescription)
            else None
        )
        self._last_valid_daily_energy_value: Decimal | None = None
        self._last_valid_daily_energy_date: date | None = None
        self._lifetime_zero_since: float | None = None
        # False while the value shown is held telemetry, not this poll's read.
        self._lifetime_reading_fresh = True

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose translatable alarm details and unrecognised enum values."""
        attributes = super().extra_state_attributes
        key = self.entity_description.key
        if group := ALARM_REGISTER_GROUPS.get(key):
            details = alarm_state_attributes(key, self._get_raw_value(), ALARM_CODES[group])
            if details is not None:
                return {**(attributes or {}), **details}
        enum_states = ENUM_SENSOR_STATES.get(key)
        if enum_states is not None:
            raw_value = self._get_raw_value()
            if raw_value is not None and raw_value not in enum_states:
                # The state is unknown; show the device's value for automations and reports.
                return {**(attributes or {}), "raw_value": raw_value}
        return attributes

    def _is_near_daily_reset(self) -> bool:
        """Return True if within ±20 minutes of midnight (legitimate daily reset window).

        Uses dt_util.now() so the check respects HA's configured timezone, not the OS clock.
        """
        now = dt_util.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        seconds_since_midnight = (now - midnight).total_seconds()
        window = _DAILY_RESET_WINDOW.total_seconds()
        return seconds_since_midnight <= window or seconds_since_midnight >= 86400 - window

    def _apply_energy_zero_guard(self, value: Any) -> Any:
        """Suppress transient zero drops for protected energy sensors.

        Daily counters may legitimately reset around midnight. Lifetime counters
        never legitimately reset after a positive value has been observed, and
        before that a zero is published only once it has persisted.
        """
        key = self.entity_description.key
        is_daily = key in _PROTECTED_DAILY_ENERGY_KEYS
        is_lifetime = key in _PROTECTED_LIFETIME_ENERGY_KEYS
        if not is_daily and not is_lifetime:
            return value
        if value is None:
            if is_lifetime:
                self._lifetime_zero_since = None
            return value
        try:
            decimal_value = Decimal(str(value))
        except (ValueError, TypeError, InvalidOperation):
            return value
        last = self._last_valid_daily_energy_value
        today = dt_util.now().date()
        last_date = self._last_valid_daily_energy_date
        if decimal_value == 0:
            if is_daily and (
                self._is_near_daily_reset()
                or (last_date is not None and last_date < today)
            ):
                self._last_valid_daily_energy_value = decimal_value
                self._last_valid_daily_energy_date = today
                return value
            if last is not None and last > 0:
                _LOGGER.debug(
                    "[%s] Suppressing transient zero (last valid: %s)",
                    self.entity_id,
                    last,
                )
                return None
            if is_lifetime:
                if not self._lifetime_reading_fresh:
                    # A held zero neither starts nor completes confirmation.
                    return None
                now = monotonic()
                if self._lifetime_zero_since is None:
                    self._lifetime_zero_since = now
                if now - self._lifetime_zero_since < _LIFETIME_ZERO_CONFIRM_SECONDS:
                    _LOGGER.debug(
                        "[%s] Holding unconfirmed zero after startup", self.entity_id
                    )
                    return None
                return value
        if decimal_value > 0:
            self._lifetime_zero_since = None
            self._last_valid_daily_energy_value = decimal_value
            self._last_valid_daily_energy_date = today
        return value

    def _decode_alarm_bits(self, value: int, alarm_mapping: dict) -> str:
        """Decode alarm bits into human-readable text."""
        if value is None or value == 0:
            return "No Problem"
            
        active_alarms = [
            desc for bit, desc in alarm_mapping.items() if value & (1 << bit)
        ]
        
        if not active_alarms:
            return "Unknown Alarm"
            
        return ", ".join(active_alarms)

    def _get_raw_value(self) -> Any:
        """Retrieve the raw value from coordinator data for this entity."""
        data = self.coordinator.data or {}
        if self._device_type == DEVICE_TYPE_PLANT:
            return data.get("plant", {}).get(self.entity_description.key)
        if self._device_type == DEVICE_TYPE_INVERTER:
            return data.get("inverters", {}).get(self._device_name, {}).get(self.entity_description.key)
        if self._device_type == DEVICE_TYPE_AC_CHARGER:
            key = self.entity_description.key
            value = data.get("ac_chargers", {}).get(self._device_name, {}).get(key)
            if value is None:
                return data.get("_ac_charger_held", {}).get(self._device_name, {}).get(key)
            return value
        if self._device_type == DEVICE_TYPE_DC_CHARGER:
            return data.get("dc_chargers", {}).get(self._device_name, {}).get(self.entity_description.key)
        return None

    def _restart_lifetime_zero_confirmation_if_missing(self) -> None:
        """Restart zero confirmation when this poll brought no fresh reading.

        A startup zero is confirmed only by readings throughout the window, so
        a failed poll, a missing value or held charger telemetry restarts it.
        """
        key = self.entity_description.key
        if key not in _PROTECTED_LIFETIME_ENERGY_KEYS:
            return
        self._lifetime_reading_fresh = True
        if not self.coordinator.last_update_success:
            self._lifetime_zero_since = None
            return
        if self._device_type == DEVICE_TYPE_AC_CHARGER:
            data = self.coordinator.data or {}
            # Held telemetry is the previous poll's value, not a new reading.
            reading = data.get("ac_chargers", {}).get(self._device_name, {}).get(key)
            self._lifetime_reading_fresh = reading is not None
            if self._device_name in data.get("_ac_chargers_waiting", ()):
                # Early publication while this charger's read is still running:
                # keep the window, but only the finished read can confirm it.
                return
        else:
            reading = self._get_raw_value()
        if reading is None:
            self._lifetime_zero_since = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._restart_lifetime_zero_confirmation_if_missing()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        raw_value = self._get_raw_value()
        if unknown_alarm_value(self.entity_description.key, raw_value):
            return "Unknown Alarm"
        data = self.coordinator.data
        if data is None:
            return None

        if hasattr(self.entity_description, "value_fn") and self.entity_description.value_fn:
            try:
                # Call transformation function, trying 3,2,1 args for compatibility
                fn = self.entity_description.value_fn
                extra_params = {**(getattr(self.entity_description, "extra_params", {}) or {}), "device_name": self._device_name}
                if (
                    self.entity_description.key == "plant_photovoltaic_power"
                    or getattr(self.entity_description, "register_support_scope", None) == "inverters"
                ):
                    extra_params["hub"] = self.hub
                transformed = None
                for args in [(raw_value, data, extra_params), (raw_value, data), (raw_value,)]:
                    try:
                        transformed = fn(*args)
                        break
                    except TypeError:
                        continue

                # Round if needed
                if transformed is not None and self._round_digits is not None:
                    return self._apply_energy_zero_guard(round(Decimal(transformed), self._round_digits))
                return self._apply_energy_zero_guard(transformed)
            except Exception as ex:
                if raw_value is None:
                    _LOGGER.debug("Value function failed for %s because data is missing: %s", self.entity_id, ex)
                else:
                    _LOGGER.error("Error in value_fn for %s: %s", self.entity_id, ex, exc_info=True)
                return None

        # No transformation function, handle raw_value
        if raw_value is None:
            return None

        # Handle special data types
        if self.entity_description.device_class == SensorDeviceClass.TIMESTAMP:
            return SC.epoch_to_datetime(raw_value, data) if raw_value else None

        # Handle alarm codes
        if "alarm" in self.entity_description.key.lower():
            # Handle PCS alarms (plant_general_alarm1/2 and inverter_alarm1/2)
            if self.entity_description.key in ["plant_general_alarm1", "inverter_alarm1"]:
                return self._decode_alarm_bits(raw_value, ALARM_CODES["PCS_ALARM_CODES"])
            elif self.entity_description.key in ["plant_general_alarm2", "inverter_alarm2"]:
                return self._decode_alarm_bits(raw_value, ALARM_CODES["PCS_ALARM_CODES2"])
            # Handle ESS alarms
            elif self.entity_description.key in ["plant_general_alarm3", "inverter_alarm3", "inverter_ess_alarm"]:
                return self._decode_alarm_bits(raw_value, ALARM_CODES["ESS_ALARM_CODES"])
            # Handle Gateway alarms
            elif self.entity_description.key in ["plant_general_alarm4", "inverter_alarm4", "inverter_gateway_alarm"]:
                return self._decode_alarm_bits(raw_value, ALARM_CODES["GATEWAY_ALARM_CODES"])
            # Handle DC Charger alarms
            elif self.entity_description.key in ["plant_general_alarm5", "inverter_alarm5", "inverter_dc_charger_alarm"]:
                return self._decode_alarm_bits(raw_value, ALARM_CODES["DC_CHARGER_ALARM_CODES"])
            # Modbus v2.8 - Handle new plant alarms
            elif self.entity_description.key == "plant_general_alarm6":
                return self._decode_alarm_bits(raw_value, ALARM_CODES["PLANT_ALARM_CODES6"])
            elif self.entity_description.key == "plant_general_alarm7":
                return self._decode_alarm_bits(raw_value, ALARM_CODES["PLANT_ALARM_CODES7"])
            # Handle AC Charger alarms
            elif self.entity_description.key == "ac_charger_alarm1":
                return self._decode_alarm_bits(raw_value, ALARM_CODES["AC_CHARGER_ALARM_CODES1"])
            elif self.entity_description.key == "ac_charger_alarm2":
                return self._decode_alarm_bits(raw_value, ALARM_CODES["AC_CHARGER_ALARM_CODES2"])
            elif self.entity_description.key == "ac_charger_alarm3":
                return self._decode_alarm_bits(raw_value, ALARM_CODES["AC_CHARGER_ALARM_CODES3"])

        # Handle enums. An unrecognised value reports as unknown, because an
        # enum sensor may only report one of its declared options.
        enum_states = ENUM_SENSOR_STATES.get(self.entity_description.key)
        if enum_states is not None:
            state = enum_states.get(raw_value)
            if state is None:
                _LOGGER.debug("Unrecognised value %s for %s", raw_value, self.entity_id)
            return state

        if self._round_digits is not None:
            try:
                return self._apply_energy_zero_guard(round(Decimal(raw_value), self._round_digits))
            except (TypeError, ValueError, InvalidOperation):
                _LOGGER.warning("Could not round direct value for %s: %s", self.entity_id, raw_value)

        return self._apply_energy_zero_guard(raw_value)


class PVStringSensor(SigenergySensor):
    """Representation of a PV String sensor."""

    def __init__(
        self,
        coordinator: SigenergyDataUpdateCoordinator,
        description: SigenergySensorEntityDescription,
        name: str,
        device_type: str,
        device_id: Optional[str] = None,
        device_name: str = "",
        device_info: Optional[DeviceInfo] = None,
        pv_string_idx: Optional[int] = None,
    ) -> None:
        super().__init__(
            coordinator=coordinator,
            description=description,
            name=name,
            device_type=device_type,
            device_id=device_id,
            device_name=device_name,
            device_info=device_info,
            pv_string_idx=pv_string_idx,
        )

    @property
    def available(self) -> bool:
        """Return if PV String entity is available based on parent inverter."""
        return (
            super().available and
            self._device_name in (self.coordinator.data or {}).get("inverters", {})
        )

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if not self.available or self.coordinator.data is None:
            return None

        inverter_data = self.coordinator.data.get("inverters", {}).get(self._device_name, {})
        
        if hasattr(self.entity_description, "value_fn") and self.entity_description.value_fn:
            try:
                return self.entity_description.value_fn(
                    None,
                    self.coordinator.data,
                    getattr(self.entity_description, "extra_params", {}),
                )
            except Exception as ex:
                _LOGGER.error("Error in PVStringSensor value_fn for %s: %s", self.entity_id, ex)
                return None
        
        data_key = f"inverter_pv{self._pv_string_idx}_{self.entity_description.key}"
        value = inverter_data.get(data_key)

        if value is None:
            return None
            
        try:
            return Decimal(value)
        except (ValueError, TypeError):
            return value


class CoordinatorDiagnosticSensor(SigenergyEntity, SensorEntity):
    """Representation of a Sigenergy coordinator diagnostic sensor."""

    # Explicitly type entity_description for this class
    entity_description: SigenergySensorEntityDescription

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        coordinator = cast(SigenergyDataUpdateCoordinator, self.coordinator)
        key = self.entity_description.key
        
        try:
            if key == "modbus_max_data_fetch_time":
                value = coordinator.largest_update_interval
            else:
                value = coordinator.latest_fetch_time
            
            return float(value) if value is not None else None
        except (TypeError, ValueError) as e:
            _LOGGER.warning("Could not calculate value for %s: %s", self.entity_id, e)
            return None
        except Exception as e:
            _LOGGER.exception("Unexpected error in CoordinatorDiagnosticSensor for %s: %s", self.entity_id, e)
            return None

