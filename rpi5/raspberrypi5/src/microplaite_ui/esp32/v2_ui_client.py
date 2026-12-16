"""UI-facing adapter for the supervised ESP32 protocol V2 client."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from microplaite_ui.esp32.client import Esp32Client, Esp32ClientError, Esp32FaultError
from microplaite_ui.esp32.parser import ParsedMessage
from microplaite_ui.esp32.v2_client import (
    V2ClientError,
    V2Esp32Error,
    V2Response,
    V2Status,
    V2TimeoutError,
)
from microplaite_ui.esp32.v2_session import SessionState, V2Session

LOGGER = logging.getLogger(__name__)
# A STATUS poll ends within its lock wait and reply deadline (2 x 1.5 s); this
# bound only guards against a thread stuck in a driver call.
POLL_JOIN_TIMEOUT_S = 3.5

_STATUS_FIELDS = (
    "uptime_ms",
    "temp_c",
    "temperature_valid",
    "temperature_fault",
    "heater_mode",
    "heater_target_c",
    "heater_output_percent",
    "heater_gpio_on",
    "safety",
    "last_error",
    "error_latched",
    "pump_running",
    "pump_rpm",
    "pump_full_speed",
    "pump_readback_valid",
    "pump_bidirectional_supported",
    "pump_direction",
    "neopixel_enabled",
    "neopixel_brightness",
    "neopixel_keep_on",
    "neopixel_auto_off_supported",
    "system_state",
    "comm_state",
    "session_active",
    "heartbeat_age_ms",
    "max_target_c",
)


class V2UiClient(Esp32Client):
    """Expose V2Session/V2Client through the small interface used by the UI."""

    supports_legacy_logging = False
    requires_active_session = True

    def __init__(self, session: V2Session) -> None:
        self.session = session
        self.client = session.client
        self.port = str(getattr(getattr(self.client, "transport", None), "port", ""))
        self._poll_command_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._poll_thread: threading.Thread | None = None
        self._poll_message: ParsedMessage | None = None
        self._poll_error: Exception | None = None
        # ESP32 uptime of the newest STATUS handed to the UI in this session. A
        # background poll reply can arrive after a newer STATUS requested by a
        # command (START PID ends with one); the older reply must not overwrite it.
        self._delivered_uptime_ms: int | None = None
        self._closing = False

    @property
    def session_state(self) -> str:
        return self.session.state.value

    @property
    def session_loss_reason(self) -> str:
        return self.session.loss_reason

    def mark_session_lost(self, reason: str) -> None:
        self.session.mark_lost(reason)

    def open_session(self) -> ParsedMessage:
        self._closing = False
        with self._poll_lock:
            self._poll_message = None
            self._poll_error = None
            self._delivered_uptime_ms = None

        def open_session() -> ParsedMessage:
            try:
                status = self.session.open()
            except V2Esp32Error as exc:
                if exc.error != "SYSTEM_FAULT":
                    raise
                # SYNC refused: the STATUS read just before it holds the real cause.
                status = self._status_message(self.session.last_status)
                raise Esp32FaultError(exc.error, status) from exc
            return self._delivered(self._status_message(status))

        return self._run(open_session)

    def reconnect_session(self) -> ParsedMessage:
        def reconnect() -> ParsedMessage:
            # Keep the serial port open: V2Session.open() reuses it after a loss
            # unless a transport error already closed it.
            self._closing = True
            with self._poll_lock:
                thread = self._poll_thread
            poll_stopped = thread is None or self._join_poll(thread)
            if not poll_stopped or self.session.state is SessionState.READY:
                self.session.stop()
            return self.open_session()

        return self._run(reconnect)

    def status(self) -> ParsedMessage:
        return self._run(lambda: self._delivered(self._status_message(self.client.status())))

    def clear_error(self) -> ParsedMessage:
        return self._command(self.client.clear_error)

    def set_target(self, temp_c: float) -> ParsedMessage:
        return self._command(lambda: self.client.heater_set_target(temp_c))

    def set_pid(self, kp: float, ki: float, kd: float) -> ParsedMessage:
        return self._command(lambda: self.client.heater_set_pid(kp, ki, kd))

    def set_pid_limit(self, percent: float) -> ParsedMessage:
        return self._command(lambda: self.client.heater_set_pid_limit(percent))

    def set_power_limit(self, percent: float) -> ParsedMessage:
        return self._command(lambda: self.client.heater_set_power_limit(percent))

    def heater_enable(self, mode: str) -> ParsedMessage:
        return self._command(lambda: self.client.heater_enable(mode))

    def pid_on(self) -> ParsedMessage:
        return self.heater_enable("PID")

    def onoff_on(self) -> ParsedMessage:
        return self.heater_enable("ONOFF")

    def pid_off(self) -> ParsedMessage:
        return self._command(self.client.heater_disable)

    def stop(self) -> ParsedMessage:
        return self._command(self.client.stop)

    def pump_start(self, rpm: float, direction: str | None = None) -> ParsedMessage:
        return self._pump_command(lambda: self.client.pump_start(rpm, direction))

    def pump_stop(self) -> ParsedMessage:
        return self._pump_command(self.client.pump_stop, allow_failed_status=True)

    def pump_set_rpm(self, rpm: float, direction: str | None = None) -> ParsedMessage:
        return self._pump_command(lambda: self.client.pump_set_rpm(rpm, direction))

    def pump_prime(self) -> ParsedMessage:
        return self._pump_command(self.client.pump_prime)

    def pump_status(self) -> ParsedMessage:
        return self._pump_command(self.client.pump_status)

    def neopixel_set(
        self,
        enabled: bool,
        brightness: int,
        keep_on: bool | None = None,
    ) -> ParsedMessage:
        return self._command(
            lambda: self.client.neopixel_set(enabled, brightness, keep_on)
            if keep_on is not None
            else self.client.neopixel_set(enabled, brightness)
        )

    def read_available(self) -> list[ParsedMessage]:
        if self.session.state is SessionState.LOST:
            raise Esp32ClientError("V2 session LOST")
        if self.session.state is not SessionState.READY or self._closing:
            return []

        with self._poll_command_lock, self._poll_lock:
            error = self._poll_error
            self._poll_error = None
            message = self._poll_message
            self._poll_message = None
            if error is None and self._poll_thread is None:
                self._poll_thread = threading.Thread(
                    target=self._poll_status,
                    name="MicroplaiteV2Status",
                    daemon=True,
                )
                self._poll_thread.start()

        if error is not None:
            raise Esp32ClientError(str(error)) from error
        if message is None or not self.session.confirm_supervision():
            return []
        if not self._is_newer(message):
            LOGGER.debug("Dropped STATUS poll reply older than the last delivered STATUS")
            return []
        if message.fields.get("session_active") is False:
            # The ESP32 dropped the session (e.g. HEARTBEATs starved by other traffic)
            # while this side still counted it READY.
            self.session.mark_lost(
                f"ESP32 STATUS reports no active session (comm_state={message.fields.get('comm_state')})"
            )
            return []
        return [self._delivered(message)]

    def _is_newer(self, message: ParsedMessage) -> bool:
        uptime_ms = message.fields.get("uptime_ms")
        with self._poll_lock:
            last = self._delivered_uptime_ms
        return uptime_ms is None or last is None or uptime_ms >= last

    def _delivered(self, message: ParsedMessage) -> ParsedMessage:
        uptime_ms = message.fields.get("uptime_ms")
        if uptime_ms is not None:
            with self._poll_lock:
                if self._delivered_uptime_ms is None or uptime_ms > self._delivered_uptime_ms:
                    self._delivered_uptime_ms = uptime_ms
        return message

    def close(self) -> None:
        self._closing = True
        with self._poll_lock:
            thread = self._poll_thread
        if thread is not None and thread is not threading.current_thread():
            self._join_poll(thread)
        self.session.stop()

    def _join_poll(self, thread: threading.Thread) -> bool:
        thread.join(POLL_JOIN_TIMEOUT_S)
        if thread.is_alive():
            LOGGER.error("STATUS poll thread still running after %.1f s", POLL_JOIN_TIMEOUT_S)
            return False
        return True

    def _poll_status(self) -> None:
        try:
            message = self._status_message(self.client.status())
        except V2ClientError as exc:
            # One lost STATUS reply is tolerated: session supervision still declares
            # LOST when no STATUS is consumed within SUPERVISION_TIMEOUT_S.
            LOGGER.warning("STATUS poll failed, retrying: %s", exc)
            with self._poll_lock:
                self._poll_thread = None
            return
        except Exception as exc:  # noqa: BLE001 - preserve any worker failure for the UI thread
            with self._poll_lock:
                self._poll_error = exc
                self.session.mark_lost(str(exc))
                self._poll_thread = None
            return
        with self._poll_lock:
            self._poll_message = message
            self._poll_thread = None

    def _command(self, action: Callable[[], V2Response]) -> ParsedMessage:
        def command() -> ParsedMessage:
            try:
                return self._response_message(action())
            except V2Esp32Error as exc:
                return ParsedMessage(
                    ok=False,
                    error=exc.error,
                    raw=f"V2 ERR {exc.command or ''}".rstrip(),
                )

        return self._run(command)

    def _pump_command(
        self, action: Callable[[], V2Response], *, allow_failed_status: bool = False
    ) -> ParsedMessage:
        with self._poll_command_lock:
            error = self._finish_pending_status()
            if error is not None and not allow_failed_status:
                raise Esp32ClientError(str(error)) from error
            return self._command(action)

    def _finish_pending_status(self) -> Exception | None:
        with self._poll_lock:
            thread = self._poll_thread
        if thread is not None and thread is not threading.current_thread():
            if not self._join_poll(thread):
                return V2TimeoutError("STATUS poll still running")
        with self._poll_lock:
            error = self._poll_error
            self._poll_error = None
            self._poll_message = None
        return error

    @staticmethod
    def _run(action: Callable[[], ParsedMessage]) -> ParsedMessage:
        try:
            return action()
        except Esp32ClientError:
            raise
        except Exception as exc:
            raise Esp32ClientError(str(exc)) from exc

    def _status_message(self, status: V2Status) -> ParsedMessage:
        fields = {
            name: getattr(status, name)
            for name in _STATUS_FIELDS
            if getattr(status, name) is not None
        }
        fields["pump_bidirectional_supported"] = status.pump_bidirectional_supported
        fields["pump_direction"] = status.pump_direction
        # None = invalid reading: it must replace the last good temperature.
        fields["temp_c"] = status.temp_c
        if status.emergency_cutoff_c is not None:
            fields["safety_limit"] = status.emergency_cutoff_c
        fields["session_state"] = self.session_state
        return ParsedMessage(ok=True, is_status=True, fields=fields, raw="V2 STATUS")

    def _response_message(self, response: V2Response) -> ParsedMessage:
        status = V2Status.from_payload(response.payload)
        fields = {
            name: getattr(status, name)
            for name in _STATUS_FIELDS
            if getattr(status, name) is not None
        }
        if response.command == "PUMP_STATUS":
            fields["pump_direction"] = status.pump_direction
        fields["session_state"] = self.session_state
        raw = f"V2 {response.command or response.response_type}"
        return ParsedMessage(ok=True, fields=fields, raw=raw)
