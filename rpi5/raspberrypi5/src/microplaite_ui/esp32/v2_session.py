"""RPi-side lifecycle and heartbeat supervision for protocol V2."""

from __future__ import annotations

import logging
import threading
import time
from enum import Enum

from microplaite_ui.esp32.v2_client import V2Client, V2ClientError, V2Status
from microplaite_ui.esp32.v2_transport import V2TransportError

DEFAULT_HEARTBEAT_PERIOD_S = 0.5
LOGGER = logging.getLogger(__name__)


class SessionState(Enum):
    DISCONNECTED = "DISCONNECTED"
    READY = "READY"
    LOST = "LOST"


class V2Session:
    SUPERVISION_TIMEOUT_S = 2.0
    # LOST at the latest 2.5 s after the last acknowledged HEARTBEAT, before the
    # ESP32 itself stops all outputs (3 s without HEARTBEAT).
    HEARTBEAT_LOSS_S = 2.5

    def __init__(
        self,
        client: V2Client,
        heartbeat_period_s: float = DEFAULT_HEARTBEAT_PERIOD_S,
    ) -> None:
        if heartbeat_period_s <= 0:
            raise ValueError("heartbeat_period_s must be positive")
        self.client = client
        self.heartbeat_period_s = float(heartbeat_period_s)
        self.last_status: V2Status | None = None
        self._state = SessionState.DISCONNECTED
        self.loss_reason = ""
        self._supervision_deadline = 0.0
        self._heartbeat_deadline = 0.0
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None

    @property
    def state(self) -> SessionState:
        with self._state_lock:
            self._expire_supervision_locked(time.monotonic())
            return self._state

    def confirm_supervision(self) -> bool:
        """Extend the heartbeat window when the UI consumes a STATUS reply."""
        with self._state_lock:
            now = time.monotonic()
            self._expire_supervision_locked(now)
            if self._state is not SessionState.READY:
                return False
            self._supervision_deadline = now + self.SUPERVISION_TIMEOUT_S
            return True

    def mark_lost(self, reason: str) -> None:
        with self._state_lock:
            if self._state is SessionState.READY:
                self._mark_lost_locked(reason)

    def _expire_supervision_locked(self, now: float) -> None:
        if self._state is not SessionState.READY:
            return
        deadline, reason = min(
            (self._supervision_deadline, "ESP32 supervision timed out"),
            (
                self._heartbeat_deadline,
                f"No HEARTBEAT acknowledged for {self.HEARTBEAT_LOSS_S:g} s",
            ),
        )
        if now >= deadline:
            self._mark_lost_locked(reason)

    def _time_to_loss(self) -> float:
        with self._state_lock:
            deadline = min(self._supervision_deadline, self._heartbeat_deadline)
        return max(0.0, deadline - time.monotonic())

    def _mark_lost_locked(self, reason: str) -> None:
        LOGGER.warning("V2 session LOST: %s", reason)
        self.loss_reason = reason
        self._state = SessionState.LOST
        self._stop_event.set()

    @property
    def heartbeat_running(self) -> bool:
        with self._state_lock:
            thread = self._heartbeat_thread
        return thread is not None and thread.is_alive()

    def open(self) -> V2Status:
        previous_state = self.state
        if previous_state is SessionState.READY:
            raise RuntimeError("V2 session is already READY")
        self._stop_heartbeat()
        if previous_state is SessionState.LOST and self.client.is_open:
            self.client.close()
        try:
            self.client.open()
            self.client.ping()
            status = self.client.status()
            self.client.sync()
        except (V2ClientError, V2TransportError) as exc:
            LOGGER.warning("V2 session open failed: %s", exc)
            self._set_state(SessionState.LOST)
            raise

        self.last_status = status
        self._stop_event.clear()
        thread = threading.Thread(
            target=self._heartbeat_loop,
            name="MicroplaiteV2Heartbeat",
            daemon=True,
        )
        with self._state_lock:
            now = time.monotonic()
            self._supervision_deadline = now + self.SUPERVISION_TIMEOUT_S
            self._heartbeat_deadline = now + self.HEARTBEAT_LOSS_S
            self.loss_reason = ""
            self._state = SessionState.READY
            self._heartbeat_thread = thread
        try:
            thread.start()
        except Exception:
            self._stop_event.set()
            with self._state_lock:
                self._state = SessionState.LOST
                self._heartbeat_thread = None
            raise
        LOGGER.info(
            "V2 session READY: esp32 uptime_ms=%s system_state=%s safety=%s",
            status.uptime_ms,
            status.system_state,
            status.safety,
        )
        return status

    def stop(self) -> None:
        LOGGER.info("V2 session stopping")
        self._stop_heartbeat()
        try:
            self.client.close()
        finally:
            self._set_state(SessionState.DISCONNECTED)

    def _heartbeat_loop(self) -> None:
        failure = None
        try:
            # Never sleep or block past the loss deadline, so LOST is declared on time.
            while not self._stop_event.wait(
                min(self.heartbeat_period_s, self._time_to_loss())
            ):
                self._check_heartbeat()
                try:
                    # Supervision can expire while the heartbeat waits for the UART lock.
                    self.client.heartbeat(
                        before_write=self._check_heartbeat,
                        timeout_s=min(self.client.timeout_s, self._time_to_loss()),
                    )
                    with self._state_lock:
                        self._heartbeat_deadline = time.monotonic() + self.HEARTBEAT_LOSS_S
                except V2ClientError as exc:
                    # A lost or corrupted reply is retried until the loss deadline;
                    # transport errors (V2TransportError) are fatal immediately.
                    self._check_heartbeat()
                    LOGGER.warning("Heartbeat failed, retrying: %s", exc)
        except (V2ClientError, V2TransportError) as exc:
            failure = str(exc)
        finally:
            with self._state_lock:
                if failure is not None and not self._stop_event.is_set():
                    self._mark_lost_locked(failure)
                self._heartbeat_thread = None

    def _check_heartbeat(self) -> None:
        if self.state is not SessionState.READY or self._stop_event.is_set():
            raise V2ClientError("Heartbeat cancelled")

    def _stop_heartbeat(self) -> None:
        self._stop_event.set()
        with self._state_lock:
            thread = self._heartbeat_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        with self._state_lock:
            if self._heartbeat_thread is thread:
                self._heartbeat_thread = None

    def _set_state(self, state: SessionState) -> None:
        with self._state_lock:
            self._state = state
