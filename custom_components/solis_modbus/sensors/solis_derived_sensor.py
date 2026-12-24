import decimal
import fractions
import logging
import numbers
from datetime import UTC, datetime

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from custom_components.solis_modbus.const import CONTROLLER, POLL_ID, REGISTER, SLAVE, VALUE
from custom_components.solis_modbus.data.status_mapping import STATUS_MAPPING
from custom_components.solis_modbus.helpers import clock_drift_test, decode_inverter_model, is_correct_controller, register_update_signal, split_s32
from custom_components.solis_modbus.sensors.solis_base_sensor import SolisBaseSensor

_LOGGER = logging.getLogger(__name__)

FLEXIBLE_EXPORT_OFF = "Off"
FLEXIBLE_EXPORT_ACTIVE = "Active"
FLEXIBLE_EXPORT_BLOCKED = "Export Blocked"

# BMS status of battery 1 (34347) and battery 2 (34372). Bits per protocol Ver 3.4;
# the others are reserved.
BMS_STATUS_REGISTERS = frozenset({34347, 34372})
BMS_STATUS_NORMAL = "Normal"
BMS_STATUS_FLAGS = (
    (0, "Charge Prohibited"),
    (1, "Discharge Prohibited"),
    (2, "Forced Charge Requested"),
)

# Wire addresses of DC Voltage 5-15 (doc 3504-3514) on multi-MPPT string inverters;
# MPPT 1-4 use the classic 3021-3028 path.
MULTI_MPPT_VOLTAGE_REGISTERS = frozenset(range(3503, 3514))


def decode_bms_status(value: int) -> str:
    """Text for a BMS status word: the flags that are set, or "Normal"."""
    return ", ".join(text for bit, text in BMS_STATUS_FLAGS if value >> bit & 1) or BMS_STATUS_NORMAL


class SolisDerivedSensor(RestoreSensor, SensorEntity):
    """Representation of a Modbus derived/calculated sensor."""

    def __init__(self, hass: HomeAssistant, sensor: SolisBaseSensor):
        self._hass = hass if hass else sensor.hass
        self.base_sensor = sensor

        self._attr_name = sensor.name
        self._attr_has_entity_name = True
        self._attr_unique_id = sensor.unique_id

        self._register: list[int] = sensor.registrars

        self._device_class = sensor.device_class
        self._unit_of_measurement = sensor.unit_of_measurement
        self._attr_device_class = sensor.device_class
        self._attr_state_class = sensor.state_class
        # Mirror SolisSensor: carry the diagnostic/config entity_category through so
        # derived sensors get categorised like their base sensors (not left uncategorised).
        self._attr_entity_category = sensor.entity_category
        self._attr_native_unit_of_measurement = sensor.unit_of_measurement
        self._attr_available = not sensor.hidden
        self._attr_entity_registry_enabled_default = sensor.enabled and not sensor.hidden

        self.is_added_to_hass = False
        self._state = None
        self._received_values = {}
        self._received_poll: dict[int, int | None] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        state = await self.async_get_last_sensor_data()
        if state:
            value = state.native_value
            # Restore the stored timestamp, never "now": stamping the restart time
            # made Last Clock Adjustment report RTC writes that never happened (#516).
            if self.base_sensor.device_class == SensorDeviceClass.TIMESTAMP and not isinstance(value, datetime):
                value = None
            self._attr_native_value = value
        self.is_added_to_hass = True

        for reg in set(self._register):
            self.async_on_remove(
                async_dispatcher_connect(
                    self._hass,
                    register_update_signal(self.base_sensor.controller, reg),
                    self.handle_modbus_update,
                )
            )

    def _is_dual_battery_sum(self) -> bool:
        """Combined BAT1 + BAT2 sensors, whose sources come from two register groups."""
        return (33139 in self._register and 34278 in self._register) or (33149 in self._register and 34368 in self._register)

    def _sources_from_same_poll(self, poll_id) -> bool:
        """True when every buffered source was read in the poll ``poll_id``.

        BAT1 and BAT2 sit in separate groups, so a failed read of one leaves the
        other's value from an earlier poll in the buffer. Drop such values and wait
        for this poll's reading instead of mixing two polls.
        """
        stale = [reg for reg in self._received_values if self._received_poll.get(reg) != poll_id]
        for reg in stale:
            del self._received_values[reg]
        return not stale

    @callback
    def handle_modbus_update(self, data):
        """Callback when register data is available (per-register dispatcher)."""
        updated_register = int(data.get(REGISTER))
        updated_controller = str(data.get(CONTROLLER))
        updated_controller_slave = int(data.get(SLAVE))

        if not is_correct_controller(self.base_sensor.controller, updated_controller, updated_controller_slave):
            return  # meant for a different sensor/inverter combo

        if updated_register in self._register and self._register[0] in MULTI_MPPT_VOLTAGE_REGISTERS:
            self._handle_mppt_power_update(updated_register, data.get(VALUE))
            return

        # Only process if this register belongs to the sensor
        if updated_register in self._register:
            self._received_values[updated_register] = data.get(VALUE)
            self._received_poll[updated_register] = data.get(POLL_ID)

            # If we haven't received all registers yet, wait
            filtered_registers = {reg for reg in self._register if reg not in (0, 1, 90007)}
            if not all(reg in self._received_values for reg in filtered_registers):
                _LOGGER.debug(f"not all values received yet = {self._received_values}")
                return  # Wait until all registers are received

            ## start
            if 90007 in self._register:
                is_adjusted = clock_drift_test(
                    self.hass,
                    self.base_sensor.controller,
                    self._received_values[33022],
                    self._received_values[33023],
                    self._received_values[33024],
                    self._received_values[33025],
                    self._received_values[33026],
                    self._received_values[33027],
                )
                if is_adjusted:
                    self._attr_available = True
                    self._attr_native_value = datetime.now(UTC)
                    self.schedule_update_ha_state()
                    self._received_values.clear()

            if 90006 in self._register:
                new_value = self.base_sensor.controller.last_modbus_success
                if new_value == 0 or new_value is None:
                    return
                self._attr_available = True
                self._attr_native_value = new_value
                self.schedule_update_ha_state()
                self._received_values.clear()
                return

            new_value = self.base_sensor.get_value

            if 33095 in self._register:
                code = round(self.base_sensor.get_value)
                # Preserve the raw hex code for unmapped faults (matches SolisCloud alarm codes).
                new_value = STATUS_MAPPING.get(code, f"Unknown (0x{code:04X})")

            if 33049 in self._register or 33051 in self._register or 33053 in self._register or 33055 in self._register:
                r1_value = self._received_values[self._register[0]] * self.base_sensor.multiplier
                r2_value = self._received_values[self._register[1]] * self.base_sensor.multiplier
                new_value = round(r1_value * r2_value)

            # String inverter: DC Voltage [n] × DC Current [n] (registers 3021–3028, protocol Ver19)
            if 3021 in self._register or 3023 in self._register or 3025 in self._register or 3027 in self._register:
                r1_value = self._received_values[self._register[0]] * self.base_sensor.multiplier
                r2_value = self._received_values[self._register[1]] * self.base_sensor.multiplier
                new_value = round(r1_value * r2_value)

            if 33079 in self._register or 33080 in self._register or 33081 in self._register or 33082 in self._register:
                active_power = self.base_sensor.convert_value([self._received_values[self._register[0]], self._received_values[self._register[1]]])
                reactive_power = self.base_sensor.convert_value([self._received_values[self._register[2]], self._received_values[self._register[3]]])

                if active_power == 0 or reactive_power == 0:
                    new_value = 1
                else:
                    new_value = round(active_power / ((active_power**2 + reactive_power**2) ** 0.5), 3)

            if 33135 in self._register and len(self._register) == 4:
                registers = self._register.copy()
                self._register = registers[:2]

                # Magnitude only: the sign comes from the direction register 33135.
                # Some firmware (e.g. S6-EH3P) already reports 33149/50 signed, so
                # without abs() the discharge power would come out negative.
                p_value = abs(self.base_sensor.convert_value([self._received_values[registers[0]], self._received_values[registers[1]]]))
                d_w_value = registers[3]
                d_value = self._received_values[registers[2]]

                self._register = registers

                if str(d_value) == str(d_w_value):
                    new_value = round(p_value * 10)
                else:
                    new_value = 0

            if 33135 in self._register and len(self._register) == 3:
                registers = self._register.copy()
                self._register = registers[:2]

                # Magnitude only, as above: signed firmware would otherwise apply the
                # direction twice and read negative both charging and discharging.
                p_value = abs(self.base_sensor.convert_value([self._received_values[registers[0]], self._received_values[registers[1]]]))
                d_value = self._received_values[registers[2]]

                self._register = registers

                # 0 indicated charging, 1 indicated discharging
                if str(d_value) == str(0):
                    new_value = round(p_value * 10) * -1
                else:
                    new_value = round(p_value * 10)

            if 33263 in self._register and len(self._register) == 2:
                new_value = new_value * -1

            if 33263 in self._register and len(self._register) == 3:
                # Meter total active power is positive when exporting; flag 0 = export, 1 = import.
                meter_power = self.base_sensor.convert_value([self._received_values[33263], self._received_values[33264]])
                if meter_power is not None:
                    new_value = max(meter_power if self._register[2] == 0 else -meter_power, 0)

            if 33175 in self._register or 33171 in self._register:
                # 33175 - to grid
                # 33171 - from grid
                to_grid = self._received_values[self._register[0]] * self.base_sensor.multiplier
                from_grid = self._received_values[self._register[1]] * self.base_sensor.multiplier
                new_value = from_grid - to_grid

            if self._is_dual_battery_sum() and not self._sources_from_same_poll(data.get(POLL_ID)):
                return  # wait for the partner reading from the current poll

            if 33139 in self._register and 34278 in self._register:
                # Dual-battery SOC as the Solis app shows it: the plain average of
                # BAT1 (33139) and BAT2 (34278), e.g. 60 % and 42 % -> 51 %. The BMS
                # report no capacity, so this assumes two packs of equal size.
                new_value = round((self._received_values[33139] + self._received_values[34278]) / 2, 1)

            if 33149 in self._register and 34368 in self._register:
                # Total battery power, signed like Battery Power Net: negative charging,
                # positive discharging. The sign comes from each battery's direction
                # register (33135 / 34291: 0 = charging, 1 = discharging), read in the
                # same poll. The power words are taken as a magnitude, so this holds
                # whether the firmware reports 33149/50 and 34368/69 signed or unsigned.
                total = 0
                for high, low, direction in ((33149, 33150, 33135), (34368, 34369, 34291)):
                    power = abs(split_s32([self._received_values[high], self._received_values[low]]))
                    total += -power if int(self._received_values[direction]) == 0 else power
                new_value = total

            if self._register[0] in BMS_STATUS_REGISTERS:
                status = int(self._received_values[self._register[0]])
                if self.base_sensor.is_unreported([status]):
                    # No battery data behind the 0: unknown, not "Normal".
                    self._attr_available = True
                    self._attr_native_value = None
                    self._state = None
                    self.schedule_update_ha_state()
                    self._received_values.clear()
                    return
                new_value = decode_bms_status(status)

            if 43292 in self._register:
                # 0x00AA = Flexible Export on: export follows the 43291 limit instead of 43074.
                switch_value = int(self._received_values[43292])
                export_limit = int(self._received_values[43291])
                if switch_value != 0xAA:
                    new_value = FLEXIBLE_EXPORT_OFF
                elif export_limit == 0:
                    new_value = FLEXIBLE_EXPORT_BLOCKED
                else:
                    new_value = FLEXIBLE_EXPORT_ACTIVE

            # set after
            if 35000 in self._register:
                protocol_version, model_description = decode_inverter_model(new_value)
                # Must be a string: Home Assistant 2026.12+ rejects any other type, and
                # entities read device_info again when their entity ID changes (#600, #601).
                sw_version = f"Protocol {protocol_version}"
                self.base_sensor.controller._sw_version = sw_version
                ## self.base_sensor.controller._model = model_description
                new_value = model_description + f"({sw_version})"
                self._update_device_sw_version(sw_version)

            if isinstance(new_value, (numbers.Number, decimal.Decimal, fractions.Fraction)) or isinstance(new_value, str):
                self._attr_available = True
                self._attr_native_value = new_value
                self._state = new_value
                self.schedule_update_ha_state()  # single update — no redundant re-schedule

            # Clear received values after update
            self._received_values.clear()

    def _handle_mppt_power_update(self, updated_register: int, value) -> None:
        """DC Power [n] = DC Voltage [n] × DC Current [n] (signed) for MPPT 5-15 on multi-MPPT string inverters.

        Both registers come from one block, voltage (3503–3513) before current
        (3533–3543). Only a voltage followed by a current of the same read is
        multiplied: a voltage starts a new pair and drops any older current, and a
        current with no voltage before it is dropped. So a read that misses one of
        the two values never multiplies a fresh value by a stale one.
        """
        voltage_register, current_register = self._register[0], self._register[1]

        if updated_register == voltage_register:
            self._received_values = {voltage_register: value}
            return

        voltage_raw = self._received_values.get(voltage_register)
        self._received_values.clear()
        if updated_register != current_register or voltage_raw is None or value is None:
            return

        current_raw = value - 0x10000 if value >= 0x8000 else value
        new_value = round(voltage_raw * self.base_sensor.multiplier * current_raw * self.base_sensor.multiplier)
        self._attr_available = True
        self._attr_native_value = new_value
        self._state = new_value
        self.schedule_update_ha_state()

    def _update_device_sw_version(self, sw_version: str) -> None:
        """Push the decoded protocol version into the device registry.

        device_info is only read when entities register, at which point the
        35000 register hasn't been polled yet — sw_version would stay "N/A"
        forever without this.
        """
        import homeassistant.helpers.device_registry as dr

        # This entity's own device: looking it up by identifier needs
        # async_get_devices, which older Home Assistant versions don't have.
        if self.device_entry is None:
            return
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get(self.device_entry.id)
        if device and device.sw_version != sw_version:
            dev_reg.async_update_device(device.id, sw_version=sw_version)

    @property
    def device_info(self):
        """Return device info."""
        return self.base_sensor.controller.device_info
