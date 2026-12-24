"""The Modbus Integration."""

import asyncio
import logging
from datetime import datetime
from functools import partial

import voluptuous as vol
from homeassistant.components.persistent_notification import async_create as pn_create
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceEntry

from .client_manager import connection_key
from .compat import OPTIONS_FLOW_RELOADS
from .const import (
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_CONNECTION_TYPE,
    CONF_INVERTER_SERIAL,
    CONF_PARALLEL_READINGS,
    CONF_PARITY,
    CONF_POLL_PROFILE,
    CONF_SERIAL_PORT,
    CONF_SLAVE,
    CONF_STOPBITS,
    CONF_SUPPRESS_NIGHT_OFFLINE_ISSUE,
    CONN_TYPE_RTU_TCP,
    CONN_TYPE_SERIAL,
    CONN_TYPE_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    DOMAIN,
    MODBUS_ACKNOWLEDGE,
    MODBUS_ILLEGAL_DATA_ADDRESS,
    POLL_PROFILE_ESSENTIAL,
    POLL_PROFILE_EXTREME,
    POLL_PROFILE_FULL,
    VALUES,
)
from .data.enums import InverterFeature
from .data.solis_config import SOLIS_INVERTERS, InverterConfig, InverterType, inverter_options_from_config
from .data_retrieval import DataRetrieval
from .helpers import (
    apply_mppt_count,
    clock_sync_enabled,
    combine_u32,
    combine_u32_le,
    derived_sensor_is_supported,
    extreme_includes_battery,
    extreme_includes_smart_port,
    get_controller,
    get_poll_profile,
    group_in_poll_profile,
    is_clock_sync_sensor,
    iter_controllers,
    iter_platform_entities,
    registers_declared_by,
    set_controller,
    split_s32,
    unique_id_generator,
)
from .modbus_controller import ModbusController
from .sensors.solis_base_sensor import SolisBaseSensor, SolisSensorGroup

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.NUMBER, Platform.SWITCH, Platform.TIME, Platform.SELECT]

SCHEME_HOLDING_REGISTER = vol.Schema(
    {
        vol.Required("address"): vol.Coerce(int),
        vol.Required("value"): vol.Coerce(int),
        vol.Optional("host"): vol.Coerce(str),
        # services.yaml documents `slave` and the handler reads it, so it has to
        # be declared here -- voluptuous rejects undeclared keys, which made any
        # call passing a slave fail validation before it reached the handler.
        # Deliberately no default: an omitted slave still means "all controllers".
        vol.Optional("slave"): vol.Coerce(int),
    }
)
SCHEME_TIME_SET = vol.Schema({vol.Required("entity_id"): vol.Coerce(str), vol.Required("time"): vol.Coerce(str)})
SCHEME_READ_REGISTER = vol.Schema(
    {
        vol.Required("address"): vol.Coerce(int),
        vol.Optional("count", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
        vol.Optional("register_type", default="input"): vol.In(["input", "holding"]),
        vol.Optional("host"): vol.Coerce(str),
        vol.Optional("slave"): vol.Coerce(int),
    }
)
SCHEME_FORCE_CHARGE = vol.Schema(
    {
        vol.Optional("power_watts"): vol.All(vol.Coerce(int), vol.Range(min=0, max=60000)),
        vol.Optional("duration_minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
        vol.Optional("host"): vol.Coerce(str),
        vol.Optional("slave"): vol.Coerce(int),
    }
)
SCHEME_STOP_FORCE = vol.Schema(
    {
        vol.Optional("host"): vol.Coerce(str),
        vol.Optional("slave"): vol.Coerce(int),
    }
)

# RC (remote control) force charge/discharge registers — the #352 latch combo:
# Solis firmware requires 43135 to be enabled BEFORE the setpoints and timeout
# are written, otherwise they do not stick.
RC_FORCE_MODE_REG = 43135  # 0 = none, 1 = force charge, 2 = force discharge
RC_CHARGE_POWER_REG = 43136  # raw = watts / 10
RC_DISCHARGE_POWER_REG = 43129  # raw = watts / 10
RC_TIMEOUT_REG = 43282  # minutes (1-30); command self-reverts after this
RC_POWER_MULTIPLIER = 10

# Remote Dispatch (protocol Ver3.4, 44100-44199; capability gate: input 34502
# reads 0xAA55). RAM-only registers with an inverter-side failsafe (44101):
# if the controller goes silent the inverter reverts on its own. Live-verified
# write order: failsafe -> master on -> power/function/SOC -> control mode LAST
# (the function field is re-initialized by the inverter unless dispatch is on).
DISPATCH_CAPABILITY_REG = 34502
DISPATCH_VERSION_REG = 34503
DISPATCH_CAPABLE_MAGIC = 0xAA55
DISPATCH_MASTER_REG = 44100
DISPATCH_FAILSAFE_REG = 44101
DISPATCH_MODE_REG = 44105
DISPATCH_POWER_REG = 44106  # S32 pair 44106/44107, x10 W
DISPATCH_FUNCTION_REG = 44108
DISPATCH_SOC_LOW_REG = 44109
DISPATCH_SOC_HIGH_REG = 44110
DISPATCH_RESERVE_SOC_REG = 44111  # gated by 44108 BIT08-09
DISPATCH_PV_LIMIT_REG = 44112  # 0.01 %, gated by 44108 BIT14-15
DISPATCH_SCHEDULE_BASE = 44116  # 6 periods x 14 registers
DISPATCH_SCHEDULE_STRIDE = 14
DISPATCH_SCHEDULE_RESERVE_OFFSET = 9  # period reserve SOC, then PV limit %
DISPATCH_LIMIT_UNIT = 100
DISPATCH_LIMIT_DEFAULT = 0xFFFF
DISPATCH_WRITE_FLUSH_TIMEOUT = 30  # s to wait for queued writes before a read-back

# mode -> (44105 value, sign applied to power_watts); modes 3/4: +export/-import
DISPATCH_MODES = {
    "battery_hold": (1, 0),
    "battery_charge": (2, 1),
    "battery_discharge": (2, -1),
    "grid_import": (3, -1),
    "grid_export": (3, 1),
    "grid_port_import": (4, -1),
    "grid_port_export": (4, 1),
    "self_consumption": (5, 0),
    "feed_in_priority": (6, 0),
}

SCHEME_DISPATCH = vol.Schema(
    {
        vol.Required("mode"): vol.In(sorted(DISPATCH_MODES)),
        vol.Optional("power_watts", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=240000)),
        vol.Optional("pv_shutdown"): vol.Coerce(bool),
        vol.Optional("allow_grid_charge"): vol.Coerce(bool),
        vol.Optional("disable_discharge"): vol.Coerce(bool),
        vol.Optional("soc_min"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional("soc_max"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional("battery_reserve_soc"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional("pv_limit_percent"): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
        vol.Optional("import_limit_watts"): vol.All(vol.Coerce(int), vol.Range(min=0, max=240000)),
        vol.Optional("export_limit_watts"): vol.All(vol.Coerce(int), vol.Range(min=0, max=240000)),
        vol.Optional("failsafe_minutes", default=30): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
        vol.Optional("host"): vol.Coerce(str),
        vol.Optional("slave"): vol.Coerce(int),
    }
)
SCHEME_DISPATCH_SCHEDULE = vol.Schema(
    {
        vol.Required("period"): vol.All(vol.Coerce(int), vol.Range(min=1, max=6)),
        vol.Required("enabled"): vol.Coerce(bool),
        vol.Optional("start_time", default="00:00"): vol.Coerce(str),
        vol.Optional("end_time", default="00:00"): vol.Coerce(str),
        vol.Optional("mode", default="battery_hold"): vol.In(sorted(DISPATCH_MODES)),
        vol.Optional("power_watts", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=240000)),
        vol.Optional("pv_shutdown"): vol.Coerce(bool),
        vol.Optional("allow_grid_charge"): vol.Coerce(bool),
        vol.Optional("disable_discharge"): vol.Coerce(bool),
        vol.Optional("soc_min", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional("soc_max", default=100): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional("battery_reserve_soc"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        vol.Optional("pv_limit_percent"): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
        vol.Optional("failsafe_minutes", default=1440): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
        vol.Optional("host"): vol.Coerce(str),
        vol.Optional("slave"): vol.Coerce(int),
    }
)


def _dispatch_function_value(pv_shutdown, allow_grid_charge, disable_discharge, battery_reserve=None, pv_limit=None) -> int:
    """Build the 44108 function bitfield. Each 2-bit pair: 0 = leave unchanged
    ("invalid"), then per-field semantics (PV shutdown: 1 off / 2 on;
    grid-charge: 1 allowed / 2 not allowed; discharge-disable, battery reserve
    and PV power-limit switches: 1 off / 2 on)."""

    def pair(value, true_code, false_code):
        if value is None:
            return 0
        return true_code if value else false_code

    return (
        pair(pv_shutdown, 2, 1)  # bits 0-1
        | (pair(allow_grid_charge, 1, 2) << 4)  # bits 4-5
        | (pair(battery_reserve, 2, 1) << 8)  # bits 8-9 (uses 44111)
        | (pair(disable_discharge, 2, 1) << 10)  # bits 10-11
        | (pair(pv_limit, 2, 1) << 14)  # bits 14-15 (uses 44112)
    )


def _s32_words(value: int) -> list[int]:
    raw = value & 0xFFFFFFFF
    return [(raw >> 16) & 0xFFFF, raw & 0xFFFF]


def _pv_limit_raw(percent) -> int:
    return round(float(percent) * 100)  # 100 <-> 1 %


def _dispatch_system_limits(import_limit_watts, export_limit_watts) -> tuple[int, int, int]:
    """Build 44102/44103/44104. Omitted = switch off + 0xFFFF (inverter default)."""

    def raw(watts) -> int:
        return (int(watts) + DISPATCH_LIMIT_UNIT // 2) // DISPATCH_LIMIT_UNIT

    switches = 0
    import_raw = DISPATCH_LIMIT_DEFAULT
    export_raw = DISPATCH_LIMIT_DEFAULT
    if import_limit_watts is not None:
        switches |= 0b01
        import_raw = raw(import_limit_watts)
    if export_limit_watts is not None:
        switches |= 0b10
        export_raw = raw(export_limit_watts)
    return switches, import_raw, export_raw


async def async_remove_config_entry_device(hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry) -> bool:
    """Remove a config entry from a device."""
    return True


async def async_setup(hass: HomeAssistant, entry: ConfigEntry):
    """Set up the Modbus integration."""

    def service_write_holding_register(call: ServiceCall):
        address = call.data.get("address")
        value = call.data.get("value")
        host = call.data.get("host")
        slave = call.data.get("slave")

        if host:
            controller = get_controller(hass, host, slave if slave is not None else 1)
            if controller is None:
                raise ServiceValidationError(f"No Solis inverter configured for host {host} (slave {slave if slave is not None else 1})")
            hass.create_task(controller.async_write_holding_register(int(address), int(value)))
        else:
            # Without a host we write to every controller, unless a slave was
            # given explicitly -- in which case only matching devices are written.
            targets = [controller for controller in iter_controllers(hass) if slave is None or getattr(controller, "device_id", 1) == slave]
            if not targets:
                raise ServiceValidationError(f"No Solis inverter configured with slave {slave}")
            for controller in targets:
                hass.create_task(controller.async_write_holding_register(int(address), int(value)))

    async def service_set_time(call: ServiceCall) -> None:
        """Service to update a Solis time entity."""
        entity_id = call.data.get("entity_id")
        time_str = call.data.get("time")

        if not entity_id or not time_str:
            _LOGGER.error("Missing entity_id or time parameter in service call")
            return

        try:
            # Try to parse time in HH:MM:SS format first, then fallback to HH:MM
            try:
                new_time = datetime.strptime(time_str, "%H:%M:%S").time()
            except ValueError:
                new_time = datetime.strptime(time_str, "%H:%M").time()
        except Exception as e:
            _LOGGER.error("❌ Failed to parse time string '%s': %s", time_str, e)
            return

        # Look through the registered time entities (per-entry runtime data) for a match
        for entity in iter_platform_entities(call.hass, "time"):
            if entity.entity_id == entity_id:
                await entity.async_set_value(new_time)
                _LOGGER.debug("Set time for %s to %s", entity_id, new_time)
                return

        raise ServiceValidationError(f"Entity {entity_id} is not a solis_modbus time entity")

    def _resolve_controller(call: ServiceCall):
        """Resolve the target controller from optional host/slave service fields.

        Without a host, an explicit slave narrows the choice, so parallel inverters
        sharing one datalogger can be addressed by slave alone.
        """
        host = call.data.get("host")
        slave = call.data.get("slave")
        if host:
            slave = 1 if slave is None else slave
            controller = get_controller(hass, host, slave)
            if controller is None:
                raise ServiceValidationError(f"No Solis inverter found for host {host} (slave {slave})")
            return controller
        controllers = list(iter_controllers(hass))
        if not controllers:
            raise ServiceValidationError("No Solis inverter is configured")
        candidates = [c for c in controllers if slave is None or getattr(c, "device_id", 1) == slave]
        if not candidates:
            raise ServiceValidationError(f"No Solis inverter configured with slave {slave}")
        if len(candidates) > 1:
            choices = ", ".join(f"host {c.host} slave {c.device_id}" for c in candidates)
            raise ServiceValidationError(f"Multiple Solis inverters match — specify 'host' and 'slave' (one of: {choices})")
        return candidates[0]

    async def service_read_register(call: ServiceCall) -> dict:
        """Read arbitrary registers and return the values (register discovery / debugging)."""
        address = int(call.data["address"])
        count = int(call.data.get("count", 1))
        register_type = call.data.get("register_type", "input")
        controller = _resolve_controller(call)

        # Use the detailed variants so a Modbus exception code survives: an
        # inverter rejecting the address is the caller's mistake (usually asking
        # for a holding register as "input"), not a failure of the integration,
        # and should not surface as an unhandled 500 (#447).
        if register_type == "holding":
            values, exception_code = await controller.async_read_holding_registers_with_exception(address, count)
        else:
            values, exception_code = await controller.async_read_input_registers_with_exception(address, count)

        if values is None:
            if exception_code == MODBUS_ILLEGAL_DATA_ADDRESS:
                other = "input" if register_type == "holding" else "holding"
                raise ServiceValidationError(
                    f"The inverter has no {register_type} register at {address} (count {count}). "
                    f'If you are probing a documented address, try register_type: "{other}".'
                )
            if exception_code == MODBUS_ACKNOWLEDGE:
                raise HomeAssistantError(
                    f"Inverter not ready while reading {register_type} register {address} (count {count}): Modbus exception 5 (HMI/DSP communication failure)"
                )
            raise HomeAssistantError(f"Read of {register_type} register {address} (count {count}) failed — see logs")

        response = {
            "address": address,
            "count": count,
            "register_type": register_type,
            "values": list(values),
            "hex": [f"0x{v:04X}" for v in values],
        }
        if count == 2:
            # Convenience decodes for 32-bit probing
            response["u32_be"] = combine_u32(list(values))
            response["s32_be"] = split_s32(list(values))
            response["u32_le"] = combine_u32_le(list(values))
        return response

    def _require_hybrid(controller):
        if controller.inverter_config.type not in (InverterType.HYBRID, InverterType.ENERGY):
            raise ServiceValidationError("Force charge/discharge is only supported on hybrid/energy-storage inverters")

    async def _force_battery(call: ServiceCall, mode: int, power_register: int) -> None:
        """Write the #352 RC combo: enable 43135 first, then setpoint + timeout."""
        controller = _resolve_controller(call)
        _require_hybrid(controller)

        # One batch: sent whole or, after an outage, dropped whole (#534).
        async with controller.write_batch():
            await controller.async_write_holding_register(RC_FORCE_MODE_REG, mode)

            power_watts = call.data.get("power_watts")
            if power_watts is not None:
                max_watts = getattr(controller.inverter_config, "wattage_chosen", 60000) or 60000
                watts = min(int(power_watts), int(max_watts))
                await controller.async_write_holding_register(power_register, round(watts / RC_POWER_MULTIPLIER))

            duration = call.data.get("duration_minutes")
            if duration is not None:
                await controller.async_write_holding_register(RC_TIMEOUT_REG, int(duration))

    async def service_force_battery_charge(call: ServiceCall) -> None:
        await _force_battery(call, 1, RC_CHARGE_POWER_REG)

    async def service_force_battery_discharge(call: ServiceCall) -> None:
        await _force_battery(call, 2, RC_DISCHARGE_POWER_REG)

    async def service_stop_force_charge_discharge(call: ServiceCall) -> None:
        controller = _resolve_controller(call)
        _require_hybrid(controller)
        await controller.async_write_holding_register(RC_FORCE_MODE_REG, 0)

    async def _ensure_dispatch_capable(controller) -> None:
        from .helpers import cache_get

        capability = cache_get(hass, controller, DISPATCH_CAPABILITY_REG)
        if capability is None:
            values = await controller.async_read_input_register(DISPATCH_CAPABILITY_REG, 1)
            capability = values[0] if values else None
        if capability != DISPATCH_CAPABLE_MAGIC:
            raise ServiceValidationError(f"This inverter does not support Remote Dispatch (register 34502 reads {capability}, expected 0xAA55)")

    async def _ensure_dispatch_function_version(controller, call: ServiceCall) -> None:
        """Reject newer dispatch features before any writes (Ver3.5, section 6.2.1).

        The 0xAA55 capability flag alone does not qualify every function. V1
        supports modes 1-4; V2 adds modes 5/6, reserve and discharge prohibition;
        V3 adds PV limiting. Base V1 calls need no additional metadata read.
        """
        required = 1
        if (
            call.data.get("mode") in ("self_consumption", "feed_in_priority")
            or call.data.get("battery_reserve_soc") is not None
            or call.data.get("disable_discharge") is not None
        ):
            required = 2
        if call.data.get("pv_limit_percent") is not None:
            required = 3
        if required == 1:
            return

        from .helpers import cache_get

        version = cache_get(hass, controller, DISPATCH_VERSION_REG)
        if version is None:
            values = await controller.async_read_input_register(DISPATCH_VERSION_REG, 1)
            version = values[0] if values else None
        if version not in (1, 2, 3):
            raise ServiceValidationError(
                f"Cannot verify Remote Dispatch function version (register 34503 reads {version}); "
                f"the requested features require V{required:02d}. Nothing was written"
            )
        if version < required:
            raise ServiceValidationError(
                f"The requested features require Remote Dispatch V{required:02d}, but register 34503 reports V{version:02d}. Nothing was written"
            )

    # Serializes read-back + enqueue so two overlapping dispatch calls cannot
    # read the same stale value and overwrite each other. One lock per inverter:
    # a stalled link waiting out the flush timeout must not block the others.
    dispatch_locks: dict[tuple[str, int], asyncio.Lock] = {}

    def _dispatch_lock(controller) -> asyncio.Lock:
        return dispatch_locks.setdefault((controller.host, controller.device_id), asyncio.Lock())

    async def _dispatch_reserve_words(controller, register: int, call: ServiceCall) -> list[int]:
        """Reserve SOC + PV limit % words for a dispatch block.

        On Ver3.4 firmware these are live settings (defaults 40 % / 100 %), not
        reserved words. Anything the caller omits is read back and rewritten
        unchanged -- writing 0 would cap PV at 0 % whenever another controller
        has enabled the PV power-limit switch (#500). Never guess on a failed read.
        """
        reserve = call.data.get("battery_reserve_soc")
        pv_limit = call.data.get("pv_limit_percent")
        words = [None if reserve is None else int(reserve), None if pv_limit is None else _pv_limit_raw(pv_limit)]
        if None in words:
            # Writes are queued, reads are not: let earlier dispatch writes land
            # first, or the read-back could return (and re-write) a stale value.
            try:
                await asyncio.wait_for(controller.write_queue.join(), DISPATCH_WRITE_FLUSH_TIMEOUT)
            except TimeoutError as err:
                raise HomeAssistantError("Earlier writes to the inverter are still pending; nothing was written") from err
            current = await controller.async_read_holding_register(register, 2)
            if not current or len(current) < 2:
                raise HomeAssistantError(f"Could not read dispatch registers {register}-{register + 1}; nothing was written")
            words = [current[i] if word is None else word for i, word in enumerate(words)]
        return words

    def _dispatch_function_from_call(call: ServiceCall) -> int:
        return _dispatch_function_value(
            call.data.get("pv_shutdown"),
            call.data.get("allow_grid_charge"),
            call.data.get("disable_discharge"),
            True if call.data.get("battery_reserve_soc") is not None else None,
            True if call.data.get("pv_limit_percent") is not None else None,
        )

    async def service_dispatch(call: ServiceCall) -> None:
        """Real-time Remote Dispatch: goal-seeking grid/battery control with failsafe."""
        controller = _resolve_controller(call)
        _require_hybrid(controller)
        await _ensure_dispatch_capable(controller)
        await _ensure_dispatch_function_version(controller, call)

        mode_value, sign = DISPATCH_MODES[call.data["mode"]]
        power_raw = sign * round(int(call.data.get("power_watts", 0)) / 10)
        function_value = _dispatch_function_from_call(call)
        soc_low = int(call.data["soc_min"]) if call.data.get("soc_min") is not None else 0
        soc_high = int(call.data["soc_max"]) if call.data.get("soc_max") is not None else 100
        switches, import_raw, export_raw = _dispatch_system_limits(call.data.get("import_limit_watts"), call.data.get("export_limit_watts"))

        # The dispatch block must be written as contiguous chunks (Ver3.4 doc):
        # scattered single-register writes get silently dropped/re-initialized,
        # especially under write-queue contention. Two atomic FC16 blocks:
        #   global 44100-44104  = master, failsafe, limit switch, import/export caps
        #   realtime 44105-44112 = mode, power(S32), function, SOC window,
        #                          battery reserve SOC, PV limit %
        # 44113-44115 are reserved and deliberately left out. Global first so
        # dispatch is active before the realtime block lands (the function
        # field is re-initialized unless the master is already on).
        global_block = [1, int(call.data.get("failsafe_minutes", 30)), switches, import_raw, export_raw]
        async with _dispatch_lock(controller):
            # Read before any write so a failed read leaves the inverter untouched.
            reserve_words = await _dispatch_reserve_words(controller, DISPATCH_RESERVE_SOC_REG, call)
            realtime_block = [mode_value, *_s32_words(power_raw), function_value, soc_low, soc_high, *reserve_words]
            async with controller.write_batch():
                await controller.async_write_holding_registers(DISPATCH_MASTER_REG, global_block)
                await controller.async_write_holding_registers(DISPATCH_MODE_REG, realtime_block)

    async def service_dispatch_stop(call: ServiceCall) -> None:
        """Release Remote Dispatch (live-verified revert sequence)."""
        controller = _resolve_controller(call)
        _require_hybrid(controller)
        async with controller.write_batch():
            await controller.async_write_holding_register(DISPATCH_MODE_REG, 1)
            await controller.async_write_holding_register(DISPATCH_FUNCTION_REG, 1)
            await controller.async_write_holding_register(DISPATCH_MASTER_REG, 0)

    async def service_dispatch_schedule(call: ServiceCall) -> None:
        """Program one of the six inverter-resident scheduled dispatch periods.

        The schedule executes on the inverter itself — it keeps running even if
        Home Assistant dies (until the failsafe interval expires unrefreshed).
        """
        controller = _resolve_controller(call)
        _require_hybrid(controller)
        await _ensure_dispatch_capable(controller)
        await _ensure_dispatch_function_version(controller, call)

        def packed_time(value: str) -> int:
            parsed = datetime.strptime(value, "%H:%M")
            return (parsed.hour << 8) | parsed.minute

        try:
            start_packed = packed_time(call.data.get("start_time", "00:00"))
            end_packed = packed_time(call.data.get("end_time", "00:00"))
        except ValueError as err:
            raise ServiceValidationError(f"Invalid time (expected HH:MM): {err}") from err

        mode_value, sign = DISPATCH_MODES[call.data.get("mode", "battery_hold")]
        power_raw = sign * round(int(call.data.get("power_watts", 0)) / 10)
        function_value = _dispatch_function_from_call(call)

        base = DISPATCH_SCHEDULE_BASE + (int(call.data["period"]) - 1) * DISPATCH_SCHEDULE_STRIDE
        block = [
            1 if call.data["enabled"] else 0,
            start_packed,
            end_packed,
            mode_value,
            *_s32_words(power_raw),
            function_value,
            int(call.data.get("soc_min", 0)),
            int(call.data.get("soc_max", 100)),
        ]
        async with _dispatch_lock(controller):
            # battery reserve SOC + PV power-limit percentage complete the block
            block += await _dispatch_reserve_words(controller, base + DISPATCH_SCHEDULE_RESERVE_OFFSET, call)
            async with controller.write_batch():
                await controller.async_write_holding_registers(base, block)

                if call.data["enabled"]:
                    # Schedules need the dispatch master on; long failsafe by default so
                    # the plan survives HA restarts (re-push daily to keep it alive).
                    await controller.async_write_holding_register(DISPATCH_FAILSAFE_REG, int(call.data.get("failsafe_minutes", 1440)))
                    await controller.async_write_holding_register(DISPATCH_MASTER_REG, 1)

    hass.services.async_register(DOMAIN, "solis_write_holding_register", service_write_holding_register, schema=SCHEME_HOLDING_REGISTER)
    hass.services.async_register(DOMAIN, "solis_write_time", service_set_time, schema=SCHEME_TIME_SET)
    hass.services.async_register(DOMAIN, "solis_read_register", service_read_register, schema=SCHEME_READ_REGISTER, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "solis_force_battery_charge", service_force_battery_charge, schema=SCHEME_FORCE_CHARGE)
    hass.services.async_register(DOMAIN, "solis_force_battery_discharge", service_force_battery_discharge, schema=SCHEME_FORCE_CHARGE)
    hass.services.async_register(DOMAIN, "solis_stop_force_charge_discharge", service_stop_force_charge_discharge, schema=SCHEME_STOP_FORCE)
    hass.services.async_register(DOMAIN, "solis_dispatch", service_dispatch, schema=SCHEME_DISPATCH)
    hass.services.async_register(DOMAIN, "solis_dispatch_stop", service_dispatch_stop, schema=SCHEME_STOP_FORCE)
    hass.services.async_register(DOMAIN, "solis_dispatch_schedule", service_dispatch_schedule, schema=SCHEME_DISPATCH_SCHEDULE)

    return True


async def _async_reload_on_update(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options change (Home Assistant < 2025.8 only).

    Without this, edits made in the options flow (poll intervals, model,
    feature toggles, essential-only) are saved to the entry but never applied
    until Home Assistant is restarted.
    """
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up Modbus from a config entry."""

    # Merge data and options (options take priority)
    config = {**entry.data, **entry.options}
    slave = config.get(CONF_SLAVE, 1)
    inverter_serial = config.get(CONF_INVERTER_SERIAL)

    # --- MISSING VALIDATION BLOCK RESTORED ---
    if not inverter_serial:
        pn_create(
            hass,
            "Solis Modbus: Inverter Serial is missing. Please reconfigure the integration.",
            title="Solis Modbus Configuration Issue",
            notification_id="solis_modbus_missing_serial",
        )
        raise ConfigEntryError("Inverter Serial is missing")
    # -----------------------------------------

    # Deferred Migration Check
    if entry.unique_id != inverter_serial:
        _LOGGER.warning("Executing deferred migration to Serial Number IDs")
        await async_migrate_to_serial_ids(hass, entry)

    # Determine connection type (default to TCP for backwards compatibility with old configs)
    connection_type = config.get(CONF_CONNECTION_TYPE, CONN_TYPE_TCP if "host" in config else CONN_TYPE_SERIAL)

    # Get connection-specific parameters
    host = config.get("host")
    port = config.get("port", 502)

    # ... (Rest of your function remains the same) ...
    connection_id = connection_key(connection_type, host, port, config.get(CONF_SERIAL_PORT, "/dev/ttyUSB0"))

    _LOGGER.debug(config)

    # Shared cross-entry storage (register cache); per-entry state lives on
    # entry.runtime_data (see runtime.SolisRuntimeData). Created before the platforms
    # are set up: they load concurrently and any of them may read the cache first.
    # Never wiped on setup/reload: keys are namespaced per link+slave, so other
    # controllers' cached values must survive.
    hass.data.setdefault(DOMAIN, {}).setdefault(VALUES, {})

    # Stagger additional config entries on the same Modbus link so two inverters do not hammer the logger at once.
    existing_same_link = sum(1 for c in iter_controllers(hass) if getattr(c, "connection_id", None) == connection_id)
    if existing_same_link:
        delay_s = min(1.5 * existing_same_link, 5.0)
        _LOGGER.debug(
            "Staggering startup: %s existing controller(s) on %s, waiting %.1fs",
            existing_same_link,
            connection_id,
            delay_s,
        )
        await asyncio.sleep(delay_s)

    _LOGGER.info(f"Loaded Solis Modbus Integration ({connection_type}) with Model: {config.get('model')}")

    # ... (Config extraction ...) ...
    poll_interval_fast = config.get("poll_interval_fast", 5)
    poll_interval_normal = config.get("poll_interval_normal", 15)
    poll_interval_slow = config.get("poll_interval_slow", 30)
    inverter_model = config.get("model")
    identification = config.get("identification", None)

    if inverter_model is None:
        old_type = config.get("type", "hybrid")
        inverter_model = "S6-EH3P" if old_type == "hybrid" else ("WAVESHARE" if old_type == "hybrid-waveshare" else "S6-GR1P")

    inverter_template: InverterConfig | None = next((inv for inv in SOLIS_INVERTERS if inv.model == inverter_model), None)

    # defaulting
    if inverter_template is None:
        pn_create(
            hass,
            "Your Solis Modbus configuration is invalid. Please reconfigure the integration.",
            title="Solis Modbus Configuration Issue",
            notification_id="solis_modbus_invalid_config",
        )
        raise ConfigEntryError

    user_options = inverter_options_from_config(config, inverter_template)
    inverter_config = inverter_template.clone_with_options(user_options, config.get("connection", "S2_WL_ST"))
    if InverterFeature.ZONNEPLAN in inverter_template.features:
        _LOGGER.info(
            "Zonneplan battery scaling (#191) is %s for this S6-EH3P10K-H-ZP",
            "on" if InverterFeature.ZONNEPLAN in inverter_config.features else "off",
        )

    # Load correct sensor data based on inverter type
    if inverter_config.type in [InverterType.STRING, InverterType.GRID]:
        from .sensor_data.string_sensors import string_sensors as sensors
        from .sensor_data.string_sensors import string_sensors_derived as sensors_derived
    else:
        from .sensor_data.hybrid_sensors import hybrid_sensors as sensors
        from .sensor_data.hybrid_sensors import hybrid_sensors_derived as sensors_derived

    # Every register any definition declares, before the MPPT count trims them, so a
    # derived sensor whose source was trimmed still counts as unpolled below.
    known_registers = registers_declared_by(sensors)
    # Only the MPPTs (and PV strings) the inverter has. Entries made before the MPPT
    # count existed store none and get the model default, the classic 4 on every
    # model they could have been set up with, so their entities and reads don't change.
    sensors, sensors_derived = apply_mppt_count(sensors, sensors_derived, inverter_config.mppt_count, inverter_config.string_count)
    _LOGGER.debug("MPPT count %s, PV string count %s", inverter_config.mppt_count, inverter_config.string_count)

    # Create the Modbus controller and assign sensor groups
    controller_params = {
        "hass": hass,
        "device_id": slave,
        "identification": identification,
        "fast_poll": poll_interval_fast,
        "normal_poll": poll_interval_normal,
        "slow_poll": poll_interval_slow,
        "inverter_config": inverter_config,
        "connection_type": connection_type,
        "serial_number": inverter_serial,
    }

    if connection_type in (CONN_TYPE_TCP, CONN_TYPE_RTU_TCP):
        controller_params["host"] = host
        controller_params["port"] = port
    else:  # Serial
        controller_params["serial_port"] = config.get(CONF_SERIAL_PORT, "/dev/ttyUSB0")
        controller_params["baudrate"] = config.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)
        controller_params["bytesize"] = config.get(CONF_BYTESIZE, DEFAULT_BYTESIZE)
        controller_params["parity"] = config.get(CONF_PARITY, DEFAULT_PARITY)
        controller_params["stopbits"] = config.get(CONF_STOPBITS, DEFAULT_STOPBITS)

    controller = ModbusController(**controller_params)

    # From here the controller holds a ref on the shared Modbus client; release it
    # if setup fails so a failed entry doesn't pin the connection open (HA won't
    # call async_unload_entry when async_setup_entry raises).
    try:
        controller._sensor_groups = []
        poll_profile = get_poll_profile(entry)
        include_battery = extreme_includes_battery(entry)
        include_smart_port = extreme_includes_smart_port(entry)

        # A profile that matches nothing would set the entry up with no sensors at
        # all, which reads as a broken integration. Extreme currently only maps the
        # hybrid groups, so fall back rather than silently produce an empty entry.
        if poll_profile == POLL_PROFILE_EXTREME and not any(group.get("extreme") for group in sensors):
            _LOGGER.warning(
                "Extreme poll profile is not mapped for this inverter type yet; falling back to essential-only polling",
            )
            poll_profile = POLL_PROFILE_ESSENTIAL

        skipped_by_profile = 0
        selected_groups = []
        for group in sensors:
            feature_requirement = group.get("feature_requirement", [])
            if feature_requirement and not any(feature in inverter_config.features for feature in feature_requirement):
                # Every optional feature the user leaves unticked lands here, so
                # this is routine detail, not something to warn about (#552).
                _LOGGER.debug(
                    "Skipping sensor group '%s' due to missing required features: %s",
                    group.get("name", group.get("register_start", "Unnamed")),
                    ", ".join(feature.value for feature in feature_requirement),
                )
                continue

            if not group_in_poll_profile(group, poll_profile, include_battery, include_smart_port):
                skipped_by_profile += 1
                continue

            selected_groups.append(group)
            controller._sensor_groups.append(SolisSensorGroup(hass=hass, definition=group, controller=controller, identification=identification))

        if poll_profile != POLL_PROFILE_FULL:
            _LOGGER.info(
                "Poll profile '%s' active: %d sensor group(s) skipped, %d remaining (reduces datalogger load)",
                poll_profile,
                skipped_by_profile,
                len(controller._sensor_groups),
            )

        # Derived sensors are computed from registers other groups poll, so a
        # reduced profile has to filter them too — otherwise e.g. Power Factor
        # (33079-33082) survives into extreme mode and never receives a value.
        polled_registers = registers_declared_by(selected_groups)
        supported_derived = [entity for entity in sensors_derived if derived_sensor_is_supported(entity, polled_registers, known_registers)]

        if poll_profile != POLL_PROFILE_FULL and len(supported_derived) != len(sensors_derived):
            _LOGGER.info(
                "Poll profile '%s': %d derived sensor(s) skipped, their source registers are not polled",
                poll_profile,
                len(sensors_derived) - len(supported_derived),
            )

        # The clock-adjustment sensor is what writes the RTC, so leaving it out
        # is enough to stop clock sync entirely (issue #516).
        if not clock_sync_enabled(entry):
            supported_derived = [entity for entity in supported_derived if not is_clock_sync_sensor(entity)]

        controller._derived_sensors = [
            SolisBaseSensor(
                hass=hass,
                name=entity.get("name"),
                controller=controller,
                registrars=[int(r) for r in entity.get("register", [])],
                write_register=entity.get("write_register", None),
                state_class=entity.get("state_class", None),
                device_class=entity.get("device_class", None),
                unit_of_measurement=entity.get("unit_of_measurement", None),
                multiplier=entity.get("multiplier", 1),
                editable=entity.get("editable", False),
                hidden=entity.get("hidden", False),
                category=entity.get("category", None),
                unique_id=unique_id_generator(controller, entity.get("unique", "reserve")),
                zero_valid_with=entity.get("zero_valid_with", None),
            )
            for entity in supported_derived
        ]

        set_controller(hass, controller, entry)

        _LOGGER.debug(f"Config entry setup for {connection_type} connection: {connection_id}, slave {slave}")

        # Set up all platforms in one call (concurrent) — matches the unload side,
        # which already unloads [Platform.SENSOR, *PLATFORMS] together.
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR, *PLATFORMS])

        entry.runtime_data.data_retrieval = DataRetrieval(
            hass,
            controller,
            entry.entry_id,
            suppress_night_issue=bool(config.get(CONF_SUPPRESS_NIGHT_OFFLINE_ISSUE, False)),
        )
    except Exception:
        controller.close_connection()
        entry.runtime_data = None
        raise

    # Home Assistant does not unload config entries when it stops, so without this the poll, write and
    # reconnect tasks keep running until the process exits: a cancelled read is retried on a fresh
    # connection, and the last one is only cut by the process exit. A datalogger that serves one
    # connection at a time (S2-WL-ST) can then still hold that session when Home Assistant is back.
    # async_listen, not async_listen_once: removing a one-time listener that already fired (an unload after
    # the stop) logs an error. The stop event fires once anyway.
    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, partial(_async_stop_on_shutdown, entry)))

    # On Home Assistant 2025.8+ the options flow reloads the entry itself
    # (OptionsFlowWithReload), and reconfigure uses async_update_reload_and_abort.
    # An update listener on top of those makes HA warn and reload twice (#565),
    # so it is only kept for older versions that lack OptionsFlowWithReload.
    if not OPTIONS_FLOW_RELOADS:
        entry.async_on_unload(entry.add_update_listener(_async_reload_on_update))

    return True


async def async_migrate_to_serial_ids(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate entities and config entry to use Serial Number."""
    import homeassistant.helpers.device_registry as dr
    import homeassistant.helpers.entity_registry as er

    config = {**entry.data, **entry.options}
    inverter_serial = config.get(CONF_INVERTER_SERIAL)
    host = config.get("host")
    identification = config.get("identification")

    # Double-check we have what we need
    if not inverter_serial:
        return False

    _LOGGER.info("Starting migration of entities to Serial: %s", inverter_serial)

    # =========================================================================
    # NEW: Device Registry Migration (Prevention of Duplicate/Ghost Devices)
    # =========================================================================
    dev_reg = dr.async_get(hass)

    # Get all devices associated with this config entry
    devices = dev_reg.devices.get_devices_for_config_entry_id(entry.entry_id)

    for device in devices:
        # Check if this device is NOT using the new serial yet
        # (This identifies the old IP-based device entry)
        if not any(idf[1] == inverter_serial for idf in device.identifiers):
            try:
                _LOGGER.info("Migrating Device identifiers for %s to %s", device.name, inverter_serial)
                dev_reg.async_update_device(device.id, new_identifiers={(DOMAIN, inverter_serial)})
            except ValueError:
                # This happens if a device with the new serial ALREADY exists.
                # In that case, we can't merge them automatically, so we skip
                # and let the old one become a ghost (user can delete it).
                _LOGGER.warning("Could not migrate device identifiers: Target serial %s already exists", inverter_serial)
    # =========================================================================

    # Setup the mock controller for ID generation
    from types import SimpleNamespace

    controller = SimpleNamespace()
    controller.device_serial_number = inverter_serial
    controller.identification = identification
    controller.host = host

    # Get the Entity Registry
    ent_reg = er.async_get(hass)

    def safe_migrate_entity(platform, old_uid, new_uid):
        """Safely migrates an entity ID, handling collisions."""
        old_entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, old_uid)
        if not old_entity_id:
            return

        new_entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, new_uid)
        if new_entity_id:
            if new_entity_id == old_entity_id:
                return
            _LOGGER.warning("Migration collision: Removing %s to migrate %s", new_entity_id, old_entity_id)
            ent_reg.async_remove(new_entity_id)

        try:
            _LOGGER.info("Migrating %s -> %s", old_uid, new_uid)
            ent_reg.async_update_entity(old_entity_id, new_unique_id=new_uid)
        except ValueError as e:
            _LOGGER.error("Migration failed for %s: %s", old_entity_id, e)

    # --- SENSOR LOGIC (Same as before) ---
    inverter_model = config.get("model")
    if inverter_model is None:
        old_type = config.get("type", "hybrid")
        inverter_model = "S6-EH3P" if old_type == "hybrid" else ("WAVESHARE" if old_type == "hybrid-waveshare" else "S6-GR1P")

    inverter_template: InverterConfig | None = next((inv for inv in SOLIS_INVERTERS if inv.model == inverter_model), None)

    if inverter_template:
        user_options = inverter_options_from_config(config, inverter_template)
        inverter_config = inverter_template.clone_with_options(user_options, config.get("connection", "S2_WL_ST"))
        if inverter_config.type in [InverterType.STRING, InverterType.GRID]:
            from .sensor_data.string_sensors import string_sensors, string_sensors_derived

            sensors = string_sensors
            sensors_derived = string_sensors_derived
        else:
            from .sensor_data.hybrid_sensors import hybrid_sensors, hybrid_sensors_derived

            sensors = hybrid_sensors
            sensors_derived = hybrid_sensors_derived

        from .helpers import unique_id_generator
        from .sensor_data.time_sensors import get_time_sensors

        def get_old_id(uid, ctrl):
            if ctrl.identification:
                return f"{DOMAIN}_{ctrl.identification}_{uid}"
            return f"{DOMAIN}_{ctrl.host}_{uid}"

        # A. Standard Sensors
        for group in sensors:
            feature_requirement = group.get("feature_requirement", [])
            if feature_requirement and not any(feature in inverter_config.features for feature in feature_requirement):
                continue
            for entity in group.get("entities", []):
                if entity.get("type") == "reserve":
                    continue
                uid_key = entity.get("unique", "reserve")
                new_uid = unique_id_generator(controller, uid_key)
                old_uid = get_old_id(uid_key, controller)
                if new_uid != old_uid:
                    safe_migrate_entity(Platform.SENSOR, old_uid, new_uid)

        # B. Derived Sensors
        for entity in sensors_derived:
            uid_key = entity.get("unique", "reserve")
            new_uid = unique_id_generator(controller, uid_key)
            if identification:
                old_uid_derived = f"{DOMAIN}_{identification}_{uid_key}"
            else:
                old_uid_derived = f"{DOMAIN}_{uid_key}"
            if new_uid != old_uid_derived:
                safe_migrate_entity(Platform.SENSOR, old_uid_derived, new_uid)

        # C. Time Entities
        for entity in get_time_sensors(inverter_config):
            uid_key = entity.get("unique", "reserve")
            new_uid = unique_id_generator(controller, uid_key)
            old_uid = get_old_id(uid_key, controller)
            if new_uid != old_uid:
                safe_migrate_entity(Platform.TIME, old_uid, new_uid)

    # --- CONFIG ENTRY LOGIC ---
    if entry.unique_id != inverter_serial:
        _LOGGER.info("Migrating Config Entry ID from %s to %s", entry.unique_id, inverter_serial)
        hass.config_entries.async_update_entry(entry, unique_id=inverter_serial)

    return True


def _broken_dict_unique_id_matches(unique_id: str, unique_key: str) -> bool:
    """True when unique_id is a dict-stringified form for this unique key (#452)."""
    return f"'unique': '{unique_key}'" in unique_id


def _entity_sort_key(entry):
    """Oldest first; UIDs without data_type sort before those that embed it."""
    created = getattr(entry, "created_at", None)
    uid = entry.unique_id or ""
    has_data_type = "'data_type'" in uid
    return (created is None, created, has_data_type, entry.entity_id)


def _iter_sensor_unique_keys(sensors) -> list[str]:
    keys: list[str] = []
    for group in sensors:
        for entity in group.get("entities", []):
            if entity.get("type") == "reserve":
                continue
            uid_key = entity.get("unique")
            if uid_key:
                keys.append(uid_key)
    return keys


async def async_migrate_dict_unique_ids(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Rewrite dict-stringified unique_ids to stable keys; restore original entity_ids.

    Issue #452: SolisSensorGroup passed the whole entity dict into unique_id_generator,
    so definition changes (e.g. data_type=U32 in v4.2.0) created duplicate entities.
    For duplicates we remove the oldest registry row (frees the original entity_id,
    recorder history for that id remains) then rename the newest onto that entity_id
    with the stable unique_id so HA's rename migration carries post-upgrade history.
    """
    import homeassistant.helpers.entity_registry as er

    config = {**entry.data, **entry.options}
    inverter_serial = config.get(CONF_INVERTER_SERIAL)
    host = config.get("host")
    identification = config.get("identification")

    from types import SimpleNamespace

    controller = SimpleNamespace()
    controller.device_serial_number = inverter_serial
    controller.identification = identification
    controller.host = host

    inverter_model = config.get("model")
    if inverter_model is None:
        old_type = config.get("type", "hybrid")
        inverter_model = "S6-EH3P" if old_type == "hybrid" else ("WAVESHARE" if old_type == "hybrid-waveshare" else "S6-GR1P")

    inverter_template: InverterConfig | None = next((inv for inv in SOLIS_INVERTERS if inv.model == inverter_model), None)
    if inverter_template is None:
        _LOGGER.warning("Dict unique_id migration skipped: unknown model %s", inverter_model)
        return True

    user_options = inverter_options_from_config(config, inverter_template)
    inverter_config = inverter_template.clone_with_options(user_options, config.get("connection", "S2_WL_ST"))
    if inverter_config.type in [InverterType.STRING, InverterType.GRID]:
        from .sensor_data.string_sensors import string_sensors as sensors
    else:
        from .sensor_data.hybrid_sensors import hybrid_sensors as sensors

    unique_keys = _iter_sensor_unique_keys(sensors)
    ent_reg = er.async_get(hass)
    platforms = (Platform.SENSOR, Platform.NUMBER)

    # Index this config entry's entities once per platform.
    by_platform: dict[str, list] = {p: [] for p in platforms}
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if ent.domain in by_platform:
            by_platform[ent.domain].append(ent)

    for platform in platforms:
        entries = by_platform[platform]
        for unique_key in unique_keys:
            correct_uid = unique_id_generator(controller, unique_key)
            matches = [e for e in entries if e.unique_id == correct_uid or _broken_dict_unique_id_matches(e.unique_id or "", unique_key)]
            if not matches:
                continue

            # Drop stale refs after removals within this loop
            matches = [e for e in matches if ent_reg.async_get(e.entity_id) is not None]
            if not matches:
                continue

            if len(matches) == 1:
                sole = matches[0]
                if sole.unique_id != correct_uid:
                    try:
                        _LOGGER.info(
                            "Migrating dict unique_id for %s -> %s",
                            sole.entity_id,
                            correct_uid,
                        )
                        ent_reg.async_update_entity(sole.entity_id, new_unique_id=correct_uid)
                    except ValueError as err:
                        _LOGGER.error("Dict unique_id migration failed for %s: %s", sole.entity_id, err)
                continue

            matches_sorted = sorted(matches, key=_entity_sort_key)
            oldest = matches_sorted[0]
            newest = matches_sorted[-1]
            original_entity_id = oldest.entity_id
            newest_entity_id = newest.entity_id

            # Remove oldest and any middle ghosts to free original entity_id.
            for ghost in matches_sorted[:-1]:
                _LOGGER.info(
                    "Removing duplicate/orphan entity %s (unique_id=%s) to restore %s",
                    ghost.entity_id,
                    ghost.unique_id,
                    original_entity_id,
                )
                ent_reg.async_remove(ghost.entity_id)

            try:
                _LOGGER.info(
                    "Restoring %s onto original entity_id %s with stable unique_id",
                    newest_entity_id,
                    original_entity_id,
                )
                update_kwargs = {"new_unique_id": correct_uid}
                if newest_entity_id != original_entity_id:
                    update_kwargs["new_entity_id"] = original_entity_id
                ent_reg.async_update_entity(newest_entity_id, **update_kwargs)
            except ValueError as err:
                _LOGGER.error(
                    "Failed to restore %s -> %s: %s",
                    newest_entity_id,
                    original_entity_id,
                    err,
                )

    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    _LOGGER.debug("Migrating from version %s", config_entry.version)

    if config_entry.version <= 2:
        # Check if we have the serial right now
        if config_entry.data.get(CONF_INVERTER_SERIAL):
            await async_migrate_to_serial_ids(hass, config_entry)
        else:
            _LOGGER.info("Migration deferred: Waiting for Serial Number reconfigure.")
            return False

        hass.config_entries.async_update_entry(config_entry, version=3)

    if config_entry.version == 3:
        await async_migrate_dict_unique_ids(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, version=4)

    if config_entry.version == 4:
        _migrate_essential_only_to_poll_profile(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, version=5)

    if config_entry.version == 5 and config_entry.minor_version < 2:
        _migrate_keep_parallel_readings(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=2)

    _LOGGER.info("Migration to version %s.%s successful", config_entry.version, config_entry.minor_version)
    return True


def _migrate_keep_parallel_readings(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Keep polling the parallel-inverter readings on existing entries (#562).

    Registers 33243-33246 were polled for every install until they were gated on
    the parallel option, which defaults to off, so a parallel install may never
    have ticked it. Nothing in the entry tells the two apart, so every existing
    entry keeps the readings; a single-inverter install can switch them off in
    the options.
    """
    merged = {**config_entry.data, **config_entry.options}
    if CONF_PARALLEL_READINGS in merged:
        return
    hass.config_entries.async_update_entry(config_entry, data={**config_entry.data, CONF_PARALLEL_READINGS: True})
    _LOGGER.info("Kept the parallel inverter readings (33243-33246) polled for this existing entry")


def _migrate_essential_only_to_poll_profile(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Fold the `essential_only` boolean into the `poll_profile` select (#457).

    Both data and options are rewritten: setup merges {**data, **options}, so a
    leftover `essential_only` in options would shadow a migrated data key and
    quietly keep the old behaviour.
    """
    merged = {**config_entry.data, **config_entry.options}
    existing = merged.get(CONF_POLL_PROFILE)
    had_legacy_key = "essential_only" in config_entry.data or "essential_only" in config_entry.options

    if existing is not None and not had_legacy_key:
        return

    if existing is not None:
        # Already on a profile, but a stale boolean is still present. Keep the
        # chosen profile and drop the dead key rather than letting it linger.
        profile = existing
    else:
        profile = POLL_PROFILE_ESSENTIAL if merged.get("essential_only", False) else POLL_PROFILE_FULL

    data = {k: v for k, v in config_entry.data.items() if k != "essential_only"}
    options = {k: v for k, v in config_entry.options.items() if k != "essential_only"}
    data[CONF_POLL_PROFILE] = profile

    hass.config_entries.async_update_entry(config_entry, data=data, options=options)
    _LOGGER.info("Migrated essential_only=%s to poll_profile='%s'", merged.get("essential_only", False), profile)


async def _async_stop_on_shutdown(entry: ConfigEntry, _event: Event) -> None:
    """Stop polling and close the Modbus link once when Home Assistant stops."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return
    try:
        if runtime.data_retrieval is not None:
            # Keep the repair issues: see DataRetrieval.async_stop.
            await runtime.data_retrieval.async_stop(clear_issues=False)
    finally:
        # Also when stopping the poll raised: the link must be released either way.
        _LOGGER.debug("Home Assistant is stopping: closing Modbus connection for entry %s", entry.entry_id)
        runtime.controller.close_connection()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a Modbus config entry."""
    _LOGGER.debug("init async_unload_entry")

    # Unload platforms associated with this integration. SENSOR is forwarded
    # in async_setup_entry alongside PLATFORMS, so it must be unloaded here too —
    # otherwise a reload leaves the sensor platform set up and the next setup
    # fails with "config entry for solis_modbus.sensor has already been setup!".
    unload_ok = all(await asyncio.gather(*(hass.config_entries.async_forward_entry_unload(entry, platform) for platform in [Platform.SENSOR, *PLATFORMS])))

    # Clean up resources (per-entry state lives on entry.runtime_data, which HA
    # clears after unload; the shared register cache in hass.data survives on purpose)
    if unload_ok:
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None:
            if runtime.data_retrieval is not None:
                await runtime.data_retrieval.async_stop()
            _LOGGER.debug("Closing Modbus connection for entry %s", entry.entry_id)
            runtime.controller.close_connection()

    return unload_ok
