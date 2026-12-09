import asyncio
import contextvars
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from homeassistant.helpers.device_registry import DeviceInfo
from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient
from pymodbus.exceptions import ModbusIOException

from custom_components.solis_modbus.client_manager import ModbusClientManager, connection_key
from custom_components.solis_modbus.const import (
    CONN_TYPE_RTU_TCP,
    CONN_TYPE_SERIAL,
    CONN_TYPE_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    DOMAIN,
    MANUFACTURER,
    MODBUS_ACKNOWLEDGE,
)
from custom_components.solis_modbus.data.enums import PollSpeed
from custom_components.solis_modbus.data.solis_config import InverterConfig
from custom_components.solis_modbus.helpers import cache_save, notify_register_update
from custom_components.solis_modbus.sensors.solis_base_sensor import SolisSensorGroup
from custom_components.solis_modbus.sensors.solis_derived_sensor import SolisDerivedSensor

_LOGGER = logging.getLogger(__name__)


def is_number(value) -> bool:
    """Check if a value is a finite number (replaces removed homeassistant.helpers.template.is_number)."""
    if isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (ValueError, TypeError):
        return False
    return number == number and number not in (float("inf"), float("-inf"))


# Modbus exception codes we treat as address/map issues worth splitting reads (see data_retrieval recovery).
RECOVERABLE_REGISTER_READ_EXCEPTIONS = frozenset({2, 3})

# Gateway-generated exception codes (10 = Gateway Path Unavailable, 11 = Gateway Target Device Failed to
# Respond). These come from a TCP-to-RS485 bridge when the downstream bus/inverter is dead, so they must
# not count as a live inverter reply for shared-link watchdogs.
_GATEWAY_EXCEPTION_CODES = frozenset({10, 11})

# Queued writes older than this are dropped instead of sent late (#534): after a
# link outage, a backlog of control setpoints must not replay minutes later.
WRITE_MAX_AGE = 30  # s

# The write batch open in the current task (see ModbusController.write_batch).
_current_write_batch: contextvars.ContextVar = contextvars.ContextVar("solis_write_batch", default=None)


class _WriteBatch:
    """Writes collected by ModbusController.write_batch, queued as one item."""

    def __init__(self, controller):
        self.controller = controller
        self.writes = []
        self.open = True


def _exception_code_from_modbus_result(result) -> int | None:
    """Best-effort Modbus exception code from a pymodbus response object."""
    return getattr(result, "exception_code", None)


def _was_cancelled(error: BaseException) -> bool:
    """True when pymodbus failed a request because its task was cancelled.

    pymodbus wraps the cancellation in ModbusIOException("Request cancelled outside library."). That happens on
    every Home Assistant stop and entry reload, so it is no error worth logging as one.
    """
    return isinstance(error.__cause__, asyncio.CancelledError)


def _log_failure(error: BaseException, message: str) -> None:
    """Log a failed request as an error, or at debug level when it was only cancelled."""
    (_LOGGER.debug if _was_cancelled(error) else _LOGGER.error)(message)


class ModbusController:
    def __init__(
        self,
        hass,
        inverter_config: InverterConfig,
        sensor_groups: list[SolisSensorGroup] = None,
        derived_sensors: list[SolisDerivedSensor] = None,
        device_id=1,
        fast_poll=5,
        normal_poll=15,
        slow_poll=30,
        connection_type=CONN_TYPE_TCP,
        # TCP parameters
        host=None,
        port=502,
        identification=None,
        # Serial parameters
        serial_port=None,
        baudrate=DEFAULT_BAUDRATE,
        bytesize=DEFAULT_BYTESIZE,
        parity=DEFAULT_PARITY,
        stopbits=DEFAULT_STOPBITS,
        serial_number=None,
    ):
        """
        Initialize ModbusController with support for both TCP and Serial connections.

        Args:
            hass: Home Assistant instance
            inverter_config: Inverter configuration object
            connection_type: CONN_TYPE_TCP, CONN_TYPE_RTU_TCP or CONN_TYPE_SERIAL

            TCP parameters:
                host: IP address or hostname for TCP connection
                port: Port number for TCP connection (default 502)

            Serial parameters:
                serial_port: Serial port path (e.g., /dev/ttyUSB0)
                baudrate: Serial baud rate (default 9600)
                bytesize: Number of data bits (default 8)
                parity: Parity setting - 'N', 'E', or 'O' (default 'N')
                stopbits: Number of stop bits (default 1)
        """
        self.hass = hass
        self.connection_type = connection_type
        self.device_id = device_id
        self.slave = device_id  # Alias for device_id
        self.serial_number = serial_number
        self.identification = identification

        # Use ModbusClientManager to get shared client, lock, and per-link timing shared by all slaves.
        self._client_manager = ModbusClientManager.get_instance()
        manager = self._client_manager

        # Connection-specific setup
        if connection_type in (CONN_TYPE_TCP, CONN_TYPE_RTU_TCP):
            if not host:
                raise ValueError("host is required for TCP connection")

            self.host = host
            self.port = port

            self.connection_id = connection_key(connection_type, host, port)
            self.client: AsyncModbusTcpClient | AsyncModbusSerialClient = manager.get_tcp_client(host, port, rtu=connection_type == CONN_TYPE_RTU_TCP)
        elif connection_type == CONN_TYPE_SERIAL:
            if not serial_port:
                raise ValueError("serial_port is required for Serial connection")
            self.serial_port = serial_port
            self.baudrate = baudrate
            self.bytesize = bytesize
            self.parity = parity
            self.stopbits = stopbits
            self.connection_id = connection_key(connection_type, serial_port=serial_port)
            # For serial, set host to serial_port for backwards compatibility with logging
            self.host = serial_port
            self.client: AsyncModbusTcpClient | AsyncModbusSerialClient = manager.get_serial_client(serial_port, baudrate, bytesize, parity, stopbits)
        else:
            raise ValueError(f"Unsupported connection type: {connection_type}")

        self.connect_failures = 0
        # Successful connects so far: tells callers the link was re-established.
        self.connection_count = 0
        self._data_received = False
        self._poll_interval_fast = fast_poll
        self._poll_interval_normal = normal_poll
        self._poll_interval_slow = slow_poll
        self._model = inverter_config.model
        self.inverter_config = inverter_config
        self._sw_version = "N/A"
        self.enabled = True
        self._closed = False
        self._last_attempt = 0  # Track last connection attempt time
        self._sensor_groups = sensor_groups
        self._derived_sensors = derived_sensors
        self.poll_lock = manager.get_client_lock(self.connection_id)

        # Modbus Write Queue
        # Items are (writes, queued_at): writes is a tuple of (register, value,
        # multiple), sent in order or dropped together once queued_at is too old.
        self.write_queue = asyncio.Queue()
        self._last_modbus_success = datetime.now(UTC)
        # Monotonic time of the last Modbus response frame of any kind (including exception
        # responses such as exc 5): proves the underlying link is alive for shared-bus watchdogs.
        self.last_modbus_reply: float | None = None
        # Whether this inverter has answered a read since startup (unlike
        # _last_modbus_success, which starts at "now").
        self.has_answered = False
        # Whether the last register read got no answer while the link stayed open (serial,
        # or shared Modbus TCP / RTU-over-TCP): the poll batch stops on it, as it does on
        # single-inverter TCP when the failed read closes the link.
        self.last_read_unanswered = False

    async def process_write_queue(self):
        """Process queued Modbus write requests sequentially.

        This method runs in an infinite loop, processing write requests from the queue.
        It ensures that write operations are executed one at a time, with appropriate
        delays between operations to avoid overwhelming the Modbus device.

        Returns:
            None
        """
        try:
            while True:
                # Block until a write is queued instead of busy-polling.
                writes, queued_at = await self.write_queue.get()
                try:
                    for index, (register, value, multiple) in enumerate(writes):
                        # Wait for the link BEFORE each write, so a write queued during a
                        # reconnect window isn't executed (and acked via task_done) while
                        # still disconnected — which could silently drop a control write.
                        waited = False
                        while not self.connected():
                            waited = True
                            await asyncio.sleep(5)
                        # Judged at the start of the item and after any wait, so the age
                        # covers an outage; a batch already running on a healthy link is
                        # finished even if it crosses the limit while it is sent.
                        age = time.monotonic() - queued_at
                        if (index == 0 or waited) and age > WRITE_MAX_AGE:
                            self._log_dropped_writes(writes[index:], age, partial=index > 0)
                            break
                        if multiple:
                            await self._execute_write_holding_registers(register, value)
                        else:
                            await self._execute_write_holding_register(register, value)
                finally:
                    self.write_queue.task_done()
        except asyncio.CancelledError:
            # Clean shutdown on entry unload/reload.
            raise

    def _log_dropped_writes(self, writes, age: float, partial: bool) -> None:
        """Warn about queued writes dropped for being older than WRITE_MAX_AGE."""
        _LOGGER.warning(
            "(%s.%s) Dropped %s queued write(s) %.0f s old: %s%s",
            self.host,
            self.device_id,
            len(writes),
            age,
            ", ".join(f"{register}={value}" for register, value, _ in writes),
            " (the link dropped part-way through this batch; its earlier writes were sent)" if partial else "",
        )

    async def _execute_write_holding_register(self, register, value):
        """Executes a single register write with interframe delay.

        Args:
            register (int): The register address to write to.
            value (int): The value to write to the register.

        Returns:
            result: The result of the write operation, or None if an error occurred.

        Raises:
            Exception: If there is an error during the write operation.
        """
        try:
            await self.connect()
            async with self.poll_lock:
                await self.inter_frame_wait(is_write=True)  # Delay before write
                int_value = int(value)
                int_register = register if is_number(register) else int(register)

                result = await self.client.write_register(address=int_register, value=int_value, device_id=self.device_id)
                _LOGGER.debug(
                    f"({self.host}.{self.device_id}) Write Holding Register register = {int_register}, value = {value}, int_value = {int_value}: {result}"
                )

                if result.isError():
                    _LOGGER.error(f"({self.host}.{self.device_id}) Failed to write holding register {register} with value {value}: {result}")
                    return None

                cache_save(self.hass, self, int_register, result.registers[0])
                notify_register_update(self.hass, self, int_register, result.registers[0])

                return result
        except Exception as e:
            _log_failure(e, f"Failed to write holding register {register}: {str(e)}")
            # Only a cancellation goes through the failed-request cleanup (which re-raises it), so the
            # write worker stops on shutdown. Other errors keep the link, as before: an out-of-range value
            # fails locally in pymodbus before any I/O and says nothing about the link.
            if _was_cancelled(e):
                self._close_after_failed_request(e)
            return None

    async def _execute_write_holding_registers(self, start_register, values):
        """Executes a multiple register write.

        Args:
            start_register (int): The starting register address to write to.
            values (list): A list of values to write to consecutive registers.

        Returns:
            result: The result of the write operation, or None if an error occurred.

        Raises:
            Exception: If there is an error during the write operation.
        """
        try:
            await self.connect()
            async with self.poll_lock:
                await self.inter_frame_wait(is_write=True)  # Delay before write

                try:
                    result = await self.client.write_registers(address=start_register, values=values, device_id=self.device_id)
                    _LOGGER.debug(
                        f"({self.host}.{self.device_id}) Write Holding Register block for {len(values)} registers starting at register = {start_register}"
                    )

                    if result.isError():
                        _LOGGER.error(f"({self.host}.{self.device_id}) Write block failed: {result}")
                        return None

                    for i, value in enumerate(values):
                        reg_addr = start_register + i
                        cache_save(self.hass, self, reg_addr, value)
                        notify_register_update(self.hass, self, reg_addr, value)
                    return result
                except Exception as write_error:
                    _log_failure(
                        write_error,
                        f"({self.host}.{self.device_id}) Exception during write holding registers "
                        f"{start_register}-{start_register + len(values) - 1}: {str(write_error)}",
                    )
                    self._close_after_failed_request(write_error)
                    return None
        except Exception as e:
            _log_failure(e, f"({self.host}.{self.device_id}) Failed to write holding registers {start_register}-{start_register + len(values) - 1}: {str(e)}")
            return None

    async def async_write_holding_register(self, register, value):
        """Queues a write request to the Modbus device (write single register).

        Args:
            register (int): The register address to write to.
            value (int): The value to write to the register.

        Returns:
            None
        """
        await self._queue_write((register, value, False))

    async def async_write_holding_registers(self, start_register, values):
        """Queues a write request to the Modbus device (write multiple registers).

        Args:
            start_register (int): The starting register address to write to.
            values (list): A list of values to write to consecutive registers.

        Returns:
            None
        """
        await self._queue_write((start_register, values, True))

    async def _queue_write(self, write) -> None:
        """Queue one write, or add it to the write batch open in this task."""
        batch = _current_write_batch.get()
        if batch is not None and batch.open and batch.controller is self:
            batch.writes.append(write)
        else:
            await self.write_queue.put(((write,), time.monotonic()))

    @asynccontextmanager
    async def write_batch(self):
        """Queue the writes made inside this block as one item (#534).

        For combos whose writes depend on each other (e.g. the RC mode, power and
        timeout): the item is sent in order or, once older than WRITE_MAX_AGE,
        dropped whole. If the block raises, nothing is queued.
        """
        outer = _current_write_batch.get()
        if outer is not None and outer.open and outer.controller is self:
            yield  # nested: the outer batch queues these writes
            return
        batch = _WriteBatch(self)
        token = _current_write_batch.set(batch)
        try:
            yield
        finally:
            batch.open = False
            _current_write_batch.reset(token)
        if batch.writes:
            await self.write_queue.put((tuple(batch.writes), time.monotonic()))

    async def inter_frame_wait(self, is_write=False):
        """Spacing between Modbus frames on this link (shared across parallel inverters on the same host:port)."""
        await self._client_manager.inter_frame_wait(self.connection_id, is_write=is_write)

    async def _async_read_input_register_raw_detailed(self, register: int, count: int, *, quiet: bool = False) -> tuple[list[int] | None, int | None]:
        """Read input registers under poll_lock. Returns (registers, None) or (None, exception_code|None)."""
        async with self.poll_lock:
            self.last_read_unanswered = False
            if not self._link_ready():
                self._log_skipped_read("input", register, count)
                return None, None
            await self.inter_frame_wait()
            # Checked again after the inter-frame wait: the link can drop, or this entry unload, while it sleeps,
            # and pymodbus would then open a socket of its own behind check_connection's back.
            if not self._link_ready():
                self._log_skipped_read("input", register, count)
                return None, None

            try:
                result = await self.client.read_input_registers(address=register, count=count, device_id=self.device_id)

                _LOGGER.debug("(%s.%s) Read Input Registers: register = %s, count = %s", self.host, self.device_id, register, count)

                if result.isError():
                    exc = _exception_code_from_modbus_result(result)
                    if exc is not None and exc not in _GATEWAY_EXCEPTION_CODES:
                        self.last_modbus_reply = time.monotonic()
                    # Exception 5 (Solis: HMI/DSP not ready) is routine during morning startup;
                    # DataRetrieval handles backoff and transition logging (#584).
                    log_fn = _LOGGER.debug if quiet or exc == MODBUS_ACKNOWLEDGE else _LOGGER.error
                    log_fn(f"({self.host}.{self.device_id}) Failed to read input registers starting at {register}: {result}")
                    return None, exc

                self._last_modbus_success = datetime.now(UTC)
                self.last_modbus_reply = time.monotonic()
                self.has_answered = True
                return result.registers, None
            except Exception as e:
                # Log the exception, close connection, and return error
                error_msg = str(e)
                log_fn = _LOGGER.debug if quiet or _was_cancelled(e) else _LOGGER.error
                log_fn(f"({self.host}.{self.device_id}) Exception reading input registers at {register}: {error_msg}")
                self.last_read_unanswered = self._close_after_failed_request(e)
                return None, None

    async def _async_read_input_register_raw(self, register, count):
        """Raw read input registers without connection check (internal use)."""
        registers, _err = await self._async_read_input_register_raw_detailed(register, count, quiet=False)
        return registers

    async def async_read_input_registers_with_exception(self, register: int, count: int) -> tuple[list[int] | None, int | None]:
        """Like async_read_input_register but returns (registers, exception_code) for recoverable-read logic."""
        try:
            if not await self.connect():
                self._log_skipped_read("input", register, count)
                return None, None
            return await self._async_read_input_register_raw_detailed(register, count, quiet=False)
        except Exception as e:
            _log_failure(e, f"({self.host}.{self.device_id}) Exception while reading input registers starting at {register} (count={count}): {str(e)}")
            return None, None

    async def async_read_input_register(self, register, count):
        """Reads input registers from the Modbus device.

        Args:
            register (int): The starting register address to read from.
            count (int): The number of registers to read.

        Returns:
            list: A list of register values if successful, or None if an error occurred.

        Raises:
            Exception: If there is an error during the read operation.
        """
        try:
            if not await self.connect():
                self._log_skipped_read("input", register, count)
                return None
            return await self._async_read_input_register_raw(register, count)
        except Exception as e:
            _log_failure(e, f"({self.host}.{self.device_id}) Exception while reading input registers starting at {register} (count={count}): {str(e)}")
            return None

    async def _async_read_holding_register_raw_detailed(self, register: int, count: int, *, quiet: bool = False) -> tuple[list[int] | None, int | None]:
        """Read holding registers under poll_lock. Returns (registers, None) or (None, exception_code|None)."""
        async with self.poll_lock:
            self.last_read_unanswered = False
            if not self._link_ready():
                self._log_skipped_read("holding", register, count)
                return None, None
            await self.inter_frame_wait()
            # Checked again after the inter-frame wait: the link can drop, or this entry unload, while it sleeps,
            # and pymodbus would then open a socket of its own behind check_connection's back.
            if not self._link_ready():
                self._log_skipped_read("holding", register, count)
                return None, None

            try:
                result = await self.client.read_holding_registers(address=register, count=count, device_id=self.device_id)

                _LOGGER.debug("(%s.%s) Read Holding Registers: register = %s, count = %s", self.host, self.device_id, register, count)

                if result.isError():
                    exc = _exception_code_from_modbus_result(result)
                    if exc is not None and exc not in _GATEWAY_EXCEPTION_CODES:
                        self.last_modbus_reply = time.monotonic()
                    # Exception 5 (Solis: HMI/DSP not ready) is routine during morning startup;
                    # DataRetrieval handles backoff and transition logging (#584).
                    log_fn = _LOGGER.debug if quiet or exc == MODBUS_ACKNOWLEDGE else _LOGGER.error
                    log_fn(f"({self.host}.{self.device_id}) Failed to read holding registers starting at {register}: {result}")
                    return None, exc

                self._last_modbus_success = datetime.now(UTC)
                self.last_modbus_reply = time.monotonic()
                self.has_answered = True
                return result.registers, None
            except Exception as e:
                # Log the exception, close connection, and return error
                error_msg = str(e)
                log_fn = _LOGGER.debug if quiet or _was_cancelled(e) else _LOGGER.error
                log_fn(f"({self.host}.{self.device_id}) Exception reading holding registers at {register}: {error_msg}")
                self.last_read_unanswered = self._close_after_failed_request(e)
                return None, None

    async def _async_read_holding_register_raw(self, register, count):
        registers, _err = await self._async_read_holding_register_raw_detailed(register, count, quiet=False)
        return registers

    async def async_read_holding_registers_with_exception(self, register: int, count: int) -> tuple[list[int] | None, int | None]:
        """Like async_read_holding_register but returns (registers, exception_code) for recoverable-read logic."""
        try:
            if not await self.connect():
                self._log_skipped_read("holding", register, count)
                return None, None
            return await self._async_read_holding_register_raw_detailed(register, count, quiet=False)
        except Exception as e:
            _log_failure(e, f"({self.host}.{self.device_id}) Exception while reading holding registers starting at {register} (count={count}): {str(e)}")
            return None, None

    async def async_read_holding_register(self, register, count):
        """Reads holding registers from the Modbus device.

        Args:
            register (int): The starting register address to read from.
            count (int): The number of registers to read.

        Returns:
            list: A list of register values if successful, or None if an error occurred.

        Raises:
            Exception: If there is an error during the read operation.
        """
        try:
            if not await self.connect():
                self._log_skipped_read("holding", register, count)
                return None
            return await self._async_read_holding_register_raw(register, count)
        except Exception as e:
            _log_failure(e, f"({self.host}.{self.device_id}) Exception while reading holding registers starting at {register} (count={count}): {str(e)}")
            return None

    def _log_skipped_read(self, kind: str, register: int, count: int) -> None:
        # The link is down and the reconnect attempt failed. Issuing the read anyway only
        # produces a pymodbus "Not connected" error per group (issue #478); the reconnect
        # watchdog in DataRetrieval owns recovery, so stay quiet here.
        _LOGGER.debug("(%s.%s) Skipping %s register read at %s (count=%s): not connected", self.host, self.device_id, kind, register, count)

    async def async_unit_answers(self, device_id: int) -> bool:
        """Return whether some unit on this link answers a read of the probe register.

        Unlike the register reads, an answer doesn't count as this inverter
        answering (has_answered, last_modbus_success): it may be another unit.
        """
        if not await self.connect():
            return False
        register = self.inverter_config.probe_register
        async with self.poll_lock:
            await self.inter_frame_wait()
            try:
                result = await self.client.read_input_registers(address=register, count=1, device_id=device_id)
            except Exception as e:
                _LOGGER.debug("(%s.%s) No answer from unit %s at register %s: %s", self.host, self.device_id, device_id, register, e)
                self._close_after_failed_request(e)
                return False
        return not result.isError()

    async def connect(self):
        """Establishes a connection to the Modbus device.

        Returns:
            bool: True if the connection was successful or already established, False otherwise.

        Raises:
            Exception: If there is an error during the connection attempt.
        """
        if self._closed:
            return False
        if self.connected():
            return True

        async def _try_connect() -> bool:
            try:
                _LOGGER.debug("(%s.%s) Opening connection to %s (attempt %d)", self.host, self.device_id, self.connection_id, self.connect_failures + 1)
                await self.client.connect()
                if self._closed:
                    self._client_manager.close_if_released(self.connection_id, self.client)
                    return False
                if self.connected():
                    _LOGGER.info(f"✅ ({self.host}.{self.device_id}) Connected to Modbus device")
                    self.connect_failures = 0
                    self.connection_count += 1
                    _LOGGER.debug("(%s.%s) serial number: %s", self.host, self.device_id, self.serial_number)
                    return True
                self.connect_failures += 1
                _LOGGER.debug(f"⚠️ ({self.host}:{self.port}.{self.device_id}) Connection attempt {self.connect_failures} failed")
                self._safe_close()
                return False
            except Exception as e:
                self.connect_failures += 1
                _LOGGER.debug(f"❌ ({self.host}.{self.device_id}) Connection error (attempt {self.connect_failures}): {e}")
                self._safe_close()
                return False

        lock = self.poll_lock
        if lock:
            async with lock:
                if self._closed:
                    return False
                if self.connected():
                    return True
                return await _try_connect()
        return await _try_connect()

    def _link_ready(self) -> bool:
        """Whether a read may go out now: this controller is still open and the link is up."""
        return not self._closed and self.connected()

    def connected(self):
        """Checks if the Modbus client is currently connected.

        Returns:
            bool: True if the client is connected, False otherwise.
        """
        return self.client.connected if self.client else False

    def _safe_close(self) -> None:
        """Close the client, ignoring errors — clears stale state/responses.

        Unconditional, as in ModbusClientManager.release_client. Every client is created with
        reconnect_delay=0, so pymodbus starts no reconnect of its own; close() would also cancel one if it
        did, and a datalogger serving one connection at a time cannot take a second link next to the one
        check_connection opens.

        Once this controller has released the client (close_connection), the client may still be held by
        other inverters on the same link, so it is closed only if the manager no longer holds it.
        """
        try:
            if self._closed:
                self._client_manager.close_if_released(self.connection_id, self.client)
            else:
                self.client.close()
        except Exception:
            pass

    def _close_after_failed_request(self, error: Exception) -> bool:
        """Close the client after a failed read, write or probe, unless a serial or shared link timed out.

        The close cures half-open TCP and stale Modbus TCP responses. A lost frame on serial is
        routine: pymodbus clears its receive buffer on every attempt and drops the port itself after
        repeated unanswered requests, and closing here only parks the write queue and fails the
        other inverters on the port. Any other failure (the port erroring while sending, say) skips
        pymodbus's own bookkeeping, so the link is closed and check_connection reopens it.

        Modbus TCP and RTU over TCP stay open after a lost frame only when other inverters share
        the gateway (#577, #592). On a shared RS485 bus behind a gateway, one quiet or lossy slave
        must not close the socket under sibling inverters; pymodbus checks transaction and unit IDs
        on the TCP leg (though behind an RS485 bridge, late-frame isolation still relies on the
        gateway dropping or tagging the reply with the right unit ID — the same trade-off accepted
        for shared RTU over TCP), and a genuinely dead link is still closed by pymodbus after
        repeated link-wide timeouts or by check_connection's stale-link watchdog. With one inverter
        on the gateway nothing else depends on the socket, so it is closed immediately.

        Returns True when the link was left open after an unanswered request. A cancelled request counts
        as unanswered: on serial or a shared link it leaves the link open for the other inverters, and
        close_connection releases it when Home Assistant stops or the entry unloads.

        Raises asyncio.CancelledError when the request failed because its task was cancelled (Home Assistant
        stopping, an entry unload or a caller's timeout). pymodbus reports that as ModbusIOException("Request
        cancelled outside library."); swallowing it kept a cancelled poll running, and reconnecting, while
        Home Assistant shut down.
        """
        shared_tcp = self.connection_type in (CONN_TYPE_TCP, CONN_TYPE_RTU_TCP) and self._client_manager.is_shared(self.connection_id)
        left_open = isinstance(error, ModbusIOException) and (isinstance(self.client, AsyncModbusSerialClient) or shared_tcp)
        if not left_open:
            self._safe_close()
        if _was_cancelled(error):
            raise asyncio.CancelledError from error
        return left_open

    def force_close(self):
        """Close the underlying client so a fresh connection can be established.

        Used by the stale-link watchdog when the socket still claims to be
        connected but reads have stopped succeeding (half-open TCP after the
        datalogger sleeps or drops off WiFi).
        """
        try:
            self.client.close()
        except Exception as e:
            _LOGGER.debug(f"({self.host}.{self.device_id}) Error closing stale client: {e}")

    def disable_connection(self):
        """Disables the Modbus connection.

        This method sets the enabled flag to False, which will cause future
        read/write operations to be skipped.

        Returns:
            None
        """
        self.enabled = False
        _LOGGER.info(f"({self.host}.{self.device_id}) Modbus connection disabled")

    def enable_connection(self):
        """Enables the Modbus connection.

        This method sets the enabled flag to True, allowing read/write operations
        to proceed normally.

        Returns:
            None
        """
        self.enabled = True
        _LOGGER.info(f"({self.host}.{self.device_id}) Modbus connection enabled")

    def close_connection(self):
        """Closes the Modbus connection and releases the client from the manager.

        This method releases the client reference in the ModbusClientManager.
        When all references are released, the manager will close the actual connection.

        Idempotent: Home Assistant stopping closes the connection, and an unload after that must not release
        a client reference a second time (it would close a link another inverter still shares).

        Returns:
            None
        """
        if self._closed:
            return
        self._closed = True
        manager = ModbusClientManager.get_instance()
        manager.release_client(self.connection_id)
        _LOGGER.info(f"({self.host}.{self.device_id}) Modbus connection closed")

    @property
    def model(self):
        """Returns the inverter model."""
        return self._model

    @property
    def poll_speed(self):
        """Returns a dictionary of poll intervals for different speed categories."""
        return {
            PollSpeed.FAST: self._poll_interval_fast,
            PollSpeed.NORMAL: self._poll_interval_normal,
            PollSpeed.SLOW: self._poll_interval_slow,
        }

    @property
    def sw_version(self):
        """Returns the software version of the inverter."""
        return self._sw_version

    def replace_sensor_group(self, old_group: SolisSensorGroup, new_groups: list[SolisSensorGroup]) -> None:
        """Replace one sensor group with several (or none) at the same list index."""
        try:
            idx = self._sensor_groups.index(old_group)
        except ValueError:
            _LOGGER.warning("(%s.%s) Sensor group to replace not found in controller list", self.host, self.device_id)
            return
        self._sensor_groups = self._sensor_groups[:idx] + new_groups + self._sensor_groups[idx + 1 :]

    @property
    def sensor_groups(self):
        """Returns the list of sensor groups."""
        return self._sensor_groups

    @property
    def derived_sensors(self):
        """Returns the list of derived sensors."""
        return self._derived_sensors

    @property
    def sensor_derived_groups(self):
        """Gets the derived sensor groups associated with this controller."""
        return self._derived_sensors

    @property
    def last_modbus_request(self):
        """Gets the timestamp of the last Modbus request.

        Returns:
            float: Shared per-link timestamp from time.perf_counter() after the last inter-frame wait.
        """
        return self._client_manager.get_last_modbus_request(self.connection_id)

    @property
    def last_modbus_success(self):
        """Returns the timestamp of the last successful Modbus operation."""
        return self._last_modbus_success

    @property
    def device_serial_number(self):
        """Gets the device serial number."""
        return self.serial_number

    @property
    def device_identification(self):
        """Gets the device identification string.

        Returns:
            str: The device identification string, or an empty string if not available.
        """
        return self.identification

    @property
    def device_info(self):
        """Return device info."""
        # Fallback identifier if serial isn't ready yet

        name = f"{MANUFACTURER} {self.model}"

        return DeviceInfo(
            identifiers={(DOMAIN, self.serial_number)},
            manufacturer=MANUFACTURER,
            model=self.model,
            serial_number=self.serial_number,
            name=name,
            sw_version=self.sw_version,
        )
