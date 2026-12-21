import logging
from unittest.mock import patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solis_modbus.client_manager import ModbusClientManager
from custom_components.solis_modbus.const import DOMAIN, VALUES
from custom_components.solis_modbus.data.enums import InverterFeature
from custom_components.solis_modbus.helpers import cache_save, notify_register_update


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["S6-EH1P", "S6-EA1P"])
async def test_setup_entry(hass: HomeAssistant, model):
    """Test setting up the integration."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",  # Match the serial to skip deferred migration logic
        data={
            "host": "1.2.3.4",
            "port": 502,
            "slave": 1,
            "inverter_serial": "SN123456",
            "model": model,
            "has_pv": model == "S6-EH1P",
            "has_generator": False,
            "has_hv_battery": False,
            "has_v2": True,
            "poll_interval_fast": 10,
            "poll_interval_normal": 15,
            "poll_interval_slow": 30,
        },
        title="Solis Inverter",
    )
    config_entry.add_to_hass(hass)

    with (
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connect", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connected", return_value=True),
        patch(
            "custom_components.solis_modbus.modbus_controller.ModbusController.async_read_input_register",
            return_value=[1, 2, 3],
        ),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.process_write_queue"),
        patch(
            "custom_components.solis_modbus.modbus_controller.ModbusController.async_read_holding_register",
            return_value=[1, 2, 3],
        ),
    ):
        # Setup the config entry
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        # Verify Config Entry is Loaded
        assert config_entry.state.value == "loaded"

        # Verify per-entry runtime data holds the controller and the entity lists
        assert DOMAIN in hass.data
        runtime = config_entry.runtime_data
        assert runtime is not None
        assert runtime.controller is not None
        assert runtime.data_retrieval is not None
        assert len(runtime.entities.get("sensor", [])) > 0

        if model == "S6-EA1P":
            # S6-EA1P6K-L is AC-coupled: use the ENERGY profile without
            # falling back to a PV hybrid to obtain storage controls.
            config = runtime.controller.inverter_config
            assert config.wattage_chosen == 6000
            assert InverterFeature.PV not in config.features
            assert not any(33049 in sensor.registrars for group in runtime.controller.sensor_groups for sensor in group.sensors)
            assert any(entity.name == "Storage Mode" for entity in runtime.entities["select"])
            time_registers = {entity._register for entity in runtime.entities["time"]}
            assert {43143, 43145, 43711, 43713} <= time_registers

        # Test unload
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()

        # HA clears runtime_data after unload
        assert getattr(config_entry, "runtime_data", None) is None


@pytest.mark.asyncio
async def test_setup_entry_missing_serial_raises_error(hass: HomeAssistant):
    """Test setup failure when serial is missing (ConfigEntryError)."""
    # Create an entry WITHOUT a serial number
    # We set version=4 to SKIP migration and force it to hit async_setup_entry
    config_entry = MockConfigEntry(domain=DOMAIN, data={"host": "1.2.3.4", "port": 502, "slave": 1, "model": "S6-EH1P"}, version=4)
    config_entry.add_to_hass(hass)

    # Now this will run async_setup_entry, fail the validation, and raise ConfigEntryError
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # ConfigEntryError results in 'setup_error'
    assert config_entry.state.value == "setup_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data_value", "options", "expected"),
    [
        (True, {}, True),
        (False, {"suppress_night_offline_issue": True}, True),
        # Options win over data, e.g. enabled at setup and later disabled in options.
        (True, {"suppress_night_offline_issue": False}, False),
    ],
)
async def test_setup_entry_passes_night_suppression_flag(hass: HomeAssistant, data_value, options, expected):
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={
            "host": "1.2.3.4",
            "port": 502,
            "slave": 1,
            "inverter_serial": "SN123456",
            "model": "S6-EH1P",
            "poll_interval_fast": 10,
            "poll_interval_normal": 15,
            "poll_interval_slow": 30,
            "suppress_night_offline_issue": data_value,
        },
        options=options,
        title="Solis Inverter",
    )
    config_entry.add_to_hass(hass)

    with (
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connect", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connected", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.async_read_input_register", return_value=[1, 2, 3]),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.process_write_queue"),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.async_read_holding_register", return_value=[1, 2, 3]),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.runtime_data.data_retrieval._suppress_night_issue is expected
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        # Entries from before the option existed keep syncing.
        ({}, {}, True),
        ({"clock_sync": False}, {}, False),
        ({"clock_sync": True}, {"clock_sync": False}, False),
    ],
)
async def test_setup_entry_clock_sync_option_controls_clock_sensor(hass: HomeAssistant, data, options, expected):
    """Disabling clock sync drops the derived sensor that writes the RTC (#516)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={
            "host": "1.2.3.4",
            "port": 502,
            "slave": 1,
            "inverter_serial": "SN123456",
            "model": "S6-EH1P",
            "poll_interval_fast": 10,
            "poll_interval_normal": 15,
            "poll_interval_slow": 30,
            **data,
        },
        options=options,
        title="Solis Inverter",
    )
    config_entry.add_to_hass(hass)

    with (
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connect", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connected", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.async_read_input_register", return_value=[1, 2, 3]),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.process_write_queue"),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.async_read_holding_register", return_value=[1, 2, 3]),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        derived = config_entry.runtime_data.controller._derived_sensors
        assert any(90007 in sensor.registrars for sensor in derived) is expected
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_setup_entry_logs_skipped_feature_groups_at_debug(hass: HomeAssistant, caplog):
    """Groups for features the user left unticked are routine skips, not warnings (#552)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={
            "host": "1.2.3.4",
            "port": 502,
            "slave": 1,
            "inverter_serial": "SN123456",
            "model": "S6-EH3P",
            "poll_profile": "essential",
            "has_generator": False,
            "has_ac_coupling": False,
            "has_parallel": False,
            "has_dual_meter": False,
            "poll_interval_fast": 10,
            "poll_interval_normal": 15,
            "poll_interval_slow": 30,
        },
        title="Solis Inverter",
    )
    config_entry.add_to_hass(hass)
    caplog.set_level(logging.DEBUG, logger="custom_components.solis_modbus")

    with (
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connect", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connected", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.async_read_input_register", return_value=[1, 2, 3]),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.process_write_queue"),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.async_read_holding_register", return_value=[1, 2, 3]),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()

    skips = [record for record in caplog.records if record.getMessage().startswith("Skipping sensor group")]
    # The dual meter, generator, parallel and AC coupling groups from the report.
    assert {"33300", "33316", "33530", "34243", "34445", "34496"} <= {record.getMessage().split("'")[1] for record in skips}
    assert {record.levelname for record in skips} == {"DEBUG"}
    # Features read as their config value, not the enum repr.
    assert "Skipping sensor group '33300' due to missing required features: dual_meter" in {record.getMessage() for record in skips}


@pytest.mark.asyncio
@pytest.mark.parametrize("options_flow_reloads", [True, False])
async def test_update_listener_only_without_options_flow_reload(hass: HomeAssistant, options_flow_reloads):
    """#565: with OptionsFlowWithReload (HA 2025.8+) no update listener may be
    registered, or reconfigure logs a deprecation warning and reloads twice.
    Older HA has no self-reloading options flow and needs the listener."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={
            "host": "1.2.3.4",
            "port": 502,
            "slave": 1,
            "inverter_serial": "SN123456",
            "model": "S6-EH1P",
            "has_v2": True,
            "poll_interval_fast": 10,
            "poll_interval_normal": 15,
            "poll_interval_slow": 30,
        },
        title="Solis Inverter",
    )
    config_entry.add_to_hass(hass)

    with (
        patch("custom_components.solis_modbus.OPTIONS_FLOW_RELOADS", options_flow_reloads),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connect", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connected", return_value=True),
        patch(
            "custom_components.solis_modbus.modbus_controller.ModbusController.async_read_input_register",
            return_value=[1, 2, 3],
        ),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.process_write_queue"),
        patch(
            "custom_components.solis_modbus.modbus_controller.ModbusController.async_read_holding_register",
            return_value=[1, 2, 3],
        ),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        assert len(config_entry.update_listeners) == (0 if options_flow_reloads else 1)

        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.update_listeners == []


def test_options_flow_base_matches_reload_flag():
    """The options flow reloads itself exactly when HA offers OptionsFlowWithReload."""
    from homeassistant import config_entries

    from custom_components.solis_modbus.compat import OPTIONS_FLOW_RELOADS
    from custom_components.solis_modbus.config_flow import ModbusOptionsFlowHandler

    assert OPTIONS_FLOW_RELOADS == hasattr(config_entries, "OptionsFlowWithReload")
    if OPTIONS_FLOW_RELOADS:
        assert issubclass(ModbusOptionsFlowHandler, config_entries.OptionsFlowWithReload)


@pytest.mark.asyncio
async def test_home_assistant_stopping_stops_polling_and_closes_the_link(hass: HomeAssistant):
    """HA does not unload entries when it stops. Without the stop listener the poll kept reconnecting
    until the process exited, and a datalogger serving one connection could keep that session."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={
            "host": "1.2.3.4",
            "port": 502,
            "slave": 1,
            "inverter_serial": "SN123456",
            "model": "S6-EH1P",
            "has_v2": True,
            "poll_interval_fast": 10,
            "poll_interval_normal": 15,
            "poll_interval_slow": 30,
        },
        title="Solis Inverter",
    )
    config_entry.add_to_hass(hass)

    with (
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connect", return_value=True),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.connected", return_value=True),
        patch(
            "custom_components.solis_modbus.modbus_controller.ModbusController.async_read_input_register",
            return_value=[1, 2, 3],
        ),
        patch("custom_components.solis_modbus.modbus_controller.ModbusController.process_write_queue"),
        patch(
            "custom_components.solis_modbus.modbus_controller.ModbusController.async_read_holding_register",
            return_value=[1, 2, 3],
        ),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        runtime = config_entry.runtime_data

        # A spy on the real manager, not a mock: the client must really be released, and a mock would leave
        # "1.2.3.4:502" in the singleton for the rest of the session.
        manager = ModbusClientManager.get_instance()
        with patch.object(manager, "release_client", wraps=manager.release_client) as release_client:
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await hass.async_block_till_done()

            assert runtime.data_retrieval._stopping is True
            assert runtime.controller._closed is True
            release_client.assert_called_once_with(runtime.controller.connection_id)
            assert runtime.controller.connection_id not in manager._clients

            # An unload after the stop must not release the client a second time.
            assert await hass.config_entries.async_unload(config_entry.entry_id)
            await hass.async_block_till_done()
            release_client.assert_called_once()


@pytest.mark.asyncio
async def test_entities_survive_rename_after_protocol_version_is_read(hass: HomeAssistant):
    """Renamed entities are added again with a string sw_version (issues #600, #601).

    Home Assistant removes and re-adds an entity when its entity ID changes, and
    2026.12+ refuses to add it when device_info holds a non-string sw_version.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={"host": "1.2.3.4", "port": 502, "slave": 1, "inverter_serial": "SN123456", "model": "S6-EH3P", "has_v2": True},
        version=4,
    )
    config_entry.add_to_hass(hass)

    with patch("custom_components.solis_modbus.data_retrieval.DataRetrieval.poll_controller"):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        controller = config_entry.runtime_data.controller

        cache_save(hass, controller, 35000, 0x0150)
        notify_register_update(hass, controller, 35000, 0x0150)
        await hass.async_block_till_done()
        assert controller.device_info["sw_version"] == "Protocol 1"

        # Pushed to the registry straight away, not only when an entity is added again.
        def device_versions():
            return [d.sw_version for d in dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)]

        assert device_versions() == ["Protocol 1"]
        registry = er.async_get(hass)
        model_entity = next(
            e.entity_id for e in er.async_entries_for_config_entry(registry, config_entry.entry_id) if e.unique_id.endswith("inverter_model_definition")
        )
        assert hass.states.get(model_entity).state.endswith("(Protocol 1)")

        for platform in ("sensor", "number", "switch", "select", "time"):
            old_id = next(
                e.entity_id for e in er.async_entries_for_config_entry(registry, config_entry.entry_id) if e.domain == platform and hass.states.get(e.entity_id)
            )
            new_id = f"{platform}.renamed"
            registry.async_update_entity(old_id, new_entity_id=new_id)
            await hass.async_block_till_done()
            assert hass.states.get(new_id) is not None
            assert hass.states.get(old_id) is None

        assert device_versions() == ["Protocol 1"]

        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_register_cache_exists_before_platforms_load(hass: HomeAssistant):
    """Platforms load concurrently, so none of them may depend on another creating the cache."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="SN123456",
        data={"host": "1.2.3.4", "port": 502, "slave": 1, "inverter_serial": "SN123456", "model": "S6-EH3P", "has_v2": True},
        version=4,
    )
    config_entry.add_to_hass(hass)
    cache_at_forward = []

    async def forward(entry, platforms):
        cache_at_forward.append(hass.data[DOMAIN].get(VALUES))

    with (
        patch("custom_components.solis_modbus.data_retrieval.DataRetrieval.poll_controller"),
        patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=forward),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert cache_at_forward == [{}]

        # The platforms were never set up, so there are none to unload.
        with patch.object(hass.config_entries, "async_forward_entry_unload", return_value=True):
            assert await hass.config_entries.async_unload(config_entry.entry_id)
