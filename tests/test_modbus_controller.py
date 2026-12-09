import asyncio
import logging
import struct
import time
import unittest
from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient
from pymodbus.exceptions import ModbusIOException

from custom_components.solis_modbus.client_manager import ModbusClientManager
from custom_components.solis_modbus.const import (
    CONN_TYPE_RTU_TCP,
    CONN_TYPE_SERIAL,
    CONN_TYPE_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
)
from custom_components.solis_modbus.data.enums import PollSpeed
from custom_components.solis_modbus.modbus_controller import WRITE_MAX_AGE, ModbusController
from custom_components.solis_modbus.serial_proxy import SerialProxyClient


class TestModbusControllerTCP(IsolatedAsyncioTestCase):
    """Test the ModbusController class with TCP connection."""

    def setUp(self):
        """Set up test fixtures."""
        self.hass = MagicMock()
        self.hass.bus.async_fire = MagicMock()

        # Mock the inverter config
        self.inverter_config = MagicMock()
        self.inverter_config.model = "Test Model"

        # Create a patcher for ModbusClientManager
        self.manager_patcher = patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager")
        self.mock_manager_class = self.manager_patcher.start()
        self.mock_manager = MagicMock()
        self.mock_manager_class.get_instance.return_value = self.mock_manager

        # Mock TCP Client
        self.mock_client = MagicMock()
        self.mock_manager.get_tcp_client.return_value = self.mock_client
        self.mock_manager.inter_frame_wait = AsyncMock()
        self.mock_manager.get_last_modbus_request = MagicMock(return_value=0.0)

        # Mock Lock
        self.mock_lock = MagicMock()
        self.mock_lock.__aenter__ = AsyncMock(return_value=None)
        self.mock_lock.__aexit__ = AsyncMock(return_value=None)
        self.mock_manager.get_client_lock.return_value = self.mock_lock

        # Create the controller with TCP connection
        self.controller = ModbusController(
            hass=self.hass,
            connection_type=CONN_TYPE_TCP,
            host="192.168.1.100",
            port=502,
            inverter_config=self.inverter_config,
            device_id=1,
            normal_poll=15,
            slow_poll=30,
        )
        self.controller.serial_number = "mock_sn"

    def tearDown(self):
        """Tear down test fixtures."""
        self.manager_patcher.stop()

    async def test_connect_success(self):
        """Test successful connection."""

        async def connect_side_effect():
            self.mock_client.connected = True
            return True

        self.mock_client.connect = AsyncMock(side_effect=connect_side_effect)
        self.mock_client.connected = False

        result = await self.controller.connect()

        self.assertTrue(result)
        self.mock_client.connect.assert_called_once()
        self.assertEqual(0, self.controller.connect_failures)

    async def test_connect_failure(self):
        """Test connection failure."""
        self.mock_client.connect = AsyncMock(return_value=False)
        self.mock_client.connected = False

        result = await self.controller.connect()

        self.assertFalse(result)
        self.mock_client.connect.assert_called_once()
        self.assertEqual(1, self.controller.connect_failures)

    async def test_connect_already_connected(self):
        """Test connection when already connected."""
        self.mock_client.connect = AsyncMock()
        self.mock_client.connected = True

        result = await self.controller.connect()

        self.assertTrue(result)
        self.mock_client.connect.assert_not_called()

    async def test_reads_skipped_when_reconnect_fails(self):
        """Issue #478: when the link is down and reconnect fails, no read is issued
        (pymodbus would only raise "Not connected" and log an error per group)."""
        self.mock_client.connect = AsyncMock(return_value=False)
        self.mock_client.connected = False
        self.mock_client.read_holding_registers = AsyncMock()
        self.mock_client.read_input_registers = AsyncMock()

        with self.assertNoLogs("custom_components.solis_modbus.modbus_controller", level="ERROR"):
            self.assertEqual((None, None), await self.controller.async_read_holding_registers_with_exception(43007, 1))
            self.assertEqual((None, None), await self.controller.async_read_input_registers_with_exception(33000, 1))
            self.assertIsNone(await self.controller.async_read_holding_register(43007, 1))
            self.assertIsNone(await self.controller.async_read_input_register(33000, 1))

        self.mock_client.read_holding_registers.assert_not_called()
        self.mock_client.read_input_registers.assert_not_called()
        self.assertEqual(4, self.mock_client.connect.await_count)

    async def test_async_read_input_register_success(self):
        """Test successful read of input register."""
        self.mock_client.connected = True
        mock_result = MagicMock()
        mock_result.registers = [42]
        mock_result.isError = MagicMock(return_value=False)
        self.mock_client.read_input_registers = AsyncMock(return_value=mock_result)

        result = await self.controller.async_read_input_register(100, 1)

        self.assertEqual([42], result)
        # TCP: slave is passed as parameter
        self.mock_client.read_input_registers.assert_called_once_with(address=100, count=1, device_id=1)

    async def test_async_read_input_register_failure(self):
        """Test failed read of input register."""
        self.mock_client.connected = True
        self.mock_client.read_input_registers = AsyncMock(side_effect=Exception("Test error"))

        result = await self.controller.async_read_input_register(100, 1)

        self.assertIsNone(result)

    async def test_async_read_holding_register_success(self):
        """Test successful read of holding register."""
        self.mock_client.connected = True
        mock_result = MagicMock()
        mock_result.registers = [42]
        mock_result.isError = MagicMock(return_value=False)
        self.mock_client.read_holding_registers = AsyncMock(return_value=mock_result)

        result = await self.controller.async_read_holding_register(100, 1)

        self.assertEqual([42], result)
        # TCP: slave is passed as parameter
        self.mock_client.read_holding_registers.assert_called_once_with(address=100, count=1, device_id=1)

    async def test_async_read_holding_register_failure(self):
        """Test failed read of holding register."""
        self.mock_client.connected = True
        self.mock_client.read_holding_registers = AsyncMock(side_effect=Exception("Test error"))

        result = await self.controller.async_read_holding_register(100, 1)

        self.assertIsNone(result)

    async def test_async_write_holding_register(self):
        """Test queuing a write to a holding register."""
        # Mock the write queue
        self.controller.write_queue = MagicMock()
        self.controller.write_queue.put = AsyncMock()

        await self.controller.async_write_holding_register(100, 42)

        self.controller.write_queue.put.assert_called_once_with((((100, 42, False),), ANY))

    async def test_async_write_holding_registers(self):
        """Test queuing a write to multiple holding registers."""
        # Mock the write queue
        self.controller.write_queue = MagicMock()
        self.controller.write_queue.put = AsyncMock()

        await self.controller.async_write_holding_registers(100, [42, 43])

        self.controller.write_queue.put.assert_called_once_with((((100, [42, 43], True),), ANY))

    async def _drain_write_queue(self, items, connected=None, on_write=None):
        """Run process_write_queue over (writes, queued_at) items; return the writes it executed."""
        executed = []

        async def execute(register, value):
            if on_write:
                on_write()
            executed.append((register, value))

        self.mock_client.connected = True
        if connected is not None:
            self.controller.connected = connected
        self.controller._execute_write_holding_register = AsyncMock(side_effect=execute)
        self.controller._execute_write_holding_registers = AsyncMock(side_effect=execute)
        for item in items:
            self.controller.write_queue.put_nowait(item)
        task = asyncio.create_task(self.controller.process_write_queue())
        await asyncio.wait_for(self.controller.write_queue.join(), 5)
        task.cancel()
        return executed

    async def test_process_write_queue_drops_stale_backlog(self):
        """Writes queued during an outage are dropped, not replayed late (#534)."""
        now = time.monotonic()
        backlog = [(((43129, 218 + i, False),), now - 100 + i * 5) for i in range(5)]
        fresh = (((43129, 0, False),), now)

        executed = await self._drain_write_queue([*backlog, fresh])

        self.assertEqual(executed, [(43129, 0)])

    async def test_process_write_queue_keeps_fresh_writes_in_order(self):
        """With no outage every write is sent, in order."""
        now = time.monotonic()
        items = [(((43135, 2, False),), now), (((43136, 30, False),), now), (((43110, [1, 2], True),), now)]

        executed = await self._drain_write_queue(items)

        self.assertEqual(executed, [(43135, 2), (43136, 30), (43110, [1, 2])])

    async def test_process_write_queue_judges_each_write_on_its_own_age(self):
        """A stale write just before a fresh combo doesn't take part of it down with it."""
        now = time.monotonic()
        items = [
            (((1, 0, False),), now - WRITE_MAX_AGE - 0.5),
            (((43135, 2, False),), now - WRITE_MAX_AGE + 0.5),
            (((43136, 30, False),), now - WRITE_MAX_AGE + 0.501),
        ]

        executed = await self._drain_write_queue(items)

        self.assertEqual(executed, [(43135, 2), (43136, 30)])

    async def test_process_write_queue_checks_age_after_an_outage(self):
        """A write that waits out an outage behind a sent one is judged after the wait."""
        polls = iter([True, False, True])  # first write sent, then the link drops
        clock = [time.monotonic()]
        items = [(((43135, 2, False),), clock[0]), (((43136, 47, False),), clock[0] + 0.5)]

        async def outage(_seconds):
            clock[0] += 900

        with patch("custom_components.solis_modbus.modbus_controller.time") as mock_time, patch("asyncio.sleep", side_effect=outage):
            mock_time.monotonic.side_effect = lambda: clock[0]
            executed = await self._drain_write_queue(items, connected=lambda: next(polls, True))

        self.assertEqual(executed, [(43135, 2)])

    async def test_write_batch_is_sent_whole(self):
        """A batch is one queue item, sent in order."""
        async with self.controller.write_batch():
            await self.controller.async_write_holding_register(43135, 2)
            await self.controller.async_write_holding_registers(43136, [30, 5])
        self.assertEqual(self.controller.write_queue.qsize(), 1)

        executed = await self._drain_write_queue([])

        self.assertEqual(executed, [(43135, 2), (43136, [30, 5])])

    async def test_write_batch_is_dropped_whole_when_stale(self):
        """An outage drops a whole batch, never half of it."""
        stale = time.monotonic() - WRITE_MAX_AGE - 1
        items = [(((43135, 2, False), (43136, 30, False), (43138, 5, False)), stale)]

        executed = await self._drain_write_queue(items)

        self.assertEqual(executed, [])

    async def test_write_batch_that_ages_out_while_sending_is_finished(self):
        """A batch fresh when it starts on a healthy link is sent whole."""
        clock = [1000.0]
        items = [(((43135, 2, False), (43136, 30, False), (43138, 5, False)), clock[0] - WRITE_MAX_AGE + 1)]

        def slow_write():
            clock[0] += 10  # the batch crosses WRITE_MAX_AGE after its first write

        with patch("custom_components.solis_modbus.modbus_controller.time") as mock_time:
            mock_time.monotonic.side_effect = lambda: clock[0]
            executed = await self._drain_write_queue(items, on_write=slow_write)

        self.assertEqual(executed, [(43135, 2), (43136, 30), (43138, 5)])

    async def test_write_batch_interrupted_by_an_outage_drops_the_rest(self):
        """If the link drops part-way through a batch, the rest isn't sent after the outage."""
        polls = iter([True, False, True])
        clock = [time.monotonic()]
        items = [(((43135, 2, False), (43136, 30, False), (43138, 5, False)), clock[0])]

        async def outage(_seconds):
            clock[0] += 900

        with patch("custom_components.solis_modbus.modbus_controller.time") as mock_time, patch("asyncio.sleep", side_effect=outage):
            mock_time.monotonic.side_effect = lambda: clock[0]
            with self.assertLogs("custom_components.solis_modbus.modbus_controller", "WARNING") as logs:
                executed = await self._drain_write_queue(items, connected=lambda: next(polls, True))

        self.assertEqual(executed, [(43135, 2)])
        self.assertIn("43136=30, 43138=5", logs.output[0])
        self.assertIn("part-way", logs.output[0])

    async def test_write_batch_raising_queues_nothing(self):
        """If the block raises, none of its writes are queued."""
        with self.assertRaises(ValueError):
            async with self.controller.write_batch():
                await self.controller.async_write_holding_register(43135, 2)
                raise ValueError
        self.assertTrue(self.controller.write_queue.empty())

    async def test_write_batch_leaves_other_writes_alone(self):
        """Writes from other tasks, other controllers or after the block are queued on their own."""
        other = ModbusController(
            hass=self.hass, connection_type=CONN_TYPE_TCP, host="192.168.1.101", port=502, inverter_config=self.inverter_config, device_id=1
        )
        async with self.controller.write_batch():
            await self.controller.async_write_holding_register(43135, 2)
            later = asyncio.create_task(self.controller.async_write_holding_register(1, 1))  # runs after the block closes
            await other.async_write_holding_register(2, 2)
            async with self.controller.write_batch():  # nested blocks join the outer batch
                await self.controller.async_write_holding_register(43136, 30)
        await later
        await self.controller.async_write_holding_register(3, 3)

        items = [self.controller.write_queue.get_nowait()[0] for _ in range(self.controller.write_queue.qsize())]
        self.assertEqual(items, [((43135, 2, False), (43136, 30, False)), ((1, 1, False),), ((3, 3, False),)])
        self.assertEqual(other.write_queue.get_nowait()[0], ((2, 2, False),))

    def test_poll_speed(self):
        """Test the poll_speed property."""
        expected = {PollSpeed.FAST: 5, PollSpeed.NORMAL: 15, PollSpeed.SLOW: 30}
        self.assertEqual(expected, self.controller.poll_speed)

    def test_model(self):
        """Test the model property."""
        self.assertEqual("Test Model", self.controller.model)

    def test_connected(self):
        """Test the connected method."""
        self.mock_client.connected = True
        self.assertTrue(self.controller.connected())

        self.mock_client.connected = False
        self.assertFalse(self.controller.connected())

    def test_disable_connection(self):
        """Test disabling the connection."""
        self.controller.disable_connection()
        self.assertFalse(self.controller.enabled)

    async def test_enable_connection(self):
        """Test enabling the connection."""
        self.controller.enable_connection()
        self.assertTrue(self.controller.enabled)


class TestModbusControllerSerial(IsolatedAsyncioTestCase):
    """Test the ModbusController class with Serial connection."""

    def setUp(self):
        """Set up test fixtures."""
        self.hass = MagicMock()
        self.hass.bus.async_fire = MagicMock()

        # Mock the inverter config
        self.inverter_config = MagicMock()
        self.inverter_config.model = "Test Model"

        # Create a patcher for ModbusClientManager
        self.manager_patcher = patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager")
        self.mock_manager_class = self.manager_patcher.start()
        self.mock_manager = MagicMock()
        self.mock_manager_class.get_instance.return_value = self.mock_manager

        # Mock Serial Client
        self.mock_client = MagicMock()
        self.mock_manager.get_serial_client.return_value = self.mock_client
        self.mock_manager.inter_frame_wait = AsyncMock()
        self.mock_manager.get_last_modbus_request = MagicMock(return_value=0.0)

        # Mock Lock
        self.mock_lock = MagicMock()
        self.mock_lock.__aenter__ = AsyncMock(return_value=None)
        self.mock_lock.__aexit__ = AsyncMock(return_value=None)
        self.mock_manager.get_client_lock.return_value = self.mock_lock

        # Create the controller with Serial connection
        self.controller = ModbusController(
            hass=self.hass,
            connection_type=CONN_TYPE_SERIAL,
            serial_port="/dev/ttyUSB0",
            baudrate=DEFAULT_BAUDRATE,
            bytesize=DEFAULT_BYTESIZE,
            parity=DEFAULT_PARITY,
            stopbits=DEFAULT_STOPBITS,
            inverter_config=self.inverter_config,
            device_id=1,
            fast_poll=5,
            normal_poll=15,
            slow_poll=30,
        )
        self.controller.serial_number = "mock_sn"

    def tearDown(self):
        """Tear down test fixtures."""
        self.manager_patcher.stop()

    def test_serial_port_attribute(self):
        """Test that serial port is set correctly."""
        self.assertEqual("/dev/ttyUSB0", self.controller.serial_port)
        self.assertEqual("/dev/ttyUSB0", self.controller.connection_id)

    def test_serial_parameters(self):
        """Test that serial parameters are set correctly."""
        self.assertEqual(DEFAULT_BAUDRATE, self.controller.baudrate)
        self.assertEqual(DEFAULT_BYTESIZE, self.controller.bytesize)
        self.assertEqual(DEFAULT_PARITY, self.controller.parity)
        self.assertEqual(DEFAULT_STOPBITS, self.controller.stopbits)

    def test_connection_id_serial(self):
        """Test that connection_id is set to serial_port for Serial connections."""
        self.assertEqual("/dev/ttyUSB0", self.controller.connection_id)

    async def test_connect_success(self):
        """Test successful connection."""

        async def connect_side_effect():
            self.mock_client.connected = True
            return True

        self.mock_client.connect = AsyncMock(side_effect=connect_side_effect)
        self.mock_client.connected = False

        result = await self.controller.connect()

        self.assertTrue(result)
        self.mock_client.connect.assert_called_once()
        self.assertEqual(0, self.controller.connect_failures)

    async def test_connect_failure(self):
        """Test connection failure."""
        self.mock_client.connect = AsyncMock(return_value=False)
        self.mock_client.connected = False

        result = await self.controller.connect()

        self.assertFalse(result)
        self.mock_client.connect.assert_called_once()
        self.assertEqual(2, self.controller.connect_failures)

    async def test_connect_already_connected(self):
        """Test connection when already connected."""
        self.mock_client.connect = AsyncMock()
        self.mock_client.connected = True

        result = await self.controller.connect()

        self.assertTrue(result)
        self.mock_client.connect.assert_not_called()

    async def test_serial_async_read_input_register_success(self):
        """Test successful read of input register."""
        self.mock_client.connected = True
        mock_result = MagicMock()
        mock_result.registers = [42]
        mock_result.isError = MagicMock(return_value=False)
        self.mock_client.read_input_registers = AsyncMock(return_value=mock_result)

        result = await self.controller.async_read_input_register(100, 1)

        self.assertEqual([42], result)
        self.mock_client.read_input_registers.assert_called_once_with(address=100, count=1, device_id=1)

    async def test_async_read_input_register_failure(self):
        """Test failed read of input register."""
        self.mock_client.connected = True
        self.mock_client.read_input_registers = AsyncMock(side_effect=Exception("Test error"))

        result = await self.controller.async_read_input_register(100, 1)

        self.assertIsNone(result)

    async def test_async_read_holding_register_success(self):
        """Test successful read of holding register."""
        self.mock_client.connected = True
        mock_result = MagicMock()
        mock_result.registers = [42]
        mock_result.isError = MagicMock(return_value=False)
        self.mock_client.read_holding_registers = AsyncMock(return_value=mock_result)

        result = await self.controller.async_read_holding_register(100, 1)

        self.assertEqual([42], result)
        self.mock_client.read_holding_registers.assert_called_once_with(address=100, count=1, device_id=1)

    async def test_async_read_holding_register_failure(self):
        """Test failed read of holding register."""
        self.mock_client.connected = True
        self.mock_client.read_holding_registers = AsyncMock(side_effect=Exception("Test error"))

        result = await self.controller.async_read_holding_register(100, 1)

        self.assertIsNone(result)

    async def test_async_write_holding_register(self):
        """Test queuing a write to a holding register."""
        # Mock the write queue
        self.controller.write_queue = MagicMock()
        self.controller.write_queue.put = AsyncMock()

        await self.controller.async_write_holding_register(100, 42)

        self.controller.write_queue.put.assert_called_once_with((((100, 42, False),), ANY))

    async def test_async_write_holding_registers(self):
        """Test queuing a write to multiple holding registers."""
        # Mock the write queue
        self.controller.write_queue = MagicMock()
        self.controller.write_queue.put = AsyncMock()

        await self.controller.async_write_holding_registers(100, [42, 43])

        self.controller.write_queue.put.assert_called_once_with((((100, [42, 43], True),), ANY))

    def test_poll_speed(self):
        """Test the poll_speed property."""
        expected = {PollSpeed.FAST: 5, PollSpeed.NORMAL: 15, PollSpeed.SLOW: 30}
        self.assertEqual(expected, self.controller.poll_speed)

    def test_model(self):
        """Test the model property."""
        self.assertEqual("Test Model", self.controller.model)

    def test_connected(self):
        """Test the connected method."""
        self.mock_client.connected = True
        self.assertTrue(self.controller.connected())

        self.mock_client.connected = False
        self.assertFalse(self.controller.connected())

    def test_disable_connection(self):
        """Test disabling the connection."""
        self.controller.disable_connection()
        self.assertFalse(self.controller.enabled)

    async def test_enable_connection(self):
        """Test enabling the connection."""
        self.controller.enable_connection()
        self.assertTrue(self.controller.enabled)


class TestModbusControllerSerialSlave(IsolatedAsyncioTestCase):
    """A serial controller must address its configured slave, not unit 1.

    Regression: the serial path assigned `client.slave = device_id` and sent
    requests without a device_id. pymodbus takes the unit as a request kwarg
    (default 1) and AsyncModbusSerialClient never reads `slave`, so every
    serial request went to unit 1 whatever slave ID was configured.
    """

    def setUp(self):
        self.manager_patcher = patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager")
        mock_manager = self.manager_patcher.start().get_instance.return_value
        mock_manager.inter_frame_wait = AsyncMock()
        mock_lock = MagicMock()
        mock_lock.__aenter__ = AsyncMock(return_value=None)
        mock_lock.__aexit__ = AsyncMock(return_value=None)
        mock_manager.get_client_lock.return_value = mock_lock

        # spec: a real serial client has no `slave` attribute to fall back on.
        self.mock_client = MagicMock(spec=AsyncModbusSerialClient)
        self.mock_client.connected = True
        mock_manager.get_serial_client.return_value = self.mock_client

        result = MagicMock()
        result.registers = [42]
        result.isError.return_value = False
        for method in ("read_input_registers", "read_holding_registers", "write_register", "write_registers"):
            setattr(self.mock_client, method, AsyncMock(return_value=result))

        self.controller = ModbusController(
            hass=MagicMock(),
            connection_type=CONN_TYPE_SERIAL,
            serial_port="/dev/ttyUSB0",
            inverter_config=MagicMock(),
            device_id=7,
        )

    def tearDown(self):
        self.manager_patcher.stop()

    async def test_reads_target_configured_slave(self):
        self.assertEqual([42], await self.controller.async_read_input_register(33000, 1))
        self.assertEqual([42], await self.controller.async_read_holding_register(43000, 1))

        self.mock_client.read_input_registers.assert_awaited_once_with(address=33000, count=1, device_id=7)
        self.mock_client.read_holding_registers.assert_awaited_once_with(address=43000, count=1, device_id=7)

    async def test_writes_target_configured_slave(self):
        with (
            patch("custom_components.solis_modbus.modbus_controller.cache_save"),
            patch("custom_components.solis_modbus.modbus_controller.notify_register_update"),
        ):
            self.assertIsNotNone(await self.controller._execute_write_holding_register(43110, 42))
            self.assertIsNotNone(await self.controller._execute_write_holding_registers(43141, [1, 2]))

        self.mock_client.write_register.assert_awaited_once_with(address=43110, value=42, device_id=7)
        self.mock_client.write_registers.assert_awaited_once_with(address=43141, values=[1, 2], device_id=7)

    async def test_unit_answers_probes_other_unit_without_counting_as_success(self):
        self.controller.inverter_config.probe_register = 35000

        self.assertTrue(await self.controller.async_unit_answers(1))

        self.mock_client.read_input_registers.assert_awaited_once_with(address=35000, count=1, device_id=1)
        self.assertFalse(self.controller.has_answered)

    async def test_read_from_configured_slave_marks_answered(self):
        self.assertFalse(self.controller.has_answered)
        await self.controller.async_read_input_register(33000, 1)
        self.assertTrue(self.controller.has_answered)

    async def test_unit_answers_false_on_error_or_timeout(self):
        self.controller.inverter_config.probe_register = 35000
        self.mock_client.read_input_registers.return_value.isError.return_value = True
        self.assertFalse(await self.controller.async_unit_answers(1))

        self.mock_client.read_input_registers.side_effect = TimeoutError
        self.assertFalse(await self.controller.async_unit_answers(1))


class TestModbusControllerInitialization(unittest.TestCase):
    """Test ModbusController initialization for different connection types."""

    def setUp(self):
        """Set up test fixtures."""
        self.hass = MagicMock()
        self.inverter_config = MagicMock()
        self.inverter_config.model = "Test Model"

        # Patch ModbusClientManager
        self.manager_patcher = patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager")
        self.mock_manager_class = self.manager_patcher.start()
        self.mock_manager = MagicMock()
        self.mock_manager_class.get_instance.return_value = self.mock_manager

        # Mock clients
        self.mock_tcp_client = MagicMock()
        self.mock_serial_client = MagicMock()
        self.mock_manager.get_tcp_client.return_value = self.mock_tcp_client
        self.mock_manager.get_serial_client.return_value = self.mock_serial_client
        self.mock_manager.get_client_lock.return_value = MagicMock()

    def tearDown(self):
        """Tear down test fixtures."""
        self.manager_patcher.stop()

    def test_tcp_client_initialization(self):
        """Test that TCP client is initialized correctly."""
        controller = ModbusController(
            hass=self.hass,
            connection_type=CONN_TYPE_TCP,
            host="192.168.1.100",
            port=502,
            inverter_config=self.inverter_config,
        )

        self.assertEqual(CONN_TYPE_TCP, controller.connection_type)
        self.assertEqual("192.168.1.100", controller.host)
        self.assertEqual(502, controller.port)
        self.assertEqual("192.168.1.100:502", controller.connection_id)
        self.mock_manager.get_tcp_client.assert_called_once_with("192.168.1.100", 502, rtu=False)

    def test_serial_client_initialization(self):
        """Test that Serial client is initialized correctly."""
        controller = ModbusController(
            hass=self.hass,
            connection_type=CONN_TYPE_SERIAL,
            serial_port="/dev/ttyUSB0",
            baudrate=9600,
            bytesize=8,
            parity="N",
            stopbits=1,
            inverter_config=self.inverter_config,
        )

        self.assertEqual(CONN_TYPE_SERIAL, controller.connection_type)
        self.assertEqual("/dev/ttyUSB0", controller.serial_port)
        self.assertEqual(9600, controller.baudrate)
        self.assertEqual("/dev/ttyUSB0", controller.connection_id)
        self.mock_manager.get_serial_client.assert_called_once_with("/dev/ttyUSB0", 9600, 8, "N", 1)

    def test_tcp_without_host_raises_error(self):
        """Test that TCP connection without host raises ValueError."""
        with self.assertRaises(ValueError) as context:
            ModbusController(hass=self.hass, connection_type=CONN_TYPE_TCP, port=502, inverter_config=self.inverter_config)
        self.assertIn("host is required", str(context.exception))

    def test_serial_without_port_raises_error(self):
        """Test that Serial connection without serial_port raises ValueError."""
        with self.assertRaises(ValueError) as context:
            ModbusController(hass=self.hass, connection_type=CONN_TYPE_SERIAL, baudrate=9600, inverter_config=self.inverter_config)
        self.assertIn("serial_port is required", str(context.exception))


class TestModbusControllerProperties(unittest.TestCase):
    """Test standard properties and methods of ModbusController."""

    def setUp(self):
        """Set up test fixtures."""
        self.hass = MagicMock()
        self.inverter_config = MagicMock()
        self.inverter_config.model = "Test Model"

        # Patch ModbusClientManager
        self.manager_patcher = patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager")
        self.mock_manager_class = self.manager_patcher.start()
        self.mock_manager = MagicMock()
        self.mock_manager_class.get_instance.return_value = self.mock_manager

        self.mock_manager.get_tcp_client.return_value = MagicMock()
        self.mock_manager.get_client_lock.return_value = MagicMock()
        self.mock_manager.inter_frame_wait = AsyncMock()
        self.mock_manager.get_last_modbus_request = MagicMock(return_value=0.0)

        self.sensor_groups = [MagicMock()]
        self.derived_sensors = [MagicMock()]

        self.controller = ModbusController(
            hass=self.hass,
            inverter_config=self.inverter_config,
            sensor_groups=self.sensor_groups,
            derived_sensors=self.derived_sensors,
            serial_number="SN123456",
            connection_type=CONN_TYPE_TCP,
            host="1.2.3.4",
        )

    def tearDown(self):
        """Tear down test fixtures."""
        self.manager_patcher.stop()

    def test_sw_version(self):
        """Test sw_version property."""
        self.assertEqual("N/A", self.controller.sw_version)

    def test_sensor_groups(self):
        """Test sensor_groups property."""
        self.assertEqual(self.sensor_groups, self.controller.sensor_groups)

    def test_derived_sensors(self):
        """Test derived_sensors property."""
        self.assertEqual(self.derived_sensors, self.controller.derived_sensors)

    def test_sensor_derived_groups(self):
        """Test sensor_derived_groups property."""
        self.assertEqual(self.derived_sensors, self.controller.sensor_derived_groups)

    def test_last_modbus_request(self):
        """Test last_modbus_request property."""
        # Initial value is 0
        self.assertEqual(0, self.controller.last_modbus_request)

    def test_last_modbus_success(self):
        """Test last_modbus_success property."""
        # Initial value is a datetime
        self.assertIsInstance(self.controller.last_modbus_success, datetime)

    def test_device_serial_number(self):
        """Test device_serial_number property."""
        self.assertEqual("SN123456", self.controller.device_serial_number)

    def test_close_connection(self):
        """Test close_connection method."""
        self.controller.close_connection()
        self.mock_manager.release_client.assert_called_once_with(self.controller.connection_id)


if __name__ == "__main__":
    unittest.main()


def _controller_failing_requests(client_spec, connection_type, error=None):
    """A connected controller whose every request raises like a pymodbus request that got no answer."""
    error = error or ModbusIOException("No response received after 3 retries, continue with next request")
    manager = MagicMock()
    manager.is_shared.return_value = False
    manager.inter_frame_wait = AsyncMock()
    lock = MagicMock()
    lock.__aenter__ = AsyncMock(return_value=None)
    lock.__aexit__ = AsyncMock(return_value=None)
    manager.get_client_lock.return_value = lock

    client = MagicMock(spec=client_spec)
    client.connected = True
    for method in ("read_input_registers", "read_holding_registers", "write_register", "write_registers"):
        setattr(client, method, AsyncMock(side_effect=error))
    manager.get_tcp_client.return_value = client
    manager.get_serial_client.return_value = client

    with patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager") as manager_class:
        manager_class.get_instance.return_value = manager
        controller = ModbusController(
            hass=MagicMock(),
            connection_type=connection_type,
            host="1.2.3.4" if connection_type in (CONN_TYPE_TCP, CONN_TYPE_RTU_TCP) else None,
            serial_port="/dev/ttyUSB0" if connection_type == CONN_TYPE_SERIAL else None,
            inverter_config=MagicMock(),
            device_id=1,
        )
    return controller, client


async def _fail_every_kind_of_request(controller):
    await controller.async_read_input_register(33000, 1)
    await controller.async_read_holding_register(43000, 1)
    await controller._execute_write_holding_registers(43141, [1, 2])
    await controller.async_unit_answers(2)


async def test_failed_requests_do_not_close_a_pymodbus_serial_client():
    controller, client = _controller_failing_requests(AsyncModbusSerialClient, CONN_TYPE_SERIAL)

    await _fail_every_kind_of_request(controller)

    client.close.assert_not_called()


async def test_unanswered_serial_read_is_flagged_and_cleared_by_the_next_read():
    controller, client = _controller_failing_requests(AsyncModbusSerialClient, CONN_TYPE_SERIAL)

    await controller.async_read_input_registers_with_exception(33000, 1)
    assert controller.last_read_unanswered is True

    client.read_input_registers.side_effect = None
    client.read_input_registers.return_value = MagicMock(isError=MagicMock(return_value=False), registers=[1])
    await controller.async_read_input_registers_with_exception(33000, 1)
    assert controller.last_read_unanswered is False


async def test_serial_send_errors_close_a_pymodbus_serial_client():
    """An error raised while sending skips pymodbus's own retry and disconnect bookkeeping, so close."""
    controller, client = _controller_failing_requests(AsyncModbusSerialClient, CONN_TYPE_SERIAL, error=OSError("write failed"))

    await _fail_every_kind_of_request(controller)

    assert client.close.call_count == 4
    assert controller.last_read_unanswered is False


async def test_failed_requests_close_a_tcp_client():
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)
    controller._client_manager.is_shared.return_value = False

    await _fail_every_kind_of_request(controller)

    assert client.close.call_count == 4
    assert controller.last_read_unanswered is False


async def test_unanswered_requests_leave_a_shared_tcp_link_open():
    """Issue #592: one inverter timing out on a shared Modbus TCP link must not close the socket under the others."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)
    controller._client_manager.is_shared.return_value = True

    await _fail_every_kind_of_request(controller)

    client.close.assert_not_called()
    controller._client_manager.is_shared.assert_called_with("1.2.3.4:502")
    await controller.async_read_input_registers_with_exception(33000, 1)
    assert controller.last_read_unanswered is True


async def test_send_errors_close_a_shared_tcp_link():
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP, error=OSError("write failed"))
    controller._client_manager.is_shared.return_value = True

    await _fail_every_kind_of_request(controller)

    assert client.close.call_count == 4
    assert controller.last_read_unanswered is False


async def test_queued_read_skips_cleanly_when_link_closes_before_lock_acquired(caplog):
    """If another controller closes the shared client while a read waits on poll_lock, skip instead of raising Not connected."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)
    lock = asyncio.Lock()
    controller.poll_lock = lock
    controller.last_read_unanswered = True

    for method_name, reader in (
        ("read_input_registers", controller.async_read_input_registers_with_exception),
        ("read_holding_registers", controller.async_read_holding_registers_with_exception),
    ):
        client.connected = True
        getattr(client, method_name).reset_mock()
        controller.last_read_unanswered = True
        await lock.acquire()
        task = asyncio.create_task(reader(33000, 1))
        await asyncio.sleep(0)  # passes connect() outside lock, now waiting on poll_lock
        client.connected = False
        lock.release()
        with caplog.at_level(logging.ERROR):
            caplog.clear()
            regs, exc = await task

        assert (regs, exc) == (None, None)
        assert controller.last_read_unanswered is False
        getattr(client, method_name).assert_not_called()
        assert caplog.records == []


async def test_failed_requests_close_an_esphome_serial_proxy_client():
    controller, client = _controller_failing_requests(SerialProxyClient, CONN_TYPE_SERIAL)

    await _fail_every_kind_of_request(controller)

    assert client.close.call_count == 4


async def test_unanswered_requests_leave_a_shared_rtu_over_tcp_link_open():
    """A lost RS485 frame behind a shared gateway is routine; closing would fail the other inverters on the bus."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_RTU_TCP)
    controller._client_manager.is_shared.return_value = True

    await _fail_every_kind_of_request(controller)

    client.close.assert_not_called()
    controller._client_manager.is_shared.assert_called_with("rtu_tcp:1.2.3.4:502")
    await controller.async_read_input_registers_with_exception(33000, 1)
    assert controller.last_read_unanswered is True


async def test_unanswered_requests_close_an_rtu_over_tcp_link_used_by_one_inverter():
    """Closing throws away a late answer that RTU (no transaction id) could take for the next request's."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_RTU_TCP)
    controller._client_manager.is_shared.return_value = False

    await _fail_every_kind_of_request(controller)

    assert client.close.call_count == 4
    assert controller.last_read_unanswered is False


async def test_send_errors_close_an_rtu_over_tcp_link():
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_RTU_TCP, error=OSError("write failed"))
    controller._client_manager.is_shared.return_value = True

    await _fail_every_kind_of_request(controller)

    assert client.close.call_count == 4


def _cancelled_request_error() -> ModbusIOException:
    """What pymodbus raises when the task awaiting an answer is cancelled (Home Assistant stopping, unload)."""
    try:
        try:
            raise asyncio.CancelledError
        except asyncio.CancelledError as exc:
            raise ModbusIOException("Request cancelled outside library.") from exc
    except ModbusIOException as error:
        return error


@pytest.mark.parametrize(
    "request_kind",
    [
        pytest.param(lambda controller: controller.async_read_input_register(33000, 1), id="read_input"),
        pytest.param(lambda controller: controller.async_read_input_registers_with_exception(33000, 1), id="read_input_with_exception"),
        pytest.param(lambda controller: controller.async_read_holding_register(43000, 1), id="read_holding"),
        pytest.param(lambda controller: controller.async_read_holding_registers_with_exception(43000, 1), id="read_holding_with_exception"),
        pytest.param(lambda controller: controller._execute_write_holding_register(43141, 1), id="write_single"),
        pytest.param(lambda controller: controller._execute_write_holding_registers(43141, [1, 2]), id="write_block"),
        pytest.param(lambda controller: controller.async_unit_answers(2), id="unit_probe"),
    ],
)
@pytest.mark.parametrize("connection_type", [CONN_TYPE_TCP, CONN_TYPE_RTU_TCP])
@pytest.mark.parametrize("shared", [False, True])
async def test_a_cancelled_request_is_cancelled_not_retried_on_a_new_link(request_kind, connection_type, shared):
    """A cancelled poll must stop: before, the ModbusIOException was swallowed and the next group reconnected."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, connection_type, error=_cancelled_request_error())
    controller._client_manager.is_shared.return_value = shared

    with pytest.raises(asyncio.CancelledError):
        await request_kind(controller)

    if shared:
        client.close.assert_not_called()
    else:
        client.close.assert_called_once()


async def test_a_cancelled_request_on_serial_is_cancelled_and_leaves_the_port_open():
    controller, client = _controller_failing_requests(AsyncModbusSerialClient, CONN_TYPE_SERIAL, error=_cancelled_request_error())

    with pytest.raises(asyncio.CancelledError):
        await controller.async_read_input_register(33000, 1)

    client.close.assert_not_called()


async def test_failed_request_closes_a_tcp_client_pymodbus_already_disconnected():
    """The close must not depend on client.connected: pymodbus may already have dropped the link itself."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)

    async def disconnect_during_read(**kwargs):
        client.connected = False
        raise ModbusIOException("No response received, connection closed")

    client.read_input_registers.side_effect = disconnect_during_read

    await controller.async_read_input_register(33000, 1)

    client.read_input_registers.assert_awaited_once()
    client.close.assert_called_once()


@pytest.mark.parametrize("reader", ["async_read_input_register", "async_read_holding_register"])
async def test_read_skips_when_the_link_drops_during_the_inter_frame_wait(reader):
    """pymodbus would otherwise open a socket of its own for the read, behind check_connection's back."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)

    async def link_drops_while_waiting(*args, **kwargs):
        client.connected = False

    controller._client_manager.inter_frame_wait.side_effect = link_drops_while_waiting

    assert await getattr(controller, reader)(33000, 1) is None

    client.read_input_registers.assert_not_called()
    client.read_holding_registers.assert_not_called()


async def test_read_skips_when_the_entry_unloads_during_the_inter_frame_wait():
    """A shared client stays connected for the other inverters after one entry releases it."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)

    async def unload_while_waiting(*args, **kwargs):
        controller._closed = True

    controller._client_manager.inter_frame_wait.side_effect = unload_while_waiting

    assert await controller.async_read_input_register(33000, 1) is None

    client.read_input_registers.assert_not_called()


@pytest.mark.parametrize("still_held", [True, False])
async def test_a_released_controller_closes_the_client_only_if_no_one_else_holds_it(still_held):
    """An unloaded inverter's late failure must not close the link its sibling still polls on."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)
    manager = ModbusClientManager()
    manager._clients = {controller.connection_id: {"client": client, "ref_count": 1}} if still_held else {}
    controller._client_manager = manager
    controller._closed = True

    controller._close_after_failed_request(ModbusIOException("No response received after 3 retries"))

    if still_held:
        client.close.assert_not_called()
    else:
        client.close.assert_called_once()


def test_close_connection_releases_the_client_once():
    """Home Assistant stopping closes the link; a later unload must not release a shared client again."""
    controller, _client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP)

    with patch("custom_components.solis_modbus.modbus_controller.ModbusClientManager") as manager_class:
        controller.close_connection()
        controller.close_connection()

    manager_class.get_instance.return_value.release_client.assert_called_once_with(controller.connection_id)


async def test_a_single_register_write_with_an_out_of_range_value_keeps_the_link():
    """pymodbus fails such a write locally (struct.error) before any I/O; that says nothing about the link."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP, error=struct.error("'H' format requires 0 <= number <= 65535"))

    assert await controller._execute_write_holding_register(43141, 65536) is None

    client.close.assert_not_called()


async def test_a_cancelled_request_is_logged_at_debug_level(caplog):
    """Every Home Assistant stop and reload cancels in-flight requests; that is no error."""
    controller, _client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP, error=_cancelled_request_error())

    with caplog.at_level("DEBUG"), pytest.raises(asyncio.CancelledError):
        await controller.async_read_input_register(33000, 1)

    assert "Request cancelled outside library" in caplog.text
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


async def test_write_worker_stops_when_a_write_is_cancelled():
    """On shutdown the write worker is cancelled mid-write: pymodbus wraps that in ModbusIOException, and the
    worker must end instead of swallowing it and waiting for the next write."""
    controller, client = _controller_failing_requests(AsyncModbusTcpClient, CONN_TYPE_TCP, error=_cancelled_request_error())
    controller.connect = AsyncMock(return_value=True)
    controller.connected = MagicMock(return_value=True)
    controller.write_queue.put_nowait(([(43141, 1, False)], time.monotonic()))

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(controller.process_write_queue(), timeout=2)

    client.write_register.assert_awaited_once()
