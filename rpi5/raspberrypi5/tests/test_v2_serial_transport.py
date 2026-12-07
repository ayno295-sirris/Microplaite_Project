from __future__ import annotations

import io
from collections import deque
from types import SimpleNamespace

import pytest

from microplaite_ui.esp32 import v2_serial_transport
from microplaite_ui.esp32.v2_client import (
    ProtocolErrorKind,
    V2Client,
    V2ProtocolError,
    V2TimeoutError,
)
from microplaite_ui.esp32.v2_serial_transport import SerialV2Transport
from microplaite_ui.esp32.v2_transport import V2TransportError


class FakeSerial(io.RawIOBase):
    def __init__(self, responses: list[bytes], timeout: float) -> None:
        self.responses = deque(responses)
        self.timeout = timeout
        self.write_timeout = None
        self.is_open = True
        self.writes: list[bytes] = []
        self.flush_count = 0

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def flush(self) -> None:
        self.flush_count += 1

    @property
    def in_waiting(self) -> int:
        return len(self.responses[0]) if self.responses else 0

    def read(self, size: int) -> bytes:
        if not self.responses:
            return b""
        data = self.responses.popleft()
        if len(data) > size:
            self.responses.appendleft(data[size:])
        return data[:size]

    def close(self) -> None:
        self.is_open = False


def test_serial_transport_opens_writes_reads_and_closes() -> None:
    created: list[tuple[dict[str, object], FakeSerial]] = []

    def factory(**kwargs):
        serial = FakeSerial([b'{"v":2}\r\n'], float(kwargs["timeout"]))
        created.append((kwargs, serial))
        return serial

    transport = SerialV2Transport(port="/dev/test", serial_factory=factory)

    transport.open()
    transport.write(b'{"v":2}\n')
    line = transport.read_line(0.25)
    transport.close()

    kwargs, serial = created[0]
    # No dtr/rts arguments: forcing them low on open resets the ESP32 (audit 014).
    assert kwargs == {"port": "/dev/test", "baudrate": 115200, "timeout": 0.05, "write_timeout": 1.0}
    assert serial.writes == [b"\n", b'{"v":2}\n']
    assert serial.flush_count == 0
    assert serial.timeout == 0.05
    assert line == b'{"v":2}\r\n'
    assert transport.is_open is False


def test_open_terminates_partial_line_before_first_request() -> None:
    serial = FakeSerial([], timeout=1.0)
    transport = SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial)

    transport.open()

    assert serial.writes == [b"\n"]
    assert serial.flush_count == 0


def test_serial_transport_wraps_open_error() -> None:
    def failing_factory(**kwargs):
        raise OSError("port missing")

    transport = SerialV2Transport(port="/dev/missing", serial_factory=failing_factory)

    with pytest.raises(V2TransportError, match="port missing"):
        transport.open()


def test_slow_serial_response_obeys_global_deadline(monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr(v2_serial_transport, "time", SimpleNamespace(monotonic=lambda: now[0]),
                        raising=False)

    class SlowSerial(FakeSerial):
        in_waiting = 0

        def read(self, size):
            now[0] += 0.02  # one byte every 20 ms
            return super().read(1)

    serial = SlowSerial([b'{"v":2,"id":1,"type":"OK"}\n'], timeout=1.0)
    transport = SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial)
    client = V2Client(transport, timeout_s=0.1, clock=lambda: now[0])
    client.open()

    with pytest.raises(V2TimeoutError):
        client.ping()

    assert now[0] == pytest.approx(0.1)
    assert serial.responses  # The full response was not consumed beyond the deadline.
    assert serial.timeout == 1.0  # The port timeout is never changed per read (no tcsetattr).


@pytest.mark.parametrize("operation", ["write", "read"])
def test_transport_failure_requires_explicit_reopen(operation) -> None:
    created = []

    class FailingSerial(FakeSerial):
        def write(self, data):
            if operation == "write" and data != b"\n":
                raise OSError("disconnected")
            return super().write(data)

        def read(self, size):
            if operation == "read":
                raise OSError("disconnected")
            return super().read(size)

    def factory(**kwargs):
        cls = FailingSerial if not created else FakeSerial
        serial = cls([b'{"v":2,"id":2,"type":"OK"}\n'], float(kwargs["timeout"]))
        created.append(serial)
        return serial

    client = V2Client(SerialV2Transport(port="/dev/test", serial_factory=factory))
    client.open()
    with pytest.raises(V2TransportError, match="disconnected"):
        client.ping()
    assert client.is_open is False
    assert created[0].is_open is False

    with pytest.raises(V2TransportError, match="TRANSPORT_NOT_OPEN"):
        client.ping()
    assert len(created) == 1

    client.open()
    assert client.ping().request_id == 2
    assert len(created) == 2
    client.close()


@pytest.mark.parametrize("size", [4096, 4097])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_serial_response_size_limit(size, ending) -> None:
    prefix = b'{"v":2,"id":1,"type":"OK","data":"'
    suffix = b'"}'
    frame = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix + ending
    serial = FakeSerial([frame], timeout=1.0)
    client = V2Client(SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial))
    client.open()

    if size == 4096:
        assert client.ping().response_type == "OK"
    else:
        with pytest.raises(V2ProtocolError) as error:
            client.ping()
        assert error.value.kind is ProtocolErrorKind.RESPONSE_TOO_LARGE
    client.close()


def test_heartbeat_blocked_serial_write_obeys_exchange_deadline() -> None:
    now = [0.0]

    class BlockedSerial(FakeSerial):
        def write(self, data):
            if data == b"\n":
                self.writes.append(data)
                return len(data)
            if self.write_timeout is None:
                now[0] += 0.35
                return len(data)
            now[0] += self.write_timeout
            raise TimeoutError("serial output remained blocked")

    serial = BlockedSerial([], timeout=1.0)
    transport = SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial)
    client = V2Client(transport, clock=lambda: now[0])
    client.open()

    with pytest.raises(V2TransportError, match="serial output remained blocked"):
        client.heartbeat(timeout_s=0.1)

    assert now[0] == pytest.approx(0.1)
    assert serial.flush_count == 0
    assert not client.is_open


def test_heartbeat_read_uses_only_time_left_after_writing(monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr(v2_serial_transport, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class SlowWriteSerial(FakeSerial):
        def write(self, data):
            if data != b"\n":
                now[0] += 0.06
            self.writes.append(data)
            return len(data)

        def read(self, size):
            now[0] += self.timeout
            return b""

    serial = SlowWriteSerial([], timeout=v2_serial_transport.READ_POLL_S)
    client = V2Client(
        SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial),
        clock=lambda: now[0],
    )
    client.open()

    with pytest.raises(V2TimeoutError):
        client.heartbeat(timeout_s=0.1)

    # The read stops at most one poll period (50 ms) after the deadline.
    assert 0.1 <= now[0] <= 0.1 + v2_serial_transport.READ_POLL_S
    assert serial.flush_count == 0


def test_line_split_across_reads_and_a_deadline_is_not_lost(monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr(v2_serial_transport, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class SlowChunkSerial(FakeSerial):
        def read(self, size):
            now[0] += 0.06
            return super().read(size)

    serial = SlowChunkSerial([b'{"v":2,"id":1,', b'"type":"OK"}\n{"v":2,"id":2,"type":"OK"}\n'], timeout=0.05)
    transport = SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial)
    transport.open()

    assert transport.read_line(0.05) is None  # deadline reached with half a line received
    assert transport.read_line(1.0) == b'{"v":2,"id":1,"type":"OK"}\n'
    assert transport.read_line(1.0) == b'{"v":2,"id":2,"type":"OK"}\n'
    transport.close()
    assert transport._buffer == bytearray()


def test_reads_take_every_waiting_byte_at_once() -> None:
    sizes: list[int] = []

    class CountingSerial(FakeSerial):
        def read(self, size):
            sizes.append(size)
            return super().read(size)

    line = b'{"v":2,"id":1,"type":"STATUS","data":{"temp_c":24.5}}\n'
    serial = CountingSerial([line], timeout=0.05)
    transport = SerialV2Transport(port="/dev/test", serial_factory=lambda **kwargs: serial)
    transport.open()

    assert transport.read_line(1.0) == line
    assert sizes == [len(line)]


def test_open_on_an_open_port_drops_old_bytes_without_reopening() -> None:
    created: list[FakeSerial] = []

    def factory(**kwargs):
        serial = FakeSerial([], float(kwargs["timeout"]))
        created.append(serial)
        return serial

    transport = SerialV2Transport(port="/dev/test", serial_factory=factory)
    transport.open()
    created[0].responses.append(b'{"v":2,"id":7,"ty')  # reply cut by the old session
    assert transport.read_line(0.02) is None  # kept in the line buffer

    created[0].responses.append(b"\x00boot noise")
    transport.open()
    created[0].responses.append(b'{"v":2,"id":8}\n')

    assert len(created) == 1 and created[0].is_open
    assert created[0].writes == [b"\n", b"\n"]
    assert transport.read_line(0.25) == b'{"v":2,"id":8}\n'
