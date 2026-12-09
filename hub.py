"""Beckhoff ADS Hub for managing PLC connection."""
from __future__ import annotations

import asyncio
import ctypes
import logging
import struct
import threading
from collections import namedtuple
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Callable

import pyads
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    RECONNECT_BACKOFF_FACTOR,
    RECONNECT_INITIAL_DELAY,
    RECONNECT_MAX_DELAY,
)

_LOGGER = logging.getLogger(__name__)

# Tuple to hold notification data
NotificationItem = namedtuple(
    "NotificationItem", "hnotify huser name plc_datatype callback"
)

# Timeout of a single ADS request inside AdsLib (milliseconds)
ADS_REQUEST_TIMEOUT_MS = 3000
# Overall timeouts for operations running in the hub worker thread (seconds)
OPERATION_TIMEOUT = 10.0
CONNECT_TIMEOUT = 15.0
CLOSE_TIMEOUT = 10.0
# Upper bound of stuck worker threads that are left behind per hub
MAX_ABANDONED_WORKERS = 3


class PLCNotConnectedError(Exception):
    """Raised when the PLC is not connected."""


class BeckhoffADSHub:
    """Beckhoff ADS Hub class.

    All calls into pyads/AdsLib for one PLC run serialized in a dedicated
    worker thread. This prevents concurrent close/read calls on the same
    connection (which can crash AdsLib) and keeps a hanging PLC from
    blocking Home Assistant's shared executor.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        ams_net_id: str,
        entities_config: list[dict[str, Any]],
    ) -> None:
        """Initialize the hub."""
        self.hass = hass
        self.host = host
        self.port = port
        self.ams_net_id = ams_net_id
        self.entities_config = entities_config

        self._plc: pyads.Connection | None = None
        self._connected = False
        self._closing = False
        self._reconnect_task: asyncio.Task | None = None
        self._reconnect_delay = RECONNECT_INITIAL_DELAY
        self._entities: list[Any] = []

        self._executor = self._create_executor()
        # Workers/connections abandoned after a hard timeout. They are kept
        # referenced so pyads' __del__ (which calls close) never runs from
        # another thread while the stuck call is still inside AdsLib.
        self._abandoned: list[tuple[ThreadPoolExecutor, Future]] = []
        self._stale_connections: list[pyads.Connection] = []
        self._current_call: list[Future] | None = None

        # Only protects the notification dict (accessed by the AdsLib thread)
        self._notification_lock = threading.Lock()
        self._notification_items: dict[int, NotificationItem] = {}
        self._notification_enabled = True

        self._operation_timeout = OPERATION_TIMEOUT
        self._connection_failures = 0
        self._max_failures_before_reconnect = 3
        self._consecutive_timeouts = 0
        self._max_consecutive_timeouts = 5
        self._remove_connection_monitor = None

    def _create_executor(self) -> ThreadPoolExecutor:
        """Create the single worker thread used for all ADS calls."""
        return ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"beckhoff_ads_{self.host}"
        )

    def _abandon_executor(self) -> None:
        """Replace a worker thread that is stuck inside AdsLib."""
        alive = sum(1 for entry in self._abandoned if not entry[1].done())
        if alive >= MAX_ABANDONED_WORKERS:
            # Do not leak more threads; keep waiting for the current worker
            _LOGGER.error(
                "ADS calls to %s keep hanging; waiting for the worker thread",
                self.host,
            )
            return
        current = self._current_call[0] if self._current_call else None
        if current is None or current.done():
            return
        old = self._executor
        self._executor = self._create_executor()
        old.shutdown(wait=False, cancel_futures=True)
        # Entries are never dropped: releasing a late pyads.Connection (also
        # held as future result) would run its __del__/close and could delete
        # the route of the new connection.
        self._abandoned.append((old, current))
        _LOGGER.warning(
            "ADS call to %s did not return; abandoned worker thread", self.host
        )

    async def _async_run(self, func: Callable[[], Any], timeout: float) -> Any:
        """Run a blocking ADS call in the hub worker thread with a timeout.

        Calls still waiting in the queue are cancelled when the timeout
        expires, so they never run against a stale connection.
        """
        call: list[Future] = []

        def tracked() -> Any:
            self._current_call = call
            return func()

        future = self._executor.submit(tracked)
        call.append(future)
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout)

    async def async_setup(self) -> None:
        """Set up the hub."""
        try:
            await self._async_connect()
        except Exception:
            await self._async_teardown()
            self._executor.shutdown(wait=False, cancel_futures=True)
            raise

        self._remove_connection_monitor = async_track_time_interval(
            self.hass, self._async_check_connection, timedelta(seconds=5)
        )

    async def async_update_entities_config(self, entities_config: list[dict[str, Any]]) -> None:
        """Update entities configuration after YAML reload."""
        _LOGGER.info("Updating entities configuration with %d entities", len(entities_config))
        self.entities_config = entities_config

        # Notify existing entities about config update
        for entity in self._entities:
            if hasattr(entity, 'async_update_config'):
                await entity.async_update_config()
            # Force update all entities
            if hasattr(entity, 'async_update'):
                try:
                    await entity.async_update()
                    entity.async_write_ha_state()
                except Exception as err:
                    _LOGGER.debug("Failed to update entity after config reload: %s", err)

    async def async_close(self) -> None:
        """Close the hub."""
        self._closing = True
        if self._remove_connection_monitor:
            self._remove_connection_monitor()
            self._remove_connection_monitor = None
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except (asyncio.CancelledError, Exception):
                pass
        await self._async_teardown()
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def _async_teardown(self) -> None:
        """Delete notifications and close the connection (never blocks forever)."""
        plc = self._plc
        self._plc = None
        self._connected = False
        with self._notification_lock:
            items = list(self._notification_items.values())
            self._notification_items.clear()
        if plc is None:
            return

        def close() -> None:
            for item in items:
                try:
                    plc.del_device_notification(item.hnotify, item.huser)
                except Exception as err:
                    _LOGGER.debug("Error deleting notification: %s", err)
            plc.close()

        try:
            await self._async_run(close, CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            self._stale_connections.append(plc)
            self._abandon_executor()
        except Exception as err:
            _LOGGER.debug("Error closing PLC connection to %s: %s", self.host, err)

    async def _async_connect(self) -> None:
        """Open a new connection to the PLC."""
        await self._async_teardown()

        def connect() -> pyads.Connection:
            plc = pyads.Connection(self.ams_net_id, self.port, self.host)
            plc.open()
            try:
                plc.set_timeout(ADS_REQUEST_TIMEOUT_MS)
                plc.read_state()
            except Exception:
                plc.close()
                raise
            return plc

        try:
            plc = await self._async_run(connect, CONNECT_TIMEOUT)
        except asyncio.TimeoutError as err:
            self._abandon_executor()
            raise PLCNotConnectedError(
                f"Timeout connecting to PLC at {self.host}"
            ) from err

        self._plc = plc
        self._connected = True
        self._reconnect_delay = RECONNECT_INITIAL_DELAY
        self._connection_failures = 0
        self._consecutive_timeouts = 0
        _LOGGER.info(
            "Connected to Beckhoff PLC at %s:%s (AMS: %s)",
            self.host, self.port, self.ams_net_id,
        )

    async def async_add_device_notification(
        self, address: str, plc_type: type, callback: Callable
    ) -> int | None:
        """Add a notification for real-time updates."""
        plc = self._plc
        if not self._connected or plc is None or not self._notification_enabled:
            return None

        attr = pyads.NotificationAttrib(ctypes.sizeof(plc_type))

        def add() -> tuple[int, int]:
            return plc.add_device_notification(
                address, attr, self._device_notification_callback
            )

        try:
            hnotify, huser = await self._async_run(add, self._operation_timeout)
        except Exception as err:
            _LOGGER.warning("Error subscribing to %s: %s", address, err)
            return None

        hnotify = int(hnotify)
        if plc is not self._plc:
            # Connection was replaced meanwhile; the handle is already gone
            return None
        with self._notification_lock:
            self._notification_items[hnotify] = NotificationItem(
                hnotify, huser, address, plc_type, callback
            )
        _LOGGER.debug("Added device notification %d for variable %s", hnotify, address)
        return hnotify

    def _device_notification_callback(self, notification, name):
        """Handle device notifications."""
        try:
            contents = notification.contents
            hnotify = int(contents.hNotification)
            _LOGGER.debug("Received notification %d for variable change", hnotify)

            # Get dynamically sized data array
            data_size = contents.cbSampleSize
            data_address = (
                ctypes.addressof(contents)
                + pyads.structs.SAdsNotificationHeader.data.offset
            )
            data = (ctypes.c_ubyte * data_size).from_address(data_address)

            with self._notification_lock:
                notification_item = self._notification_items.get(hnotify)

            if not notification_item:
                _LOGGER.debug("Unknown device notification handle: %d", hnotify)
                return

            # Parse data based on PLC data type
            plc_datatype = notification_item.plc_datatype

            if plc_datatype == pyads.PLCTYPE_BOOL:
                value = bool(struct.unpack("<?", bytearray(data))[0])
            elif plc_datatype == pyads.PLCTYPE_INT:
                value = struct.unpack("<h", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_UINT:
                value = struct.unpack("<H", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_DINT:
                value = struct.unpack("<i", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_UDINT:
                value = struct.unpack("<I", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_WORD:
                value = struct.unpack("<H", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_DWORD:
                value = struct.unpack("<I", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_BYTE:
                value = struct.unpack("<B", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_SINT:
                value = struct.unpack("<b", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_USINT:
                value = struct.unpack("<B", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_REAL:
                value = struct.unpack("<f", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_LREAL:
                value = struct.unpack("<d", bytearray(data))[0]
            elif plc_datatype == pyads.PLCTYPE_STRING:
                value = bytearray(data).split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
            elif plc_datatype in [pyads.PLCTYPE_TIME, pyads.PLCTYPE_DATE, pyads.PLCTYPE_DT, pyads.PLCTYPE_TOD]:
                value = struct.unpack("<i", bytearray(data))[0]  # Treat as DINT
            else:
                _LOGGER.debug("Unsupported datatype for notification")
                return

            notification_item.callback(notification_item.name, value)

        except Exception as err:
            _LOGGER.debug("Error in notification callback: %s", err)

    def _async_connection_lost(self, reason: str) -> None:
        """Mark the connection as lost and start a single reconnect task."""
        if self._closing:
            return
        if self._connected:
            _LOGGER.warning(
                "Connection to PLC at %s lost (%s), reconnecting", self.host, reason
            )
        self._connected = False
        self._start_reconnect()

    def _start_reconnect(self) -> None:
        """Start the reconnect task unless one is already running."""
        if self._closing:
            return
        if not self._reconnect_task or self._reconnect_task.done():
            self._reconnect_task = self.hass.async_create_background_task(
                self._async_reconnect(), f"beckhoff_ads reconnect {self.host}"
            )

    async def _async_check_connection(self, now=None) -> None:
        """Check PLC connection and reconnect if needed."""
        if not self._connected or self._plc is None:
            self._start_reconnect()
            return

        # Only check connection if we've had recent failures or timeouts
        if (self._connection_failures < self._max_failures_before_reconnect and
                self._consecutive_timeouts < self._max_consecutive_timeouts):
            return

        plc = self._plc
        try:
            await self._async_run(plc.read_state, self._operation_timeout)
        except (asyncio.TimeoutError, Exception) as err:
            self._async_connection_lost(f"connection test failed: {err!r}")
            return

        self._connection_failures = 0
        self._consecutive_timeouts = 0

    async def _async_reconnect(self) -> None:
        """Reconnect to PLC with exponential backoff."""
        while not self._closing:
            try:
                _LOGGER.info("Attempting to reconnect to PLC at %s...", self.host)
                await self._async_connect()
            except Exception as err:
                _LOGGER.debug("Reconnection to %s failed: %s", self.host, err)
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(
                    self._reconnect_delay * RECONNECT_BACKOFF_FACTOR,
                    RECONNECT_MAX_DELAY,
                )
                continue
            await self._async_notify_entities_reconnected()
            return

    async def _async_notify_entities_reconnected(self) -> None:
        """Notify all entities that connection has been restored."""
        _LOGGER.info("Connection restored, updating %d entities", len(self._entities))

        for entity in list(self._entities):
            if getattr(entity, "_use_notifications", False):
                try:
                    await entity._async_setup_notification()
                except Exception as err:
                    _LOGGER.debug("Failed to re-setup notification for %s: %s",
                                  getattr(entity, 'entity_id', 'unknown'), err)

        for entity in list(self._entities):
            try:
                await entity.async_update()
                entity.async_write_ha_state()
            except Exception as err:
                _LOGGER.debug("Failed to update entity %s after reconnection: %s",
                              getattr(entity, 'entity_id', 'unknown'), err)

    def register_entity(self, entity) -> None:
        """Register an entity with the hub."""
        self._entities.append(entity)

    def unregister_entity(self, entity) -> None:
        """Unregister an entity from the hub."""
        if entity in self._entities:
            self._entities.remove(entity)

    @property
    def connected(self) -> bool:
        """Return if PLC is connected."""
        return self._connected

    @property
    def is_healthy(self) -> bool:
        """Return if the connection is healthy (low failure rate)."""
        return (self._connected and
                self._connection_failures < self._max_failures_before_reconnect and
                self._consecutive_timeouts < self._max_consecutive_timeouts)

    async def async_force_reconnect(self) -> None:
        """Force a reconnection (can be called from service)."""
        _LOGGER.info("Forcing reconnection to PLC at %s", self.host)
        self._connection_failures = 0
        self._consecutive_timeouts = 0
        self._reconnect_delay = RECONNECT_INITIAL_DELAY
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        self._connected = False
        self._reconnect_task = None
        self._start_reconnect()

    async def _async_execute(self, description: str, func: Callable[[pyads.Connection], Any]) -> Any:
        """Run an ADS operation and track failures."""
        plc = self._plc
        if not self._connected or plc is None:
            raise PLCNotConnectedError("PLC not connected")

        try:
            result = await self._async_run(lambda: func(plc), self._operation_timeout)
        except asyncio.TimeoutError:
            self._register_timeout(description)
            raise TimeoutError(f"Timeout {description}") from None
        except pyads.ADSError as err:
            if "timeout" in str(err).lower():
                self._register_timeout(description)
                raise TimeoutError(f"ADS timeout {description}: {err}") from err
            self._register_failure(description, err)
            raise Exception(f"ADS Error: {err}") from err
        except Exception as err:
            self._register_failure(description, err)
            raise

        self._connection_failures = 0
        self._consecutive_timeouts = 0
        return result

    def _register_timeout(self, description: str) -> None:
        """Count a timeout and trigger a reconnect when there are too many."""
        if not self._connected:
            return
        self._consecutive_timeouts += 1
        self._connection_failures += 1
        _LOGGER.warning(
            "Timeout %s (timeout %d/%d)",
            description, self._consecutive_timeouts, self._max_consecutive_timeouts,
        )
        if self._consecutive_timeouts >= self._max_consecutive_timeouts:
            self._async_connection_lost("too many consecutive timeouts")

    def _register_failure(self, description: str, err: Exception) -> None:
        """Count a failed operation."""
        self._connection_failures += 1
        _LOGGER.debug(
            "Failed %s (failure %d/%d): %s",
            description, self._connection_failures,
            self._max_failures_before_reconnect, err,
        )

    async def async_read_value(self, address: str, plc_type: type = None):
        """Read value from PLC."""
        def read(plc: pyads.Connection) -> Any:
            if plc_type:
                return plc.read_by_name(address, plc_type)
            return plc.read_by_name(address)

        return await self._async_execute(f"reading {address}", read)

    async def async_write_value(self, address: str, value: Any, plc_type: type = None):
        """Write value to PLC."""
        def write(plc: pyads.Connection) -> None:
            if plc_type:
                plc.write_by_name(address, value, plc_type)
            else:
                plc.write_by_name(address, value)

        await self._async_execute(f"writing {address}", write)
