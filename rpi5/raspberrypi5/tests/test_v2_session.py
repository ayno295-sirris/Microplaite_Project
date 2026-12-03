from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from microplaite_ui.core.controller import AppController
from microplaite_ui.esp32 import v2_session
from microplaite_ui.esp32.v2_client import V2Client
from microplaite_ui.esp32.v2_session import SessionState, V2Session
from microplaite_ui.esp32.v2_transport import V2TransportError
from microplaite_ui.esp32.v2_ui_client import V2UiClient


class SessionTransport:
    def __init__(self, heartbeat_failure: str | None = None) -> None:
        self.is_open = False
        self.open_count = 0
        self.close_count = 0
        self.writes: list[bytes] = []
        self.heartbeat_failure = heartbeat_failure
        self.heartbeat_attempted = threading.Event()
        self.drop_status = False
        self.status_dropped = threading.Event()

    @property
    def commands(self) -> list[str]:
        return [json.loads(write)["cmd"] for write in self.writes]

    def open(self) -> None:
        self.is_open = True
        self.open_count += 1

    def close(self) -> None:
        self.is_open = False
        self.close_count += 1

    def write(self, data: bytes, *, timeout_s: float) -> None:
        self.writes.append(data)

    def read_line(self, timeout_s: float) -> bytes | None:
        request = json.loads(self.writes[-1])
        command = request["cmd"]
        if command == "HEARTBEAT":
            self.heartbeat_attempted.set()
            if self.heartbeat_failure == "timeout":
                return None
            if self.heartbeat_failure == "blocking":
                time.sleep(timeout_s)  # A real UART read waits for its whole timeout.
                return None
            if self.heartbeat_failure == "transport":
                raise V2TransportError("USB disconnected")
            if self.heartbeat_failure == "protocol":
                return _response(request["id"], command, version=3)
        if command == "STATUS":
            if self.drop_status:
                self.status_dropped.set()
                return None
            return _status_response(request["id"])
        return _response(request["id"], command)


def _response(request_id: int, command: str, version: int = 2) -> bytes:
    payload = {"v": version, "id": request_id, "type": "OK", "cmd": command}
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def _status_response(request_id: int) -> bytes:
    payload = {
        "v": 2,
        "id": request_id,
        "type": "STATUS",
        "cmd": "STATUS",
        "system_state": "IDLE",
        "comm_state": "WAIT_SYNC",
        "session_active": False,
        "heartbeat_age_ms": 0,
    }
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def _wait_for_state(session, expected, timeout_s: float = 0.3) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if session.state is expected:
            return True
        time.sleep(0.005)
    return session.state is expected


def _wait_for_heartbeat_count(
    transport: SessionTransport,
    expected: int,
    timeout_s: float = 0.3,
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if transport.commands.count("HEARTBEAT") >= expected:
            return True
        time.sleep(0.005)
    return transport.commands.count("HEARTBEAT") >= expected


def test_open_performs_handshake_in_order_and_becomes_ready() -> None:
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=10.0)

    try:
        status = session.open()

        assert transport.commands == ["PING", "STATUS", "SYNC"]
        assert status.system_state == "IDLE"
        assert session.state is SessionState.READY
        assert session.heartbeat_running is True
    finally:
        session.stop()


def test_default_heartbeat_waits_500_ms_before_sending() -> None:
    transport = SessionTransport()
    session = V2Session(V2Client(transport, timeout_s=0.05))

    try:
        session.open()

        assert not transport.heartbeat_attempted.wait(0.3)
        assert transport.heartbeat_attempted.wait(0.4)
        assert transport.commands[:4] == ["PING", "STATUS", "SYNC", "HEARTBEAT"]
    finally:
        session.stop()


def test_heartbeat_repeats_periodically() -> None:
    transport = SessionTransport()
    session = V2Session(
        V2Client(transport, timeout_s=0.05),
        heartbeat_period_s=0.01,
    )

    try:
        session.open()

        assert _wait_for_heartbeat_count(transport, expected=3)
    finally:
        session.stop()


@pytest.mark.parametrize("failure", ["timeout", "protocol"])
def test_isolated_heartbeat_failure_is_retried(failure: str) -> None:
    transport = SessionTransport(heartbeat_failure=failure)
    session = V2Session(
        V2Client(transport, timeout_s=0.05),
        heartbeat_period_s=0.01,
    )

    try:
        session.open()
        assert transport.heartbeat_attempted.wait(0.2)
        transport.heartbeat_failure = None
        assert _wait_for_heartbeat_count(transport, expected=3)

        assert session.state is SessionState.READY
        assert session.heartbeat_running is True
    finally:
        session.stop()


@pytest.mark.parametrize("failure", ["timeout", "transport", "protocol"])
def test_heartbeat_failure_marks_session_lost_and_stops_worker(
    failure: str, monkeypatch
) -> None:
    monkeypatch.setattr(V2Session, "HEARTBEAT_LOSS_S", 0.1)
    transport = SessionTransport(heartbeat_failure=failure)
    session = V2Session(
        V2Client(transport, timeout_s=0.05),
        heartbeat_period_s=0.01,
    )

    try:
        session.open()

        assert transport.heartbeat_attempted.wait(0.2)
        assert _wait_for_state(session, SessionState.LOST)
        assert session.heartbeat_running is False
    finally:
        session.stop()


def test_lost_session_does_not_reconnect_or_retry(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "HEARTBEAT_LOSS_S", 0.1)
    transport = SessionTransport(heartbeat_failure="timeout")
    session = V2Session(
        V2Client(transport, timeout_s=0.05),
        heartbeat_period_s=0.01,
    )

    try:
        session.open()
        assert _wait_for_state(session, SessionState.LOST)
        command_count = len(transport.commands)

        time.sleep(0.05)

        assert session.state is SessionState.LOST
        assert transport.open_count == 1
        assert len(transport.commands) == command_count
    finally:
        session.stop()


def test_explicit_open_recovers_lost_session_with_new_sync(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "HEARTBEAT_LOSS_S", 0.1)
    transport = SessionTransport(heartbeat_failure="timeout")
    session = V2Session(
        V2Client(transport, timeout_s=0.05),
        heartbeat_period_s=0.01,
    )

    try:
        session.open()
        assert _wait_for_state(session, SessionState.LOST)
        transport.heartbeat_failure = None

        session.open()

        assert session.state is SessionState.READY
        assert transport.open_count == 2
        assert transport.commands.count("SYNC") == 2
    finally:
        session.stop()


def test_stop_ends_heartbeat_and_closes_without_hardware_stop() -> None:
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=10.0)
    session.open()

    session.stop()

    assert session.state is SessionState.DISCONNECTED
    assert session.heartbeat_running is False
    assert transport.is_open is False
    assert transport.close_count == 1
    assert "STOP" not in transport.commands


@pytest.mark.parametrize("poll_failure_seen", [False, True])
def test_pump_stop_is_sent_even_when_status_failed(
    poll_failure_seen: bool, monkeypatch
) -> None:
    monkeypatch.setattr(V2Session, "SUPERVISION_TIMEOUT_S", 0.2)
    transport = SessionTransport()
    session = V2Session(V2Client(transport, timeout_s=0.1), heartbeat_period_s=10.0)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    try:
        transport.drop_status = True
        controller.poll_serial()
        assert transport.status_dropped.wait(0.5)
        if poll_failure_seen:
            assert _wait_for_state(session, SessionState.LOST)
            controller.poll_serial()
            assert not controller.state.connected

        controller.stop_pump()

        assert "PUMP_STOP" in transport.commands
    finally:
        controller.shutdown()


def test_isolated_status_failure_keeps_session_ready() -> None:
    transport = SessionTransport()
    session = V2Session(V2Client(transport, timeout_s=0.05), heartbeat_period_s=0.01)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    try:
        transport.drop_status = True
        controller.poll_serial()
        assert transport.status_dropped.wait(0.5)
        transport.drop_status = False

        deadline = time.monotonic() + 0.5
        while controller.logs.count("V2 STATUS") < 1 and time.monotonic() < deadline:
            controller.poll_serial()
            time.sleep(0.005)

        assert controller.logs.count("V2 STATUS") >= 1
        assert session.state is SessionState.READY
        assert controller.state.connected is True
    finally:
        controller.shutdown()


def test_persistent_status_failure_stops_heartbeat_without_waiting_for_the_next_ui_poll(
    monkeypatch,
) -> None:
    monkeypatch.setattr(V2Session, "SUPERVISION_TIMEOUT_S", 0.2)
    transport = SessionTransport()
    session = V2Session(V2Client(transport, timeout_s=0.05), heartbeat_period_s=0.01)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    try:
        assert _wait_for_heartbeat_count(transport, expected=1)
        transport.drop_status = True
        controller.poll_serial()

        assert _wait_for_state(session, SessionState.LOST, timeout_s=0.5)
        previous_commands = transport.commands
        time.sleep(0.05)
        assert transport.commands == previous_commands
        controller.poll_serial()
        assert controller.state.session_state == "LOST"
        assert controller.state.connected is False

        transport.drop_status = False
        controller.reconnect()
        assert session.state is SessionState.READY
        assert transport.commands.count("SYNC") == 2
        assert _wait_for_heartbeat_count(
            transport, expected=previous_commands.count("HEARTBEAT") + 1
        )
    finally:
        controller.shutdown()


def test_unconsumed_status_does_not_keep_heartbeat_alive(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "SUPERVISION_TIMEOUT_S", 0.1)
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    try:
        assert _wait_for_heartbeat_count(transport, expected=1)
        controller.poll_serial()

        # The status worker can receive a reply while the UI is stuck.
        assert _wait_for_state(session, SessionState.LOST)
        assert transport.commands.count("STATUS") == 2
        previous_commands = transport.commands
        time.sleep(0.05)
        assert transport.commands == previous_commands
    finally:
        controller.shutdown()


def test_consumed_status_renews_supervision(monkeypatch) -> None:
    now = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(v2_session, "time", SimpleNamespace(monotonic=lambda: now.seconds))
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    try:
        now.seconds = 1.5
        deadline = time.monotonic() + 0.5
        while controller.logs.count("V2 STATUS") < 2 and time.monotonic() < deadline:
            controller.poll_serial()
            time.sleep(0.005)
        assert controller.logs.count("V2 STATUS") >= 2

        now.seconds = 2.5
        assert session.state is SessionState.READY
        assert _wait_for_heartbeat_count(transport, expected=2)
    finally:
        controller.shutdown()


def test_heartbeat_waiting_for_uart_is_cancelled_when_supervision_expires(monkeypatch) -> None:
    now = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(v2_session, "time", SimpleNamespace(monotonic=lambda: now.seconds))
    transport = SessionTransport()
    client = V2Client(transport)
    session = V2Session(client, heartbeat_period_s=0.02)
    heartbeat_entered = threading.Event()
    heartbeat = client.heartbeat

    def observe_heartbeat(**kwargs):
        heartbeat_entered.set()
        return heartbeat(**kwargs)

    monkeypatch.setattr(client, "heartbeat", observe_heartbeat)
    try:
        session.open()
        worker = session._heartbeat_thread
        assert worker is not None
        with client._request_lock:
            assert heartbeat_entered.wait(0.5)
            previous_commands = transport.commands
            now.seconds = 2.5

        worker.join(timeout=0.5)
        assert not worker.is_alive()
        assert session.state is SessionState.LOST
        assert transport.commands == previous_commands
    finally:
        session.stop()


def test_unanswered_heartbeats_are_lost_within_2_5_s_with_real_timings(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "SUPERVISION_TIMEOUT_S", 10.0)
    transport = SessionTransport(heartbeat_failure="blocking")
    session = V2Session(V2Client(transport))
    assert session.client.timeout_s == 1.5
    assert session.heartbeat_period_s == 0.5
    try:
        started = time.monotonic()
        session.open()
        worker = session._heartbeat_thread
        assert worker is not None
        worker.join(timeout=4.0)
        elapsed = time.monotonic() - started

        assert not worker.is_alive()
        assert 2.4 <= elapsed <= V2Session.HEARTBEAT_LOSS_S + 0.1
        assert session.state is SessionState.LOST
        assert session.loss_reason == "No HEARTBEAT acknowledged for 2.5 s"
    finally:
        session.stop()


def test_loss_deadline_holds_while_the_uart_is_busy(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "SUPERVISION_TIMEOUT_S", 10.0)
    monkeypatch.setattr(V2Session, "HEARTBEAT_LOSS_S", 0.3)
    transport = SessionTransport()
    client = V2Client(transport)  # 1.5 s request timeout, longer than the loss window.
    session = V2Session(client, heartbeat_period_s=0.05)
    try:
        session.open()
        worker = session._heartbeat_thread
        assert worker is not None
        started = time.monotonic()
        with client._request_lock:  # Another command stuck on the UART.
            worker.join(timeout=1.0)
            elapsed = time.monotonic() - started

        assert not worker.is_alive()
        assert elapsed <= 0.3 + 0.1
        assert session.state is SessionState.LOST
        assert session.loss_reason.startswith("No HEARTBEAT")
    finally:
        session.stop()
