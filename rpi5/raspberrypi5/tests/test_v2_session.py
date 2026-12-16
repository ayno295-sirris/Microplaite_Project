from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from microplaite_ui.core.controller import AppController
from microplaite_ui.esp32 import v2_session, v2_ui_client
from microplaite_ui.esp32.v2_client import V2Client, V2TimeoutError
from microplaite_ui.esp32.v2_session import SessionState, V2Session
from microplaite_ui.esp32.v2_transport import V2TransportError
from microplaite_ui.esp32.v2_ui_client import V2UiClient
from microplaite_ui.ui.main_window import MainWindow


class SessionTransport:
    def __init__(self, heartbeat_failure: str | None = None) -> None:
        self.is_open = False
        self.open_count = 0
        self.resync_count = 0
        self.close_count = 0
        self.writes: list[bytes] = []
        self.heartbeat_failure = heartbeat_failure
        self.heartbeat_attempted = threading.Event()
        self.drop_status = False
        self.status_dropped = threading.Event()
        self.reply_delay_s: dict[str, float] = {}
        self.drop_replies: dict[str, int] = {}
        self.dropped: list[str] = []
        self.synced = False
        self.session_dropped = False
        self.fault: str | None = None  # Latched fault: SYNC is refused with SYSTEM_FAULT.
        self.clear_refusal: str | None = None
        # Seconds a reply blocks regardless of the read timeout (a stuck driver call).
        self.stuck_s: dict[str, float] = {}
        self.stuck = threading.Event()

    @property
    def commands(self) -> list[str]:
        return [json.loads(write)["cmd"] for write in self.writes]

    def open(self) -> None:
        if self.is_open:  # SerialV2Transport only resynchronizes an open port.
            self.resync_count += 1
            return
        self.is_open = True
        self.open_count += 1
        self.synced = False

    def close(self) -> None:
        self.is_open = False
        self.close_count += 1

    def write(self, data: bytes, *, timeout_s: float) -> None:
        self.writes.append(data)

    def read_line(self, timeout_s: float) -> bytes | None:
        request = json.loads(self.writes[-1])
        command = request["cmd"]
        if self.stuck_s.get(command):
            self.stuck.set()
            time.sleep(self.stuck_s.pop(command))
            return None
        if self.drop_replies.get(command, 0) > 0:
            self.drop_replies[command] -= 1
            self.dropped.append(command)
            time.sleep(timeout_s)  # The lost reply never arrives.
            return None
        delay = self.reply_delay_s.get(command, 0.0)
        if delay > timeout_s:
            time.sleep(timeout_s)
            return None
        time.sleep(delay)
        if command == "HEARTBEAT":
            self.heartbeat_attempted.set()
            if self.heartbeat_failure == "timeout":
                return None
            if self.heartbeat_failure == "blocking":
                time.sleep(timeout_s)  # A real UART read waits for its whole timeout.
                return None
            if self.heartbeat_failure == "transport":
                self.is_open = False  # SerialV2Transport closes the port on an I/O error.
                raise V2TransportError("USB disconnected")
            if self.heartbeat_failure == "protocol":
                return _response(request["id"], command, version=3)
            if self.heartbeat_failure == "no_session":
                return _error_response(request["id"], command, "NO_SESSION")
        if command == "CLEAR_ERROR":
            if self.clear_refusal is not None:
                return _error_response(request["id"], command, self.clear_refusal)
            self.fault = None
        if command == "SYNC":
            if self.fault is not None:
                return _error_response(request["id"], command, "SYSTEM_FAULT")
            self.synced = True
        if command == "STATUS":
            if self.drop_status:
                self.status_dropped.set()
                return None
            active = self.synced and not self.session_dropped
            return _status_response(request["id"], active=active, fault=self.fault)
        return _response(request["id"], command)


def _response(request_id: int, command: str, version: int = 2) -> bytes:
    payload = {"v": version, "id": request_id, "type": "OK", "cmd": command}
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def _error_response(request_id: int, command: str, error: str) -> bytes:
    payload = {"v": 2, "id": request_id, "type": "ERR", "cmd": command, "error": error}
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def _status_response(
    request_id: int, *, active: bool = False, fault: str | None = None
) -> bytes:
    payload = {
        "v": 2,
        "id": request_id,
        "type": "STATUS",
        "cmd": "STATUS",
        "system_state": "READY" if active else "IDLE",
        "comm_state": "ACTIVE" if active else "NO_SESSION",
        "session_active": active,
        "heartbeat_age_ms": 0,
        "thermal_test_mode": True,
        "max_target_c": 60,
        "warning_temp_c": 60,
        "emergency_cutoff_c": 62,
        "last_error": fault or "NONE",
        "error_latched": fault is not None,
    }
    if fault is not None:
        payload.update(system_state="FAULT", safety="ERROR")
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


def test_ready_log_records_the_esp32_thermal_profile(caplog) -> None:
    session = V2Session(V2Client(SessionTransport()), heartbeat_period_s=10.0)

    try:
        with caplog.at_level("INFO", logger=v2_session.LOGGER.name):
            session.open()
    finally:
        session.stop()

    ready = [r.getMessage() for r in caplog.records if "V2 session READY" in r.getMessage()]
    assert len(ready) == 1
    assert "thermal_test_mode=True" in ready[0]
    assert "max_target_c=60.0" in ready[0]
    assert "emergency_cutoff_c=62.0" in ready[0]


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
        # The port still works: it is kept open (a CP2102N close blocks 5 s).
        assert (transport.open_count, transport.resync_count, transport.close_count) == (1, 1, 0)
        assert transport.commands.count("SYNC") == 2
    finally:
        session.stop()


def test_failed_open_on_a_kept_port_closes_it_for_the_next_attempt(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "HEARTBEAT_LOSS_S", 0.1)
    transport = SessionTransport(heartbeat_failure="timeout")
    session = V2Session(V2Client(transport, timeout_s=0.05), heartbeat_period_s=0.01)

    try:
        session.open()
        assert _wait_for_state(session, SessionState.LOST)
        transport.heartbeat_failure = None
        transport.drop_replies["PING"] = 1

        with pytest.raises(V2TimeoutError):
            session.open()
        assert (transport.resync_count, transport.close_count, transport.is_open) == (1, 1, False)

        session.open()
        assert session.state is SessionState.READY
        assert transport.open_count == 2
    finally:
        session.stop()


def test_open_after_a_transport_error_reopens_the_port(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "HEARTBEAT_LOSS_S", 0.1)
    transport = SessionTransport(heartbeat_failure="transport")
    session = V2Session(V2Client(transport, timeout_s=0.05), heartbeat_period_s=0.01)

    try:
        session.open()
        assert _wait_for_state(session, SessionState.LOST)
        transport.heartbeat_failure = None

        session.open()

        assert session.state is SessionState.READY
        assert (transport.open_count, transport.resync_count) == (2, 0)
    finally:
        session.stop()


def test_open_closes_the_port_held_by_a_stuck_heartbeat(monkeypatch) -> None:
    monkeypatch.setattr(V2Session, "THREAD_JOIN_TIMEOUT_S", 0.2)
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    session.open()
    transport.stuck_s["HEARTBEAT"] = 0.5
    assert transport.stuck.wait(1.0)
    session.mark_lost("test")

    try:
        session.open()

        assert session.state is SessionState.READY
        assert (transport.close_count, transport.open_count) == (1, 2)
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
        assert (transport.close_count, transport.resync_count) == (0, 1)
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


# Reply latencies measured on the bench ESP32 (validation-013 trace, 2026-12-03).
BENCH_REPLY_DELAY_S = {"PING": 0.1, "STATUS": 0.28, "SYNC": 0.165, "HEARTBEAT": 0.165}


def _assert_ready_after_one_lost_reply(monkeypatch, drop_command: str) -> None:
    monkeypatch.setattr(V2Session, "SUPERVISION_TIMEOUT_S", 10.0)
    transport = SessionTransport()
    transport.reply_delay_s = dict(BENCH_REPLY_DELAY_S)
    client = V2Client(transport)
    session = V2Session(client)
    stop = threading.Event()

    def poll_status() -> None:  # Like the UI: STATUS competes for the UART.
        while not stop.is_set():
            try:
                client.status()
            except Exception:  # noqa: BLE001 - the dropped STATUS times out
                pass
            stop.wait(0.02)

    poller = threading.Thread(target=poll_status, daemon=True)
    try:
        session.open()
        poller.start()
        assert _wait_for_heartbeat_count(transport, expected=2, timeout_s=3.0)
        sent = transport.commands.count("HEARTBEAT")
        transport.drop_replies[drop_command] = 1
        assert _wait_for_heartbeat_count(transport, expected=sent + 4, timeout_s=6.0)

        assert transport.dropped == [drop_command]
        assert session.loss_reason == ""
        assert session.state is SessionState.READY
    finally:
        stop.set()
        poller.join(timeout=2.0)
        session.stop()


def test_one_lost_heartbeat_reply_is_recovered_with_bench_timings(monkeypatch) -> None:
    _assert_ready_after_one_lost_reply(monkeypatch, "HEARTBEAT")


def test_lost_status_reply_does_not_starve_the_heartbeat(monkeypatch) -> None:
    _assert_ready_after_one_lost_reply(monkeypatch, "STATUS")


def test_heartbeat_no_session_reply_ends_the_session_at_once() -> None:
    transport = SessionTransport(heartbeat_failure="no_session")
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    started = time.monotonic()
    session.open()
    try:
        deadline = time.monotonic() + 2.0
        while session.state is SessionState.READY and time.monotonic() < deadline:
            time.sleep(0.005)
        assert session.state is SessionState.LOST
        assert time.monotonic() - started < 1.0  # well before HEARTBEAT_LOSS_S
        assert session.loss_reason == "ESP32 reports NO_SESSION to HEARTBEAT"
        assert transport.commands.count("HEARTBEAT") == 1
    finally:
        session.stop()


def test_status_without_active_session_marks_the_pi_session_lost() -> None:
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    try:
        deadline = time.monotonic() + 1.0
        while controller.logs.count("V2 STATUS") < 2 and time.monotonic() < deadline:
            controller.poll_serial()
            time.sleep(0.005)
        assert session.state is SessionState.READY

        transport.session_dropped = True  # ESP32 expired the session on its side
        deadline = time.monotonic() + 1.0
        while session.state is SessionState.READY and time.monotonic() < deadline:
            controller.poll_serial()
            time.sleep(0.005)

        assert session.loss_reason == "ESP32 STATUS reports no active session (comm_state=NO_SESSION)"
        controller.poll_serial()
        assert controller.state.connected is False
    finally:
        controller.shutdown()


def test_request_waiting_for_a_busy_uart_gives_up_after_its_timeout() -> None:
    transport = SessionTransport()
    client = V2Client(transport, timeout_s=0.1)
    client.open()
    client._request_lock.acquire()  # another request holds the UART
    try:
        started = time.monotonic()
        with pytest.raises(V2TimeoutError, match="UART busy: PING not sent within 0.10 s"):
            client.ping()
        assert time.monotonic() - started < 0.5
    finally:
        client._request_lock.release()


def test_stop_does_not_wait_forever_for_a_stuck_heartbeat(monkeypatch, caplog) -> None:
    monkeypatch.setattr(V2Session, "THREAD_JOIN_TIMEOUT_S", 0.2)
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    session.open()
    transport.stuck_s["HEARTBEAT"] = 1.0
    assert transport.stuck.wait(1.0)

    started = time.monotonic()
    with caplog.at_level("ERROR"):
        session.stop()

    assert time.monotonic() - started < 0.6
    assert "Heartbeat thread still running 0.2 s after stop" in caplog.text
    assert session.state is SessionState.DISCONNECTED


def test_close_and_pump_commands_do_not_wait_forever_for_a_stuck_status_poll(monkeypatch, caplog) -> None:
    monkeypatch.setattr(v2_ui_client, "POLL_JOIN_TIMEOUT_S", 0.2)
    monkeypatch.setattr(V2Session, "THREAD_JOIN_TIMEOUT_S", 0.2)  # heartbeat queued behind the stuck STATUS
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    client = V2UiClient(session)
    client.open_session()
    transport.stuck_s["STATUS"] = 1.0
    client.read_available()  # starts the background STATUS poll
    assert transport.stuck.wait(1.0)

    started = time.monotonic()
    with caplog.at_level("ERROR"):
        error = client._finish_pending_status()
        client.close()

    assert isinstance(error, V2TimeoutError)
    assert time.monotonic() - started < 1.0
    assert caplog.text.count("STATUS poll thread still running after 0.2 s") == 2


def test_reconnect_while_ready_restarts_on_a_fresh_port() -> None:
    transport = SessionTransport()
    session = V2Session(V2Client(transport), heartbeat_period_s=0.01)
    client = V2UiClient(session)
    client.open_session()

    try:
        client.reconnect_session()

        assert session.state is SessionState.READY
        assert (transport.close_count, transport.open_count) == (1, 2)
    finally:
        client.close()


def _faulted_window() -> tuple[SessionTransport, AppController, MainWindow]:
    """The GUI starts while the ESP32 holds a latched fault and no session."""
    transport = SessionTransport()
    transport.fault = "OVERTEMP"
    controller = AppController(V2UiClient(V2Session(V2Client(transport, timeout_s=0.05))))
    controller.OUTPUTS_STOPPED_S = 0.0
    controller.open_connection()
    QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._render()
    return transport, controller, window


def _poll_window(window: MainWindow, condition, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        window._poll_serial()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_fault_without_session_shows_its_cause_and_is_cleared_by_the_operator() -> None:
    transport, controller, window = _faulted_window()
    try:
        assert controller.state.session_state == "LOST"
        assert window.alarm_title.text() == "ESP32 fault: OVERTEMP"
        assert window.alarm_bar.objectName() == "alarmBarAlarm"
        assert window.clear_button.isVisibleTo(window)
        assert controller.activation_allowed is False
        # The port answers: closing it would block CLEAR ERROR and the GUI for 5 s.
        assert (transport.is_open, transport.close_count) == (True, 0)

        window.clear_button.click()

        assert _poll_window(window, lambda: controller.state.session_state == "READY")
        assert controller.state.connected is True
        assert "fault" not in window.alarm_title.text()
        assert transport.commands.count("CLEAR_ERROR") == 1
        assert not {"HEATER_ENABLE", "PUMP_START"}.intersection(transport.commands)
    finally:
        controller.shutdown()


def test_fault_without_session_is_never_cleared_automatically() -> None:
    transport, controller, window = _faulted_window()
    controller.AUTO_RECONNECT_DELAYS_S = (0.0,)
    controller._auto_reconnect_at = 0.0
    try:
        assert _poll_window(window, lambda: transport.commands.count("SYNC") >= 3)
        assert "CLEAR_ERROR" not in transport.commands
        assert window.alarm_title.text() == "ESP32 fault: OVERTEMP"
    finally:
        controller.shutdown()


def test_refused_clear_error_shows_the_refusal_and_keeps_the_fault() -> None:
    transport, controller, window = _faulted_window()
    transport.clear_refusal = "SENSOR_INVALID"
    try:
        window.clear_button.click()

        assert window.alarm_title.text() == "ESP32 fault: SENSOR_INVALID"
        assert window.clear_button.isVisibleTo(window)
        assert controller.state.session_state == "LOST"
        assert transport.commands.count("SYNC") == 1
    finally:
        controller.shutdown()


def test_stop_is_sent_and_keeps_the_fault_shown_without_session() -> None:
    transport, controller, window = _faulted_window()
    try:
        window._stop()

        assert transport.commands.count("STOP") == 1
        assert window.alarm_title.text() == "ESP32 fault: OVERTEMP"
    finally:
        controller.shutdown()


def test_link_loss_after_a_fault_shows_the_link_loss() -> None:
    transport, controller, window = _faulted_window()
    controller.AUTO_RECONNECT_DELAYS_S = (0.0, 60.0)
    controller._auto_reconnect_at = 0.0
    transport.drop_replies["PING"] = 1
    try:
        assert _poll_window(window, lambda: transport.dropped == ["PING"] and (
            window.alarm_title.text() == "ESP32 link lost"
        ))
        assert not window.clear_button.isVisibleTo(window)
        assert controller.state.last_error == "ESP32 not connected"
    finally:
        controller.shutdown()


def test_fault_that_is_not_latched_tells_to_restart_the_esp32() -> None:
    """Sensor init failed at ESP32 boot: FAULT without a latch, CLEAR ERROR cannot help."""
    _transport, controller, window = _faulted_window()
    try:
        assert "restart the ESP32" not in window.alarm_detail.text()
        controller.state.error_latched = False
        window._render()
        assert "restart the ESP32" in window.alarm_detail.text()
    finally:
        controller.shutdown()


def test_clear_error_is_disabled_while_a_reconnect_would_drop_it() -> None:
    transport, controller, window = _faulted_window()
    transport.reply_delay_s["PING"] = 0.04
    try:
        controller.request_reconnect()
        window._render()
        assert controller.reconnecting is True
        assert window.clear_button.isEnabled() is False

        assert _poll_window(window, lambda: not controller.reconnecting)
        assert window.clear_button.isEnabled() is True
    finally:
        controller.shutdown()
