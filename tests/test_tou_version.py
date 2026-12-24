"""Issue #475: 33289 == 0xAA55 marks V2 time-of-use firmware."""

from unittest.mock import MagicMock, patch

import pytest

from custom_components.solis_modbus.const import DOMAIN, VALUES
from custom_components.solis_modbus.data.enums import PollSpeed
from custom_components.solis_modbus.data_retrieval import DataRetrieval
from custom_components.solis_modbus.helpers import tou_v2_active
from custom_components.solis_modbus.sensor_data.hybrid_sensors import hybrid_sensors
from custom_components.solis_modbus.sensors.solis_binary_sensor import SolisBinaryEntity


@pytest.mark.parametrize("value,expected", [(0xAA55, True), (0, False), (None, False)])
def test_tou_v2_active(value, expected):
    with patch("custom_components.solis_modbus.helpers.cache_get", return_value=value) as cache_get:
        assert tou_v2_active(MagicMock(), MagicMock()) is expected
    assert cache_get.call_args.args[2] == 33289


def test_tou_version_register_polled_in_own_group():
    group = next(g for g in hybrid_sensors if g["register_start"] == 33289)
    assert [e["register"] for e in group["entities"]] == [["33289"]]
    assert "feature_requirement" not in group


@pytest.mark.parametrize(
    "reads,published,v1_switch_available",
    [
        # #605: a stray read (or two in a row) on a V2 inverter is ignored, each time it happens
        ([0xAA55, 2, 0xAA55, 2, 2, 0xAA55, 2], [0xAA55] * 7, [False] * 7),
        # a lasting change is followed from the third read, and back to V2 at once
        ([0xAA55, 0, 0, 0, 0, 0xAA55], [0xAA55, 0xAA55, 0xAA55, 0, 0, 0xAA55], [False, False, False, True, True, False]),
        # V1 firmware is reported as read
        ([0, 2, 0], [0, 2, 0], [True, True, True]),
        # a stray first read is corrected by the next good one
        ([2, 0xAA55, 2], [2, 0xAA55, 0xAA55], [True, False, False]),
    ],
)
def test_stray_tou_version_reads_do_not_flip_the_v1_switch(reads, published, v1_switch_available):
    hass = MagicMock()
    hass.is_running = False
    hass.data = {DOMAIN: {VALUES: {}}}
    controller = MagicMock(host="10.0.0.1", device_id=1, connection_id="tcp:10.0.0.1:502")
    retrieval = DataRetrieval(hass, controller)
    group = MagicMock(start_register=33289, poll_speed=PollSpeed.SLOW)
    switch = SolisBinaryEntity(hass, controller, {"register": 43110, "bit_position": 1, "name": "Time of Use", "tou_v1": True})
    switch._attr_available = True

    seen, available = [], []
    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update") as notify:
        for value in reads:
            retrieval._apply_register_read_to_cache(group, [value], [])
            seen.append(notify.call_args.args[3])
            available.append(switch.available)

    assert seen == published
    assert available == v1_switch_available
