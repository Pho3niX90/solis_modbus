"""Battery details reported by the BMS (issue #606), checked against the reporter's
register dump and what the SolisCloud app showed for it.
"""

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.solis_modbus.const import CONTROLLER, REGISTER, SLAVE, VALUE
from custom_components.solis_modbus.data.enums import InverterFeature
from custom_components.solis_modbus.data_retrieval import DataRetrieval
from custom_components.solis_modbus.helpers import derived_sensor_is_supported, registers_declared_by
from custom_components.solis_modbus.sensor_data.hybrid_sensors import hybrid_sensors, hybrid_sensors_derived
from custom_components.solis_modbus.sensors.solis_base_sensor import SolisBaseSensor, SolisSensorGroup
from custom_components.solis_modbus.sensors.solis_derived_sensor import SolisDerivedSensor
from custom_components.solis_modbus.sensors.solis_sensor import SolisSensor

# Input registers from 34346 on, as posted in the issue.
DUMP = dict(enumerate([4560, 0, 3332, 3336, 159, 185, 1, 0, 1, 0, 1, 0, 1, 0, 0, 100, 218, 0, 16, 10, 0, 1541], start=34346))


def _controller():
    controller = MagicMock()
    controller.host = "1.2.3.4"
    controller.device_id = 1
    controller.device_serial_number = None
    controller.identification = None
    return controller


def _group(start):
    return next(g for g in hybrid_sensors if g.get("register_start") == start)


def test_dump_decodes_to_the_app_values():
    values = {}
    for start in (34346, 34360):
        group = SolisSensorGroup(hass=MagicMock(), definition=_group(start), controller=_controller())
        assert group.start_register == start
        for sensor in group.sensors:
            if sensor.name != "reserve":
                values[sensor.name] = sensor.convert_value([DUMP[r] for r in sensor.registrars])

    assert values == {
        "Battery Discharge Voltage Limitation (BMS)": pytest.approx(456.0),
        "Battery Min Cell Voltage (BMS)": pytest.approx(3.332),
        "Battery Max Cell Voltage (BMS)": pytest.approx(3.336),
        "Battery Min Cell Temperature (BMS)": pytest.approx(15.9),
        "Battery Max Cell Temperature (BMS)": pytest.approx(18.5),
        "Battery Installed Capacity (BMS)": 100,
        "Battery Cycles (BMS)": 218,
        "Battery Parallel Connections (BMS)": 0,
        "Battery Cells per Module (BMS)": 16,
        "Battery Modules in Series (BMS)": 10,
    }


@pytest.mark.parametrize("start", [34346, 34371, 34360])
def test_groups_read_contiguous_registers(start):
    """A gap would shift every value after it."""
    registers = [int(r) for e in _group(start)["entities"] for r in e["register"]]
    assert registers == list(range(start, start + len(registers)))


@pytest.mark.parametrize(
    ("unique", "feature"),
    [
        ("solis_modbus_inverter_battery_bms_state", InverterFeature.BATTERY),
        ("solis_modbus_inverter_battery2_bms_state", InverterFeature.BATTERY2),
    ],
)
def test_bms_state_only_created_with_its_battery(unique, feature):
    entity = next(e for e in hybrid_sensors_derived if e["unique"] == unique)
    known = registers_declared_by(hybrid_sensors)
    without = registers_declared_by(g for g in hybrid_sensors if feature not in g.get("feature_requirement", []))
    assert derived_sensor_is_supported(entity, known, known)
    assert not derived_sensor_is_supported(entity, without, known)


@pytest.mark.parametrize("register", [34347, 34372])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0b000, "Normal"),
        (0b001, "Charge Prohibited"),
        (0b010, "Discharge Prohibited"),
        (0b100, "Forced Charge Requested"),
        (0b110, "Discharge Prohibited, Forced Charge Requested"),
        (0b10000, "Normal"),  # reserved bit
    ],
)
def test_bms_state_text(hass: HomeAssistant, register, raw, expected):
    definition = next(e for e in hybrid_sensors_derived if e["register"] == [str(register)])
    base = SolisBaseSensor(
        hass=hass,
        controller=_controller(),
        unique_id=definition["unique"],
        name=definition["name"],
        registrars=[register],
        write_register=None,
        multiplier=definition["multiplier"],
        zero_valid_with=definition["zero_valid_with"],
    )
    sensor = SolisDerivedSensor(hass, base)
    with (
        patch.object(sensor, "schedule_update_ha_state"),
        patch("custom_components.solis_modbus.sensors.solis_base_sensor.cache_get", return_value=3332),  # cells reported
    ):
        sensor.handle_modbus_update({REGISTER: register, VALUE: raw, CONTROLLER: "1.2.3.4", SLAVE: 1})
    assert sensor.native_value == expected


def _poll(hass, registers, starts=(34346, 34360), previous=None):
    """State per entity name after one poll of ``registers``, delivered through the real entities."""
    controller = _controller()
    controller.poll_speed = {}
    entities = []
    for start in starts:
        group = SolisSensorGroup(hass=hass, definition=_group(start), controller=controller)
        entities += [SolisSensor(hass, s) for s in group.sensors if s.name != "reserve"]
    for definition in hybrid_sensors_derived:
        if definition["name"].endswith("BMS State") and int(definition["register"][0]) in registers:
            base = SolisBaseSensor(
                hass=hass,
                controller=controller,
                unique_id=definition["unique"],
                name=definition["name"],
                registrars=[int(r) for r in definition["register"]],
                write_register=None,
                multiplier=definition["multiplier"],
                zero_valid_with=definition["zero_valid_with"],
            )
            entities.append(SolisDerivedSensor(hass, base))

    states = {}
    with patch("custom_components.solis_modbus.sensors.solis_base_sensor.cache_get", side_effect=lambda h, c, reg: registers.get(reg)):
        for entity in entities:
            entity._attr_native_value = (previous or {}).get(entity.name)
            with patch.object(entity, "schedule_update_ha_state") as update:
                for register in entity.base_sensor.registrars:
                    entity.handle_modbus_update({REGISTER: register, VALUE: registers[register], CONTROLLER: "1.2.3.4", SLAVE: 1})
            # A held cycle count is left alone rather than written again.
            assert update.called or entity.native_value
            assert entity.available
            states[entity.name] = entity.native_value
    return states


def test_details_the_bms_does_not_send_are_unknown(hass: HomeAssistant):
    """Read live from an S6-EH1P whose BMS sends only the discharge limit and pack count."""
    registers = dict.fromkeys(range(34346, 34368), 0) | {34346: 422, 34363: 3}
    # 0.0 is what earlier versions stored and Home Assistant restores at startup.
    states = _poll(hass, registers, previous={"Battery Min Cell Voltage (BMS)": 0.0, "Battery Min Cell Temperature (BMS)": 0.0})
    assert {name: value for name, value in states.items() if value is not None} == {
        "Battery Discharge Voltage Limitation (BMS)": pytest.approx(42.2),
        "Battery Parallel Connections (BMS)": 3,
        "Battery BMS State": "Normal",
    }


def test_no_bms_data_is_all_unknown(hass: HomeAssistant):
    """The parallel slave on the same system has no BMS link: everything reads 0."""
    states = _poll(hass, dict.fromkeys(range(34346, 34368), 0))
    assert len(states) == 11
    assert set(states.values()) == {None}


def test_battery2_without_bms_data_is_unknown(hass: HomeAssistant):
    states = _poll(hass, dict.fromkeys(range(34371, 34377), 0), starts=(34371,))
    assert len(states) == 6
    assert set(states.values()) == {None}


def test_real_zeros_are_kept(hass: HomeAssistant):
    """0 °C cells, a new pack with 0 cycles and 0 parallel connections are real readings."""
    states = _poll(hass, DUMP | {34350: 0, 34351: 0, 34362: 0})
    assert states["Battery Min Cell Temperature (BMS)"] == 0
    assert states["Battery Max Cell Temperature (BMS)"] == 0
    assert states["Battery Cycles (BMS)"] == 0
    assert states["Battery Parallel Connections (BMS)"] == 0
    assert states["Battery BMS State"] == "Normal"


def test_flags_show_even_without_other_details(hass: HomeAssistant):
    states = _poll(hass, dict.fromkeys(range(34346, 34368), 0) | {34347: 1})
    assert states["Battery BMS State"] == "Charge Prohibited"


def test_cycle_count_survives_a_gap_in_the_bms_data(hass: HomeAssistant):
    """Going unknown would forget the count, and a stray 0 after it would be recorded as a reset."""
    empty = dict.fromkeys(range(34346, 34368), 0)
    states = _poll(hass, empty, previous={"Battery Cycles (BMS)": 218})
    assert states["Battery Cycles (BMS)"] == 218
    states = _poll(hass, DUMP | {34362: 0}, previous=states)
    assert states["Battery Cycles (BMS)"] == 218


def test_block_is_cached_before_entities_are_notified():
    """Cycles (34362) checks 34364/34365, which come later in the same block."""
    controller = _controller()
    group = SolisSensorGroup(hass=MagicMock(), definition=_group(34360), controller=controller)
    retrieval = DataRetrieval.__new__(DataRetrieval)
    retrieval.hass, retrieval.controller, retrieval._spike_counter = MagicMock(), controller, {}
    cache, cached_at_notify = {}, []
    module = "custom_components.solis_modbus.data_retrieval."
    with (
        patch(module + "cache_get", side_effect=lambda h, c, reg: cache.get(reg)),
        patch(module + "cache_save", side_effect=lambda h, c, reg, value: cache.update({reg: value})),
        patch(module + "notify_register_update", side_effect=lambda h, c, reg, value, poll_id: cached_at_notify.append((reg, value, len(cache)))),
    ):
        retrieval._apply_register_read_to_cache(group, [0, 0, 0, 0, 16, 10], [])
    assert cached_at_notify == [(34360, 0, 6), (34361, 0, 6), (34362, 0, 6), (34363, 0, 6), (34364, 16, 6), (34365, 10, 6)]


def test_zero_rule_only_reads_polled_registers():
    """A register no group polls is never cached, so it could not vouch for a 0."""
    polled = registers_declared_by(hybrid_sensors)
    for entity in [e for g in hybrid_sensors for e in g["entities"]] + hybrid_sensors_derived:
        assert set(entity.get("zero_valid_with") or []) <= polled
