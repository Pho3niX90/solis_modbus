"""PV Shutdown keep-alive (issue #409): register 44280 self-reverts after the
RC timeout (43282), so the switch re-writes the bit inside that window while ON.
"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.solis_modbus.const import DOMAIN
from custom_components.solis_modbus.data.solis_config import SOLIS_INVERTERS
from custom_components.solis_modbus.helpers import cache_save
from custom_components.solis_modbus.sensor_data.switch_sensors import get_switch_sensors
from custom_components.solis_modbus.sensors.solis_binary_sensor import SolisBinaryEntity


def make_entity(cache=None):
    controller = MagicMock()
    controller.host = "1.2.3.4"
    controller.device_id = 1
    controller.connected.return_value = True
    controller.async_write_holding_register = AsyncMock()
    definition = {"name": "PV Shutdown", "bit_position": 4, "register": 44280, "write_register": None, "keep_alive": True}
    entity = SolisBinaryEntity(MagicMock(), controller, definition)
    return entity, controller, cache if cache is not None else {44280: 0, 43282: 5}


def cache_get_side_effect(cache):
    return lambda hass, controller, register: cache.get(register)


def test_pv_shutdown_definition_has_keep_alive():
    hybrid = next(inv for inv in SOLIS_INVERTERS if inv.model == "S6-EH1P")
    groups = get_switch_sensors(hybrid)
    pv = next(e for g in groups for e in g["entities"] if e["name"] == "PV Shutdown")
    assert pv.get("keep_alive") is True


@pytest.mark.asyncio
async def test_turn_on_writes_and_schedules_keep_alive():
    entity, controller, cache = make_entity()
    with (
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", side_effect=cache_get_side_effect(cache)),
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_save"),
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.async_call_later") as mock_later,
    ):
        await entity.async_turn_on()
    controller.async_write_holding_register.assert_awaited_once_with(44280, 16)  # bit 4 set
    mock_later.assert_called_once()
    # RC timeout 5 min -> refresh at 240 s (a minute inside the window)
    assert mock_later.call_args.args[1] == 240.0


@pytest.mark.asyncio
async def test_refresh_force_writes_even_when_cache_matches():
    """Device reverted to 0 but our cache still says 16 — refresh must write anyway."""
    entity, controller, cache = make_entity(cache={44280: 16, 43282: 5})
    entity._attr_is_on = True
    with (
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", side_effect=cache_get_side_effect(cache)),
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_save"),
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.async_call_later") as mock_later,
    ):
        await entity._keep_alive_refresh(None)
    controller.async_write_holding_register.assert_awaited_once_with(44280, 16)
    mock_later.assert_called_once()  # reschedules itself


@pytest.mark.asyncio
async def test_turn_off_cancels_keep_alive_and_clears_bit():
    entity, controller, cache = make_entity(cache={44280: 16, 43282: 5})
    unsub = MagicMock()
    entity._keep_alive_unsub = unsub
    with (
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", side_effect=cache_get_side_effect(cache)),
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_save"),
    ):
        await entity.async_turn_off()
    unsub.assert_called_once()
    assert entity._keep_alive_unsub is None
    controller.async_write_holding_register.assert_awaited_once_with(44280, 0)


@pytest.mark.asyncio
async def test_refresh_noop_when_switch_off():
    entity, controller, cache = make_entity()
    entity._attr_is_on = False
    with patch("custom_components.solis_modbus.sensors.solis_binary_sensor.async_call_later") as mock_later:
        await entity._keep_alive_refresh(None)
    controller.async_write_holding_register.assert_not_awaited()
    mock_later.assert_not_called()


def test_keep_alive_interval_bounds():
    entity, _, _ = make_entity()
    with patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", return_value=1):
        assert entity._keep_alive_interval() == 30.0  # 1-min timeout -> floor 30 s
    with patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", return_value=None):
        assert entity._keep_alive_interval() == 240.0  # default 5 min
    with patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", return_value=30):
        assert entity._keep_alive_interval() == 1740.0  # 30-min timeout


async def _set_up_pv_shutdown(hass):
    """A loaded config entry, its PV Shutdown switch and the mocked register write."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={"host": "1.2.3.4", "port": 502, "slave": 1, "inverter_serial": "SN123456", "model": "S6-EH3P", "has_v2": True},
        version=4,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    controller = entry.runtime_data.controller
    cache_save(hass, controller, 44280, 0)
    cache_save(hass, controller, 43282, 5)
    switch = next(e for e in entry.runtime_data.entities["switch"] if e.name == "PV Shutdown")
    return entry, switch


@pytest.fixture
def loaded_entry(enable_custom_integrations):
    controller = "custom_components.solis_modbus.modbus_controller.ModbusController."
    with (
        patch("custom_components.solis_modbus.data_retrieval.DataRetrieval.poll_controller"),
        patch(controller + "connected", return_value=True),
        patch(controller + "async_write_holding_register") as write,
    ):
        yield write


async def _rename(hass, entity_id, new_entity_id):
    er.async_get(hass).async_update_entity(entity_id, new_entity_id=new_entity_id)
    await hass.async_block_till_done()
    assert hass.states.get(new_entity_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(("elapsed", "remaining"), [(200, 40), (250, 0)])
async def test_rename_keeps_the_refresh_deadline(hass, loaded_entry, elapsed, remaining):
    """Renaming removes and re-adds the entity; the refresh must still come inside the RC timeout."""
    entry, switch = await _set_up_pv_shutdown(hass)
    with (
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.time.monotonic", return_value=1000.0) as clock,
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.async_call_later") as call_later,
    ):
        await switch.async_turn_on()
        assert call_later.call_args.args[1] == 240.0
        loaded_entry.reset_mock()

        clock.return_value += elapsed
        await _rename(hass, switch.entity_id, "switch.renamed")
        call_later.return_value.assert_called_once()  # the old timer is gone
        assert call_later.call_count == 2
        _, delay, refresh = call_later.call_args.args
        assert delay == remaining

        clock.return_value += remaining
        await refresh(None)
        loaded_entry.assert_awaited_once_with(44280, 16)
        assert call_later.call_count == 3
        assert call_later.call_args.args[1] == 240.0

        await switch.async_turn_off()
    assert switch._keep_alive_unsub is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_renamed_switch_is_refreshed_by_the_real_timer(hass, loaded_entry):
    entry, switch = await _set_up_pv_shutdown(hass)
    await switch.async_turn_on()
    await _rename(hass, switch.entity_id, "switch.renamed")
    loaded_entry.reset_mock()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=241))
    await hass.async_block_till_done()
    loaded_entry.assert_awaited_once_with(44280, 16)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_rename_during_a_refresh_keeps_one_timer(hass, loaded_entry):
    entry, switch = await _set_up_pv_shutdown(hass)
    await switch.async_turn_on()

    async def rename_during_write(*_args):
        er.async_get(hass).async_update_entity(switch.entity_id, new_entity_id="switch.renamed")
        for _ in range(20):
            await asyncio.sleep(0)
        assert hass.states.get("switch.renamed") is not None
        assert switch._keep_alive_unsub is None  # the running refresh arms the next one

    loaded_entry.reset_mock()
    loaded_entry.side_effect = rename_during_write
    switch._disarm_keep_alive()
    await switch._keep_alive_refresh(None)
    loaded_entry.assert_awaited_once()
    assert switch._keep_alive_unsub is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_turn_off_during_a_refresh_ends_the_keep_alive(hass, loaded_entry):
    entry, switch = await _set_up_pv_shutdown(hass)
    await switch.async_turn_on()

    async def turn_off_during_write(_register, value):
        if value:
            await switch.async_turn_off()

    loaded_entry.side_effect = turn_off_during_write
    switch._disarm_keep_alive()
    await switch._keep_alive_refresh(None)
    assert switch._keep_alive_unsub is None
    assert switch._keep_alive_due is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_failed_turn_on_does_not_start_the_keep_alive():
    """Nothing was written, so a shutdown seen later isn't ours to keep alive."""
    entity, controller, _ = make_entity()
    controller.async_read_holding_register = AsyncMock(return_value=None)
    with (
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.cache_get", return_value=None),
        patch("custom_components.solis_modbus.sensors.solis_binary_sensor.async_call_later") as mock_later,
    ):
        await entity.async_turn_on()
    controller.async_write_holding_register.assert_not_awaited()
    mock_later.assert_not_called()


@pytest.mark.asyncio
async def test_rename_does_not_start_a_refresh(hass, loaded_entry):
    """A shutdown Home Assistant didn't start (or already ended) isn't kept alive by a rename."""
    entry, switch = await _set_up_pv_shutdown(hass)
    switch._attr_is_on = True  # seen on the inverter, not turned on here
    await _rename(hass, switch.entity_id, "switch.renamed")
    assert switch._keep_alive_unsub is None

    await switch.async_turn_on()
    await switch.async_turn_off()
    await _rename(hass, "switch.renamed", "switch.renamed_again")
    assert switch._keep_alive_unsub is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_unload_stops_the_refresh_even_while_it_runs(hass, loaded_entry):
    entry, switch = await _set_up_pv_shutdown(hass)
    await switch.async_turn_on()

    async def unload_during_write(*_args):
        assert await hass.config_entries.async_unload(entry.entry_id)

    loaded_entry.side_effect = unload_during_write
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=241))
    await hass.async_block_till_done()
    assert loaded_entry.await_count == 2  # turn on, then the refresh
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert switch._keep_alive_unsub is None
