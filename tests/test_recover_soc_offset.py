"""Recover SOC (issue #596): 43481 "OverDischarge Hysteresis SOC", an offset (1-20%) above Overdischarge SOC (43011).

43811 is the Battery 2 copy: it reads the same value but ignored writes on the reporter's inverter.
"""

from unittest.mock import AsyncMock, MagicMock

from custom_components.solis_modbus.sensor_data.hybrid_sensors import hybrid_sensors
from custom_components.solis_modbus.sensors.solis_base_sensor import SolisSensorGroup
from custom_components.solis_modbus.sensors.solis_number_sensor import SolisNumberEntity


def _number():
    definition = next(g for g in hybrid_sensors if g["register_start"] == 43481)
    controller = MagicMock()
    controller.async_write_holding_register = AsyncMock()
    group = SolisSensorGroup(hass=MagicMock(), definition=definition, controller=controller)
    entity = SolisNumberEntity(MagicMock(), group.sensors[0])
    entity.schedule_update_ha_state = MagicMock()
    return group, entity, controller


def test_read_alone_so_a_rejecting_inverter_loses_nothing_else():
    group, _, _ = _number()
    assert group.start_register == 43481
    assert group.registrar_count == 1


def test_polled_late_so_an_unanswered_read_skips_only_the_pack_details():
    """A timeout ends the poll batch (#478); older models may not answer this register, so only the
    battery pack details (34360, #606) follow it. They come last so they can't block this control."""
    assert [g.get("register_start") for g in hybrid_sensors[-2:]] == [43481, 34360]


def test_bounds_and_enabled_by_default():
    _, entity, _ = _number()
    assert (entity.native_min_value, entity.native_max_value, entity.native_step) == (1, 20, 1)
    assert entity.entity_registry_enabled_default is True


def test_writes_the_offset_unscaled():
    _, entity, controller = _number()
    entity.set_native_value(5)
    controller.async_write_holding_register.assert_called_once_with(43481, 5)
