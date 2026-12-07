"""Pyserial line transport for the ESP32 application protocol V2."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from microplaite_ui.config import DEFAULT_BAUDRATE, default_serial_port
from microplaite_ui.esp32.v2_transport import V2TransportError

DEFAULT_OPEN_TIMEOUT_S = 1.0
DEFAULT_MAX_LINE_BYTES = 4096
# Fixed read timeout: a read returns as soon as a byte arrives, so this only
# bounds how far read_line() can overshoot its deadline. Changing pyserial's
# timeout reconfigures the port (tcsetattr), so it is never changed per read.
READ_POLL_S = 0.05


class SerialV2Transport:
    def __init__(
        self,
        port: str | None = None,
        baudrate: int = DEFAULT_BAUDRATE,
        open_timeout_s: float = DEFAULT_OPEN_TIMEOUT_S,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.port = port or default_serial_port()
        self.baudrate = baudrate
        self.open_timeout_s = open_timeout_s
        self.max_line_bytes = max_line_bytes
        self._serial_factory = serial_factory
        self._serial: Any | None = None
        # Bytes received but not yet returned. A line cut by a read deadline is
        # completed by the next read instead of being lost.
        self._buffer = bytearray()

    @property
    def is_open(self) -> bool:
        return bool(self._serial is not None and self._serial.is_open)

    def open(self) -> None:
        if self.is_open:
            self._resync()
            return
        try:
            factory = self._serial_factory
            if factory is None:
                import serial

                factory = serial.Serial
            # Keep pyserial's default DTR/RTS handling. Linux raises both lines
            # together on open, which the ESP32 auto-reset circuit ignores.
            # Setting dtr=rts=False makes pyserial drop them one after the other,
            # and that RTS-only moment resets the ESP32 (bench test 2026-12-07,
            # audit 014): a reset clears the firmware fault latch.
            self._serial = factory(
                port=self.port,
                baudrate=self.baudrate,
                timeout=READ_POLL_S,
                write_timeout=self.open_timeout_s,
            )
            self._buffer.clear()
        except Exception as exc:
            self._serial = None
            raise V2TransportError(f"Unable to open serial port {self.port}: {exc}") from exc
        # Terminate any partial line left in the ESP32 receive buffer; the firmware
        # ignores empty lines, so the first real request is never concatenated.
        self.write(b"\n")

    def _resync(self) -> None:
        # Reopening a session on a port kept open: drop the bytes left from the
        # old session (a cut reply, ESP32 boot output) so they cannot prefix the
        # first new reply. Read and dropped here: no USB control request is sent.
        serial_port = self._require_open()
        try:
            serial_port.read(serial_port.in_waiting)
        except Exception as exc:
            self._close_after_error()
            raise V2TransportError(f"Serial read failed on {self.port}: {exc}") from exc
        self._buffer.clear()
        self.write(b"\n")

    def close(self) -> None:
        serial_port = self._serial
        self._serial = None
        self._buffer.clear()
        if serial_port is None:
            return
        try:
            serial_port.close()
        except Exception as exc:
            raise V2TransportError(f"Unable to close serial port {self.port}: {exc}") from exc

    def write(self, data: bytes, *, timeout_s: float | None = None) -> None:
        serial_port = self._require_open()
        try:
            budget = self.open_timeout_s if timeout_s is None else timeout_s
            if serial_port.write_timeout != budget:
                serial_port.write_timeout = budget
            if serial_port.write(data) != len(data):
                raise OSError("Incomplete serial write")
            # The next read waits for the ESP32 reply. Draining the UART here
            # with pyserial.flush() would bypass the write timeout.
        except Exception as exc:
            self._close_after_error()
            raise V2TransportError(f"Serial write failed on {self.port}: {exc}") from exc

    def read_line(self, timeout_s: float) -> bytes | None:
        serial_port = self._require_open()
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        try:
            while True:
                line = self._take_line()
                if line is not None:
                    return line
                if time.monotonic() >= deadline:
                    return None
                # Take every byte already received in one call; wait for one otherwise.
                self._buffer.extend(serial_port.read(max(1, serial_port.in_waiting)))
        except Exception as exc:
            self._close_after_error()
            raise V2TransportError(f"Serial read failed on {self.port}: {exc}") from exc

    def _take_line(self) -> bytes | None:
        end = self._buffer.find(b"\n")
        limit = self.max_line_bytes + 2
        if end < 0 and len(self._buffer) < limit:
            return None
        # An over-long line is returned as is; V2Client rejects it.
        size = end + 1 if 0 <= end < limit else limit
        line = bytes(self._buffer[:size])
        del self._buffer[:size]
        return line

    def _require_open(self) -> Any:
        if not self.is_open:
            raise V2TransportError(f"Serial port {self.port} is not open")
        return self._serial

    def _close_after_error(self) -> None:
        serial_port = self._serial
        self._serial = None
        if serial_port is None:
            return
        with suppress(Exception):
            serial_port.close()
