import logging
from datetime import UTC, datetime, timedelta

from homeassistant.components.sensor import RestoreSensor, SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from custom_components.solis_modbus.const import CONTROLLER, REGISTER, SLAVE, VALUE
from custom_components.solis_modbus.data.enums import InverterType, PollSpeed
from custom_components.solis_modbus.helpers import cache_get, is_correct_controller, register_update_signal
from custom_components.solis_modbus.sensors.solis_base_sensor import SolisBaseSensor

_LOGGER = logging.getLogger(__name__)
_WATCHDOG_TIMEOUT_MIN = 10


class SolisSensor(RestoreSensor, SensorEntity):
    """Representation of a Modbus sensor."""

    def __init__(self, hass: HomeAssistant, sensor: SolisBaseSensor):
        self._hass = hass
        self.base_sensor = sensor

        self._attr_name = sensor.name
        self._attr_has_entity_name = True
        self._attr_unique_id = sensor.unique_id

        self._register: list[int] = sensor.registrars

        self._device_class = sensor.device_class
        self._unit_of_measurement = sensor.unit_of_measurement
        self._attr_device_class = sensor.device_class
        self._attr_state_class = sensor.state_class
        # A lifetime counter never returns to 0: a 0 comes from a blank register
        # image and would be recorded as a meter reset (issue #540). Periodic
        # counters (today, month, ...) do reset to 0, so they aren't held.
        self._is_lifetime_counter = sensor.state_class == SensorStateClass.TOTAL_INCREASING and "total" in (sensor.unique_id or "")
        self._attr_native_unit_of_measurement = sensor.unit_of_measurement
        self._attr_available = not sensor.hidden and sensor.enabled
        # Don't register hidden/disabled sensors as enabled entities — otherwise
        # they clutter the UI and recorder as permanently-unavailable entities.
        self._attr_entity_registry_enabled_default = sensor.enabled and not sensor.hidden
        self._attr_entity_category = sensor.entity_category
        self._attr_suggested_display_precision = self.decimal_count(sensor.multiplier)

        self.is_added_to_hass = False
        self._state = None
        self._received_values = {}
        self.poll_speed = sensor.poll_speed

        # Watchdog parameters
        self._last_update = datetime.now(UTC).astimezone()
        self._update_timeout = timedelta(
            minutes=_WATCHDOG_TIMEOUT_MIN,
            seconds=self.base_sensor.controller.poll_speed.get(sensor.poll_speed, 0),
        )

    def decimal_count(self, number: float) -> int | None:
        """Returns the number of decimal places in a given number."""
        if self.device_class is None:
            return None
        if number == int(number):  # Whole number
            return 0

        str_number = str(number).rstrip("0")  # Convert to string and remove trailing zeros
        decimal_part = str_number.split(".")[-1]  # Get the decimal part

        return len(decimal_part)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        state = await self.async_get_last_sensor_data()
        if state:
            self._attr_native_value = state.native_value
        if not self.base_sensor.enabled:
            self._attr_available = False
        self.is_added_to_hass = True

        for reg in set(self._register):
            self.async_on_remove(
                async_dispatcher_connect(
                    self._hass,
                    register_update_signal(self.base_sensor.controller, reg),
                    self.handle_modbus_update,
                )
            )

    @callback
    def handle_modbus_update(self, data):
        """Callback when register data is available (per-register dispatcher)."""
        updated_register = int(data.get(REGISTER))
        updated_controller = str(data.get(CONTROLLER))
        updated_controller_slave = int(data.get(SLAVE))

        if not is_correct_controller(self.base_sensor.controller, updated_controller, updated_controller_slave):
            return  # meant for a different sensor/inverter combo

        if not self.base_sensor.enabled:
            return

        if updated_register in self._register:
            # Causes issues with grid inverters going offline, and messing up energy dashboard
            if self.base_sensor.controller.inverter_config.type == InverterType.GRID and 3014 == updated_register:
                if cache_get(self.hass, self.base_sensor.controller, 3043) == 2:
                    self._attr_native_value = 0
                    self.schedule_update_ha_state()
                    self._last_update = datetime.now(UTC).astimezone()
                    return

            updated_value = int(data.get(VALUE))
            self._received_values[updated_register] = updated_value

            # If we haven't received all registers yet, wait
            if not all(reg in self._received_values for reg in self._register):
                _LOGGER.debug("not all values received yet = %s", self._received_values)
                return

            values = [self._received_values[reg] for reg in self._register]
            if None in values:
                problematic_regs = {reg: self._received_values.get(reg) for reg in self._register if self._received_values.get(reg) is None}
                if problematic_regs:
                    _LOGGER.debug(f"⚠️ Problematic values received in registrars: {problematic_regs}, skipping update")
                    return

            new_value = self.base_sensor.convert_value(values)
            # Clear received values after update
            self._received_values.clear()

            if new_value == 0 and self._is_lifetime_counter and self._attr_native_value:
                _LOGGER.debug("Ignoring a drop to 0 of lifetime counter %s; keeping %s", self._attr_unique_id, self._attr_native_value)
                return

            if self.base_sensor.is_unreported(values):
                # After the counter check, so a gap doesn't forget the count and let a stray 0 in.
                # The register was read fine, so the entity is available with an unknown value.
                self._attr_native_value = None
                self._attr_available = True
                self._last_update = datetime.now(UTC).astimezone()
                self.schedule_update_ha_state()
                return

            # Update state if valid value exists
            if new_value is not None:
                self._attr_native_value = new_value
                self._attr_available = True
                self._last_update = datetime.now(UTC).astimezone()
                self.schedule_update_ha_state()

    async def async_update(self):
        """Fallback-Check: If no update for more than _WATCHDOG_TIMEOUT_MIN minutes, set values to 0 or unavailable"""
        now = datetime.now(UTC).astimezone()
        if (now - self._last_update > self._update_timeout) and self.poll_speed != PollSpeed.ONCE:
            _LOGGER.debug(f"⚠️ No Modbus update for sensor {self._attr_name} in over {_WATCHDOG_TIMEOUT_MIN} minutes. Setting to 0.")
            # self._attr_native_value = 0
            self._attr_available = False  # Set attribute unavailable (if desired)
            self.schedule_update_ha_state()

    @property
    def device_info(self):
        """Return device info."""
        return self.base_sensor.controller.device_info
