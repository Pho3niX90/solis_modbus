import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.solis_modbus.const import DOMAIN, VALUES
from custom_components.solis_modbus.data.enums import PollSpeed
from custom_components.solis_modbus.data_retrieval import DataRetrieval
from custom_components.solis_modbus.sensors.solis_base_sensor import SolisSensorGroup


@pytest.fixture(autouse=True)
def _real_register_image():
    """These mocks don't answer the blank image probe; tests for it are in test_blank_register_image.py."""
    with patch.object(DataRetrieval, "_image_is_blank", AsyncMock(return_value=False)):
        yield


class TestDataRetrieval(unittest.TestCase):
    """Test the DataRetrieval class."""

    def setUp(self):
        """Set up test fixtures."""
        # Mock Home Assistant
        self.hass = MagicMock()
        self.hass.is_running = True
        self.hass.create_task = MagicMock()
        self.hass.data = {DOMAIN: {VALUES: {}}}

        # Mock the ModbusController
        self.controller = MagicMock()
        self.controller.host = "192.168.1.100"
        self.controller.slave = 1
        self.controller.device_id = 1
        self.controller.connection_id = "192.168.1.100:502"
        self.controller.enabled = True
        self.controller.connected = MagicMock(return_value=True)
        self.controller.poll_speed = {PollSpeed.FAST: 5, PollSpeed.NORMAL: 15, PollSpeed.SLOW: 30}
        self.controller.async_read_holding_registers_with_exception = AsyncMock(side_effect=lambda start, count: ([1] * count, None))
        self.controller.async_read_input_registers_with_exception = AsyncMock(side_effect=lambda start, count: ([2] * count, None))

        # Create sensor groups for testing
        self.fast_group = MagicMock(spec=SolisSensorGroup)
        self.fast_group.poll_speed = PollSpeed.FAST
        self.fast_group.start_register = 1000
        self.fast_group.registrar_count = 10

        self.normal_group = MagicMock(spec=SolisSensorGroup)
        self.normal_group.poll_speed = PollSpeed.NORMAL
        self.normal_group.start_register = 2000
        self.normal_group.registrar_count = 10

        self.slow_group = MagicMock(spec=SolisSensorGroup)
        self.slow_group.poll_speed = PollSpeed.SLOW
        self.slow_group.start_register = 3000
        self.slow_group.registrar_count = 10

        self.once_group = MagicMock(spec=SolisSensorGroup)
        self.once_group.poll_speed = PollSpeed.ONCE
        self.once_group.start_register = 4000
        self.once_group.registrar_count = 10

        # Set up the controller's sensor groups
        self.controller.sensor_groups = [self.fast_group, self.normal_group, self.slow_group, self.once_group]

        # Create the DataRetrieval instance (keep patches active for the whole test)
        self._patcher_track = patch("custom_components.solis_modbus.data_retrieval.async_track_time_interval")
        self.mock_track_time = self._patcher_track.start()
        self.addCleanup(self._patcher_track.stop)
        self._patcher_notify = patch("custom_components.solis_modbus.data_retrieval.notify_register_update")
        self.mock_notify = self._patcher_notify.start()
        self.addCleanup(self._patcher_notify.stop)
        self.data_retrieval = DataRetrieval(self.hass, self.controller)

    async def test_check_connection_already_connected(self):
        """Test check_connection when already connected."""
        self.data_retrieval.connection_check = False
        self.controller.connected.return_value = True

        await self.data_retrieval.check_connection()

        self.mock_notify.assert_called_once()
        self.controller.connected.assert_called_once()
        # Should not attempt to connect if already connected
        self.controller.connect.assert_not_called()

    async def test_check_connection_not_connected(self):
        """Test check_connection when not connected."""
        self.data_retrieval.connection_check = False
        self.controller.connected.return_value = False
        self.controller.connect = AsyncMock(return_value=True)

        await self.data_retrieval.check_connection()

        self.mock_notify.assert_called_once()
        self.controller.connected.assert_called()
        self.controller.connect.assert_called_once()

    async def test_poll_controller(self):
        """Test poll_controller method."""
        # Mock the check_connection method
        self.data_retrieval.check_connection = AsyncMock()

        # Call the method
        await self.data_retrieval.poll_controller()

        # Verify check_connection was called
        self.data_retrieval.check_connection.assert_called_once()

        # Verify time interval tracking was set up
        self.assertEqual(3, self.mock_track_time.call_count)

        # Verify controller's process_write_queue was started
        self.hass.create_task.assert_called_once_with(self.controller.process_write_queue())

    async def test_modbus_update_all(self):
        """Test modbus_update_all method."""
        # Mock the update methods
        self.data_retrieval.modbus_update_fast = AsyncMock()
        self.data_retrieval.modbus_update_normal = AsyncMock()
        self.data_retrieval.modbus_update_slow = AsyncMock()

        # Call the method
        await self.data_retrieval.modbus_update_all()

        # Verify all update methods were called
        self.data_retrieval.modbus_update_fast.assert_called_once()
        self.data_retrieval.modbus_update_normal.assert_called_once()
        self.data_retrieval.modbus_update_slow.assert_called_once()

    async def test_modbus_update_fast(self):
        """Test modbus_update_fast method."""
        # Mock the get_modbus_updates method
        self.data_retrieval.get_modbus_updates = AsyncMock()

        # Call the method
        await self.data_retrieval.modbus_update_fast()

        # Verify get_modbus_updates was called with fast groups
        self.data_retrieval.get_modbus_updates.assert_called_once()
        args, kwargs = self.data_retrieval.get_modbus_updates.call_args
        self.assertEqual(PollSpeed.FAST, args[1])

        self.mock_notify.assert_called_once()

    async def test_modbus_update_normal(self):
        """Test modbus_update_normal method."""
        # Mock the get_modbus_updates method
        self.data_retrieval.get_modbus_updates = AsyncMock()

        # Call the method
        await self.data_retrieval.modbus_update_normal()

        # Verify get_modbus_updates was called with normal groups
        self.data_retrieval.get_modbus_updates.assert_called_once()
        args, kwargs = self.data_retrieval.get_modbus_updates.call_args
        self.assertEqual(PollSpeed.NORMAL, args[1])

    async def test_modbus_update_slow(self):
        """Test modbus_update_slow method."""
        # Mock the get_modbus_updates method
        self.data_retrieval.get_modbus_updates = AsyncMock()

        # Call the method
        await self.data_retrieval.modbus_update_slow()

        # Verify get_modbus_updates was called with slow groups
        self.data_retrieval.get_modbus_updates.assert_called_once()
        args, kwargs = self.data_retrieval.get_modbus_updates.call_args
        self.assertEqual(PollSpeed.SLOW, args[1])

    async def test_get_modbus_updates_controller_disabled(self):
        """Test get_modbus_updates when controller is disabled."""
        self.controller.enabled = False

        await self.data_retrieval.get_modbus_updates([self.fast_group], PollSpeed.FAST)

        # Should return early without doing anything
        self.controller.async_read_holding_registers_with_exception.assert_not_called()
        self.controller.async_read_input_registers_with_exception.assert_not_called()

    async def test_get_modbus_updates_controller_not_connected(self):
        """Test get_modbus_updates when controller is not connected."""
        self.controller.enabled = True
        self.controller.connected.return_value = False

        await self.data_retrieval.get_modbus_updates([self.fast_group], PollSpeed.FAST)

        # Should return early without doing anything
        self.controller.async_read_holding_registers_with_exception.assert_not_called()
        self.controller.async_read_input_registers_with_exception.assert_not_called()

    async def test_get_modbus_updates_success(self):
        """Test successful get_modbus_updates."""
        self.controller.async_read_holding_registers_with_exception = AsyncMock(side_effect=lambda start, count: ([42] * count, None))
        self.controller.async_read_input_registers_with_exception = AsyncMock(side_effect=lambda start, count: ([44] * count, None))

        # Call the method with a holding register group
        self.fast_group.start_register = 40000  # Holding register
        await self.data_retrieval.get_modbus_updates([self.fast_group], PollSpeed.FAST)

        # Verify the correct read method was called
        self.controller.async_read_holding_registers_with_exception.assert_called_once()
        self.controller.async_read_input_registers_with_exception.assert_not_called()

        # Call the method with an input register group
        self.controller.async_read_holding_registers_with_exception.reset_mock()
        self.controller.async_read_input_registers_with_exception.reset_mock()
        self.fast_group.start_register = 30000  # Input register
        await self.data_retrieval.get_modbus_updates([self.fast_group], PollSpeed.FAST)

        # Verify the correct read method was called
        self.controller.async_read_holding_registers_with_exception.assert_not_called()
        self.controller.async_read_input_registers_with_exception.assert_called_once()

        self.controller.async_read_input_registers_with_exception.assert_called_once()

    def test_spike_filtering(self):
        """Test spike filtering logic."""
        # Non-target register
        self.assertEqual(50, self.data_retrieval.spike_filtering(12345, 50))

        # Target register 33139
        reg = 33139

        # Initial non-spike
        self.assertEqual(50, self.data_retrieval.spike_filtering(reg, 50))

        # Spike check: value 0 should be ignored initially
        with patch("custom_components.solis_modbus.data_retrieval.cache_get", return_value=50):
            # 1st spike
            self.assertEqual(50, self.data_retrieval.spike_filtering(reg, 0))
            # 2nd spike
            self.assertEqual(50, self.data_retrieval.spike_filtering(reg, 0))
            # 3rd spike (accepted)
            self.assertEqual(0, self.data_retrieval.spike_filtering(reg, 0))

    async def test_concurrency_lock(self):
        """Test that get_modbus_updates respects concurrency."""
        # Manually set the group hash in poll_updating
        groups = [self.fast_group]
        group_hash = frozenset({g.start_register for g in groups})

        self.data_retrieval.poll_updating[PollSpeed.FAST][group_hash] = True

        await self.data_retrieval.get_modbus_updates(groups, PollSpeed.FAST)

        # Should return early
        self.controller.async_read_holding_registers_with_exception.assert_not_called()
        self.controller.async_read_input_registers_with_exception.assert_not_called()

    async def test_remove_once_groups(self):
        """Test that ONCE groups are removed after updating."""
        self.once_group.poll_speed = PollSpeed.ONCE
        self.controller.sensor_groups = [self.once_group, self.normal_group]
        self.controller.enabled = True
        self.controller.connected.return_value = True
        self.controller.async_read_holding_registers_with_exception = AsyncMock(side_effect=lambda start, count: ([1] * count, None))
        self.controller.async_read_input_registers_with_exception = AsyncMock(side_effect=lambda start, count: ([1] * count, None))

        await self.data_retrieval.get_modbus_updates([self.once_group], PollSpeed.NORMAL)

        # Check if once_group is removed from controller.sensor_groups
        self.assertNotIn(self.once_group, self.controller.sensor_groups)
        self.assertIn(self.normal_group, self.controller.sensor_groups)


def _make_stale_watchdog_fixture(last_success):
    """Build a DataRetrieval with a controller whose link state we fully control."""
    hass = MagicMock()
    hass.is_running = False  # don't kick off poll_controller in __init__
    controller = MagicMock()
    controller.host = "192.168.1.100"
    controller.slave = 1
    controller.device_id = 1
    controller.poll_speed = {PollSpeed.FAST: 5, PollSpeed.NORMAL: 15, PollSpeed.SLOW: 30}
    controller.last_modbus_success = last_success
    controller.connect = AsyncMock(return_value=True)
    retrieval = DataRetrieval(hass, controller)
    retrieval.first_poll = False
    return retrieval, controller


async def test_check_connection_stale_link_forces_reconnect():
    """Issue #411: a half-open socket reports connected() == True while every read
    fails. Once last_modbus_success is old enough, the watchdog must force-close
    the client and reconnect instead of trusting the zombie link forever."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    # connected: True on the initial check (zombie link) and the re-check under the lock, False after force_close
    controller.connected = MagicMock(side_effect=[True, True, False])

    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update"):
        await retrieval.check_connection()

    controller.force_close.assert_called_once()
    controller.connect.assert_awaited_once()


async def test_check_connection_healthy_link_returns_early():
    """A link with a recent successful read must not be torn down."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC))
    controller.connected = MagicMock(return_value=True)

    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update"):
        await retrieval.check_connection()

    controller.force_close.assert_not_called()
    controller.connect.assert_not_awaited()


def _sharing_controller(connection_id, last_success):
    other = MagicMock()
    other.connection_id = connection_id
    other.last_modbus_success = last_success
    other.has_answered = True
    return other


async def test_stale_inverter_leaves_a_link_another_inverter_still_uses_open():
    """Issue #581: one inverter on a shared link going quiet (night) must not close the link under the others."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    controller.connection_id = "/dev/ttyUSB0"
    controller.connected = MagicMock(return_value=True)
    others = [controller, _sharing_controller("/dev/ttyUSB0", datetime.now(UTC) - timedelta(seconds=20))]

    with (
        patch("custom_components.solis_modbus.data_retrieval.notify_register_update"),
        patch("custom_components.solis_modbus.data_retrieval.iter_controllers", return_value=others),
        patch.object(retrieval, "_update_connection_issue") as update_issue,
    ):
        await retrieval.check_connection()

    controller.force_close.assert_not_called()
    controller.connect.assert_not_awaited()
    update_issue.assert_called_once_with(False)


async def test_an_inverter_that_never_answered_does_not_keep_a_stale_link_open():
    """A controller just set up behind a dead link has last_modbus_success = now but has never answered."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    controller.connection_id = "/dev/ttyUSB0"
    controller.connected = MagicMock(side_effect=[True, True, False])
    newcomer = _sharing_controller("/dev/ttyUSB0", datetime.now(UTC))
    newcomer.has_answered = False

    with (
        patch("custom_components.solis_modbus.data_retrieval.notify_register_update"),
        patch("custom_components.solis_modbus.data_retrieval.iter_controllers", return_value=[controller, newcomer]),
    ):
        await retrieval.check_connection()

    controller.force_close.assert_called_once()


async def test_stale_link_is_closed_when_the_other_inverters_on_it_are_quiet_too():
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    controller.connection_id = "/dev/ttyUSB0"
    controller.connected = MagicMock(side_effect=[True, True, False])
    others = [
        controller,
        _sharing_controller("/dev/ttyUSB0", datetime.now(UTC) - timedelta(minutes=10)),
        _sharing_controller("10.0.0.9:502", datetime.now(UTC)),  # a different link answering doesn't count
    ]

    with (
        patch("custom_components.solis_modbus.data_retrieval.notify_register_update"),
        patch("custom_components.solis_modbus.data_retrieval.iter_controllers", return_value=others),
    ):
        await retrieval.check_connection()

    controller.force_close.assert_called_once()
    controller.connect.assert_awaited_once()


async def test_stale_link_is_closed_under_the_link_lock():
    """The close waits for a request another inverter has in flight on the shared link."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    controller.connected = MagicMock(side_effect=[True, True, False])
    lock = asyncio.Lock()
    controller.poll_lock = lock
    closed_while_locked = []
    controller.force_close = MagicMock(side_effect=lambda: closed_while_locked.append(lock.locked()))

    await lock.acquire()  # another inverter's request is in flight
    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update"):
        check = asyncio.create_task(retrieval.check_connection())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert closed_while_locked == []
        lock.release()
        await check

    assert closed_while_locked == [True]


async def test_stale_link_is_left_open_when_it_answered_while_waiting_for_the_lock():
    """Another inverter's read in flight succeeds while the watchdog waits: the link is alive, don't close it."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    controller.connected = MagicMock(return_value=True)
    lock = asyncio.Lock()
    controller.poll_lock = lock

    await lock.acquire()
    with (
        patch("custom_components.solis_modbus.data_retrieval.notify_register_update"),
        patch.object(retrieval, "_update_connection_issue") as update_issue,
    ):
        check = asyncio.create_task(retrieval.check_connection())
        await asyncio.sleep(0)
        controller.last_modbus_success = datetime.now(UTC)  # the read in flight answered
        lock.release()
        await check

    controller.force_close.assert_not_called()
    assert update_issue.call_args_list[-1].args == (False,)


async def test_stale_link_is_left_open_when_another_inverter_answered_while_waiting_for_the_lock():
    """This inverter stays quiet, but the other inverter's read in flight succeeds: the link is alive."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC) - timedelta(minutes=10))
    controller.connection_id = "/dev/ttyUSB0"
    controller.connected = MagicMock(return_value=True)
    lock = asyncio.Lock()
    controller.poll_lock = lock
    sibling = _sharing_controller("/dev/ttyUSB0", datetime.now(UTC) - timedelta(minutes=10))

    await lock.acquire()
    with (
        patch("custom_components.solis_modbus.data_retrieval.notify_register_update"),
        patch("custom_components.solis_modbus.data_retrieval.iter_controllers", return_value=[controller, sibling]),
        patch.object(retrieval, "_update_connection_issue") as update_issue,
    ):
        check = asyncio.create_task(retrieval.check_connection())
        await asyncio.sleep(0)
        sibling.last_modbus_success = datetime.now(UTC)  # the other inverter's read in flight answered
        lock.release()
        await check

    controller.force_close.assert_not_called()
    assert update_issue.call_args_list[-1].args == (False,)


async def test_link_is_stale_thresholds():
    retrieval, controller = _make_stale_watchdog_fixture(None)
    # No success recorded yet -> not stale (avoid reconnect storm at startup)
    assert retrieval._link_is_stale() is False

    # Threshold is max(120s, slowest poll speed * 3) = 120s here
    controller.last_modbus_success = datetime.now(UTC) - timedelta(seconds=60)
    assert retrieval._link_is_stale() is False
    controller.last_modbus_success = datetime.now(UTC) - timedelta(seconds=130)
    assert retrieval._link_is_stale() is True


async def test_poll_stops_after_link_drops():
    """Issue #478: a read that times out closes the link. The remaining groups in the
    batch must not each retry the connection and log "Not connected"."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC))
    controller.enabled = True
    groups = []
    for start in (43007, 43128, 43173, 43195):
        group = MagicMock(spec=SolisSensorGroup)
        group.poll_speed = PollSpeed.SLOW
        group.start_register = start
        group.registrar_count = 1
        groups.append(group)
    controller.sensor_groups = list(groups)

    link_up = True

    async def read(start, count):
        nonlocal link_up
        if start == 43128:
            link_up = False  # "No response received" -> controller closes the client
            return None, None
        return [1] * count, None

    controller.connected = MagicMock(side_effect=lambda: link_up)
    controller.async_read_holding_registers_with_exception = AsyncMock(side_effect=read)

    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update"):
        await retrieval.get_modbus_updates(groups, PollSpeed.SLOW)

    read_starts = [c.args[0] for c in controller.async_read_holding_registers_with_exception.await_args_list]
    assert read_starts == [43007, 43128]
    assert retrieval.poll_updating[PollSpeed.SLOW] == {}


async def test_poll_continues_after_failure_when_link_up():
    """A failed group that leaves the link connected must not abort the batch."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC))
    controller.enabled = True
    controller.connected = MagicMock(return_value=True)
    groups = []
    for start in (43007, 43128, 43173):
        group = MagicMock(spec=SolisSensorGroup)
        group.poll_speed = PollSpeed.SLOW
        group.start_register = start
        group.registrar_count = 1
        groups.append(group)
    controller.sensor_groups = list(groups)
    controller.async_read_holding_registers_with_exception = AsyncMock(side_effect=lambda start, count: (None, None) if start == 43128 else ([1] * count, None))

    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update"):
        await retrieval.get_modbus_updates(groups, PollSpeed.SLOW)

    assert controller.async_read_holding_registers_with_exception.await_count == 3


async def test_poll_stops_after_an_unanswered_serial_read():
    """On serial an unanswered read leaves the port open (other inverters share it), so connected()
    stays True; the batch must still stop instead of spending ~2 s of retries on every group."""
    retrieval, controller = _make_stale_watchdog_fixture(datetime.now(UTC))
    controller.enabled = True
    controller.connected = MagicMock(return_value=True)
    groups = []
    for start in (43007, 43128, 43173):
        group = MagicMock(spec=SolisSensorGroup)
        group.poll_speed = PollSpeed.SLOW
        group.start_register = start
        group.registrar_count = 1
        groups.append(group)
    controller.sensor_groups = list(groups)

    async def read(start, count):
        controller.last_read_unanswered = start == 43128
        return (None, None) if start == 43128 else ([1] * count, None)

    controller.async_read_holding_registers_with_exception = AsyncMock(side_effect=read)

    with patch("custom_components.solis_modbus.data_retrieval.notify_register_update"):
        await retrieval.get_modbus_updates(groups, PollSpeed.SLOW)

    read_starts = [c.args[0] for c in controller.async_read_holding_registers_with_exception.await_args_list]
    assert read_starts == [43007, 43128]


async def test_poll_controller_starts_write_queue_as_background_task():
    """Issue #546: process_write_queue() runs until it is cancelled, and entries are not
    unloaded at shutdown, so as a tracked task it kept Home Assistant waiting ("was still
    running after final writes shutdown stage"). A background task is cancelled by HA
    when it stops instead."""
    retrieval, controller = _make_stale_watchdog_fixture(None)
    hass = retrieval.hass
    retrieval.check_connection = AsyncMock()

    with patch("custom_components.solis_modbus.data_retrieval.async_track_time_interval"):
        await retrieval.poll_controller()

    hass.async_create_background_task.assert_called_once()
    assert hass.async_create_background_task.call_args.args[0] is controller.process_write_queue.return_value
    hass.async_create_task.assert_not_called()
    assert retrieval._write_task is hass.async_create_background_task.return_value


async def test_poll_controller_stopped_during_connect_wait_starts_nothing():
    """At startup poll_controller runs as the started-event listener, not as _poll_task, so
    async_stop cannot cancel it. Stopped while it waits for the connection, it must not start
    polling or the write queue afterwards: nothing would cancel them until HA restarts."""
    retrieval, _ = _make_stale_watchdog_fixture(None)
    hass = retrieval.hass

    async def stop_during_wait(*_args):
        await retrieval.async_stop()

    retrieval.check_connection = AsyncMock(side_effect=stop_during_wait)

    with patch("custom_components.solis_modbus.data_retrieval.async_track_time_interval") as track:
        await retrieval.poll_controller(event=MagicMock())

    track.assert_not_called()
    hass.async_create_background_task.assert_not_called()
    assert retrieval._unsub_listeners == []
    assert retrieval._write_task is None


async def test_async_stop_cancels_write_queue_task():
    """Unload/reload still cancels the write queue task itself and waits for it."""
    retrieval, _ = _make_stale_watchdog_fixture(None)
    task = asyncio.create_task(asyncio.Event().wait())
    retrieval._write_task = task

    await retrieval.async_stop()

    assert task.cancelled()
    assert retrieval._write_task is None


async def test_async_stop_on_shutdown_keeps_repair_issues():
    """The stop event comes before the issue registry is saved: deleting the issues then wiped a user's
    "Ignore" on them at every restart. Unload (the default) still deletes them."""
    retrieval, _ = _make_stale_watchdog_fixture(None)
    retrieval._entry_id = "entry1"

    with patch("custom_components.solis_modbus.data_retrieval.ir") as ir:
        await retrieval.async_stop(clear_issues=False)
        ir.async_delete_issue.assert_not_called()

    retrieval, _ = _make_stale_watchdog_fixture(None)
    retrieval._entry_id = "entry1"
    retrieval._issue_raised = True
    with patch("custom_components.solis_modbus.data_retrieval.ir") as ir:
        await retrieval.async_stop()
        assert ir.async_delete_issue.called
