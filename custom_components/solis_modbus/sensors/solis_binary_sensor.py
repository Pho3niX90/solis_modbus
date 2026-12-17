import logging
import time
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity

from custom_components.solis_modbus import ModbusController
from custom_components.solis_modbus.const import CONTROLLER, MODBUS_ILLEGAL_DATA_ADDRESS, REGISTER, SLAVE, VALUE
from custom_components.solis_modbus.helpers import (
    cache_get,
    cache_save,
    get_bit_bool,
    is_correct_controller,
    register_update_signal,
    set_bit,
    tou_v2_active,
    unique_id_generator_binary,
)
from custom_components.solis_modbus.modbus_controller import WRITE_MAX_AGE

_LOGGER = logging.getLogger(__name__)


class SolisBinaryEntity(RestoreEntity, SwitchEntity):
    def __init__(self, hass, modbus_controller, entity_definition):
        self._hass = hass
        self._modbus_controller: ModbusController = modbus_controller
        self._register: int = entity_definition.get("register", entity_definition.get("read_register")) + entity_definition.get("offset", 0)
        write_register = entity_definition.get("write_register", None)
        self._write_register: int = self._register if write_register is None else write_register + entity_definition.get("offset", 0)
        self._bit_position = entity_definition.get("bit_position", None)
        self._conflicts_with = entity_definition.get("conflicts_with", None)
        self._requires = entity_definition.get("requires", None)
        self._requires_any = entity_definition.get("requires_any", None)
        self._on_value = entity_definition.get("on_value", None)
        self._off_value = entity_definition.get("off_value", None)
        self._inverted = entity_definition.get("inverted", None)
        self._attr_unique_id = unique_id_generator_binary(modbus_controller, self._register, self._bit_position, self._on_value)
        self._attr_name = entity_definition["name"]
        self._attr_has_entity_name = True
        self._attr_entity_registry_enabled_default = entity_definition.get("registry_enabled", True)
        self._attr_available = False
        # Keep-alive: RC-style registers (e.g. 44280 PV shutdown) self-revert after
        # the RC timeout (43282) — while ON, the bit is re-written inside that
        # window. Fail-safe by design: if HA dies, the inverter reverts on its own.
        self._keep_alive = entity_definition.get("keep_alive", False)
        self._keep_alive_unsub = None
        # When the next refresh is due (monotonic), None when no keep-alive is running.
        # Survives removal: Home Assistant removes and re-adds this same instance when
        # its entity ID changes, and the refresh has to carry on from where it was.
        self._keep_alive_due: float | None = None
        self._keep_alive_paused = False
        self._keep_alive_run = 0  # changes when the keep-alive is started or ended
        self._tou_v1 = entity_definition.get("tou_v1", False)
        # Split read/write switches (string 3089 feedback / 3069 control): some models
        # never fill the feedback register (#538), so fall back to reading the control
        # register itself. Disabled only if the inverter rejects that address.
        self._write_fallback_enabled = self._write_register != self._register
        self._write_fallback_pending = False
        self._last_write_queued: float | None = None

    @property
    def available(self) -> bool:
        # V2 firmware clears the V1 TOU bit right after it is written (issue #475).
        if self._tou_v1 and tou_v2_active(self._hass, self._modbus_controller):
            return False
        return self._attr_available

    async def async_added_to_hass(self) -> None:
        """Called when entity is added to HA."""
        await super().async_added_to_hass()

        self.async_on_remove(
            async_dispatcher_connect(
                self._hass,
                register_update_signal(self._modbus_controller, self._register),
                self.handle_modbus_update,
            )
        )

        self._keep_alive_paused = False
        if self._keep_alive_due is not None:
            self._arm_keep_alive()

    @callback
    def handle_modbus_update(self, data):
        """Callback when register data is available (per-register dispatcher)."""
        updated_register = int(data.get(REGISTER))
        updated_controller = str(data.get(CONTROLLER))
        updated_controller_slave = int(data.get(SLAVE))

        if not is_correct_controller(self._modbus_controller, updated_controller, updated_controller_slave):
            return  # meant for a different sensor/inverter combo

        if updated_register == self._register:
            updated_value = int(data.get(VALUE))

            if self._bit_position is not None:
                bit_bool = get_bit_bool(updated_value, self._bit_position)

                if self._inverted:
                    bit_bool = not bit_bool

                _LOGGER.debug(f"Sensor update received, register = {updated_register}, value = {updated_value}, get_bit_bool = {bit_bool}")
            else:
                is_on = self._on_value == updated_value
                _LOGGER.debug(f"Sensor update received, register = {updated_register}, value = {updated_value}, on_value = {self._on_value}, is_on = {is_on}, ")

            # Virtual register 90005 = integration enable/disable (not a Modbus register)
            if self._register == 90005:
                self._attr_is_on = self._modbus_controller.enabled
                self._attr_available = True
                return self._attr_is_on

            value = updated_value

            if value is None:
                value = cache_get(self._hass, self._modbus_controller, self._register)

            self._attr_available = True
            if self._bit_position is not None:
                raw_bit = get_bit_bool(value, self._bit_position)
                self._attr_is_on = (not raw_bit) if self._inverted else raw_bit
            if self._on_value is not None:
                if self._off_value is None or value in (self._on_value, self._off_value):
                    self._attr_is_on = value == self._on_value
                else:
                    # Neither on nor off: the register doesn't report this switch's
                    # state (#538). Keep the last known state rather than flip to off.
                    self._schedule_write_register_fallback(value)
            _LOGGER.debug(f"switch {self.unique_id} set to {self._attr_is_on}, value = {updated_value}")

    def _schedule_write_register_fallback(self, feedback_value: int) -> None:
        if not self._write_fallback_enabled or self._write_fallback_pending:
            return
        _LOGGER.debug(
            f"switch {self.unique_id}: register {self._register} = {feedback_value} is neither on nor off, reading write register {self._write_register}"
        )
        self._write_fallback_pending = True
        self._hass.async_create_task(self._read_write_register_fallback())

    async def _read_write_register_fallback(self) -> None:
        try:
            registers, exception_code = await self._modbus_controller.async_read_holding_registers_with_exception(self._write_register, 1)
        finally:
            self._write_fallback_pending = False

        if not registers:
            # Anything else may be a link blip: try again at the next poll.
            if exception_code == MODBUS_ILLEGAL_DATA_ADDRESS:
                self._write_fallback_enabled = False
                _LOGGER.info(f"switch {self.unique_id}: inverter has no holding register {self._write_register}; keeping the last known state")
            return

        value = registers[0]
        if value not in (self._on_value, self._off_value):
            _LOGGER.debug(f"switch {self.unique_id}: write register {self._write_register} = {value} is neither on nor off")
            return

        # Writes are queued, so this read may have overtaken one. A write older than
        # WRITE_MAX_AGE has been sent or dropped; until then, trust the commanded state.
        if self._last_write_queued is not None and time.monotonic() - self._last_write_queued <= WRITE_MAX_AGE:
            _LOGGER.debug(f"switch {self.unique_id}: ignoring write register {self._write_register} = {value}, a write may still be pending")
            return

        self._attr_is_on = value == self._on_value
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def is_on(self):
        """Return true if the binary sensor is on."""
        return self._attr_is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        _LOGGER.debug(f"{self._register}-{self._bit_position} turn on called ")
        if self._register == 90005:
            self._modbus_controller.enable_connection()
        else:
            await self.set_register_bit(True)
            # Still off when the register couldn't be read, so nothing was written.
            if self._keep_alive and self._attr_is_on:
                self._schedule_keep_alive()

    async def async_turn_off(self, **kwargs: Any) -> None:
        _LOGGER.debug(f"{self._register}-{self._bit_position} turn off called ")
        self._cancel_keep_alive()
        if self._register == 90005:
            self._modbus_controller.disable_connection()
        else:
            await self.set_register_bit(False)

    def _keep_alive_interval(self) -> float:
        """Refresh comfortably inside the RC timeout window (43282, minutes)."""
        timeout_min = cache_get(self._hass, self._modbus_controller, 43282) or 5
        return max(30.0, float(timeout_min) * 60 - 60)

    def _schedule_keep_alive(self) -> None:
        self._keep_alive_run += 1
        interval = self._keep_alive_interval()
        self._keep_alive_due = time.monotonic() + interval
        self._arm_keep_alive(interval)

    def _arm_keep_alive(self, delay: float | None = None) -> None:
        """Start the refresh timer, by default for what is left until the refresh is due."""
        self._disarm_keep_alive()
        if self._keep_alive_paused:
            return  # removed while a refresh was running; async_added_to_hass arms it again
        if delay is None:
            delay = max(0.0, self._keep_alive_due - time.monotonic())
        self._keep_alive_unsub = async_call_later(self._hass, delay, self._keep_alive_refresh)

    def _disarm_keep_alive(self) -> None:
        if self._keep_alive_unsub is not None:
            self._keep_alive_unsub()
            self._keep_alive_unsub = None

    def _cancel_keep_alive(self) -> None:
        self._disarm_keep_alive()
        self._keep_alive_due = None
        self._keep_alive_run += 1

    async def _keep_alive_refresh(self, _now) -> None:
        self._keep_alive_unsub = None
        # No longer due: an entity re-added while this runs must not start a second refresh.
        self._keep_alive_due = None
        if not self._attr_is_on:
            return
        run = self._keep_alive_run
        # Force the write: the device may have reverted while the cache still
        # holds our last-written value (no poll in between).
        await self.set_register_bit(True, force=True)
        if run == self._keep_alive_run:  # not turned off meanwhile
            self._schedule_keep_alive()

    async def async_will_remove_from_hass(self) -> None:
        self._keep_alive_paused = True
        self._disarm_keep_alive()
        await super().async_will_remove_from_hass()

    async def set_register_bit(self, value: bool, force: bool = False):
        """Set or clear a specific bit in the Modbus register, enforcing dependencies and conflicts.

        force=True always writes, even when the cached value already matches —
        needed by the keep-alive refresh, where the device may have silently
        reverted while our cache still holds the value we last wrote.
        """
        controller = self._modbus_controller
        current_register_value: int = cache_get(self._hass, self._modbus_controller, self._register)

        if current_register_value is None and self._bit_position is not None:
            # A read-modify-write from an empty cache (e.g. right after a reload,
            # before this register's group has been polled) would start from 0 and
            # clear every other bit in the register (issue #402). Read the live
            # value from the inverter first.
            registers = await controller.async_read_holding_register(self._register, 1)
            if not registers:
                _LOGGER.warning(
                    f"({controller.host}.{controller.device_id}) Cannot toggle bit {self._bit_position} of register "
                    f"{self._register}: no cached value and live read failed; skipping write to avoid clearing other bits"
                )
                return
            current_register_value = registers[0]
            cache_save(self._hass, controller, self._register, current_register_value)

        new_register_value = current_register_value

        if self._bit_position is not None:
            if value is True:
                # Clear conflicting bits
                if self._conflicts_with:
                    for cbit in self._conflicts_with:
                        new_register_value = set_bit(new_register_value, cbit, False)

                # Set required bits
                if self._requires:
                    for rbit in self._requires:
                        new_register_value = set_bit(new_register_value, rbit, True)

                # Set any of the allowed parents if needed (custom logic)
                if self._requires_any:
                    if not any(get_bit_bool(current_register_value, r) for r in self._requires_any):
                        # fallback to enabling the first one
                        new_register_value = set_bit(new_register_value, self._requires_any[0], True)

            # Set or clear target bit (inverted: HA on/off maps to opposite register bit)
            bit_to_write = (not value) if self._inverted else value
            new_register_value = set_bit(new_register_value, self._bit_position, bit_to_write)

        else:
            # Whole-register style bitless toggle
            if value is True and self._on_value is not None:
                new_register_value = self._on_value
            elif value is False and self._off_value is not None:
                new_register_value = self._off_value
            else:
                new_register_value = int(value)

        _LOGGER.debug(f"Attempting bit {self._bit_position} to {value} in register {self._register}. New value for register {new_register_value}")

        if (force or current_register_value != new_register_value) and controller.connected():
            target_register = self._write_register
            self._last_write_queued = time.monotonic()
            await controller.async_write_holding_register(target_register, new_register_value)
            cache_save(self._hass, self._modbus_controller, target_register, new_register_value)

        self._attr_is_on = value
        self._attr_available = True

    @property
    def device_info(self):
        """Return device info."""
        return self._modbus_controller.device_info
