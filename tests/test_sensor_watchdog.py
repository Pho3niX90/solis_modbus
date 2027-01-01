"""Issue #618: the poll interval is in seconds, so it must not add minutes to the watchdog."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solis_modbus.data.enums import PollSpeed
from custom_components.solis_modbus.sensors.solis_sensor import SolisSensor


def _sensor(poll_speed: PollSpeed, interval: int) -> SolisSensor:
    base_sensor = MagicMock(
        poll_speed=poll_speed,
        multiplier=1,
        device_class=None,
        hidden=False,
        enabled=True,
        controller=SimpleNamespace(poll_speed={poll_speed: interval}),
    )
    entity = SolisSensor(MagicMock(), base_sensor)
    entity.schedule_update_ha_state = MagicMock()
    return entity


@pytest.mark.parametrize(
    ("interval", "silence", "available"),
    [
        (10, timedelta(minutes=9), True),
        (10, timedelta(minutes=11), False),
        (30, timedelta(minutes=10), True),
        (30, timedelta(minutes=11), False),
        # A slow poll still gets its whole interval on top of the 10 minutes.
        (900, timedelta(minutes=24), True),
        (900, timedelta(minutes=26), False),
    ],
)
async def test_sensor_goes_unavailable_ten_minutes_after_a_missed_poll(interval, silence, available):
    entity = _sensor(PollSpeed.NORMAL, interval)
    entity._last_update = datetime.now(UTC) - silence

    await entity.async_update()

    assert entity._attr_available is available
