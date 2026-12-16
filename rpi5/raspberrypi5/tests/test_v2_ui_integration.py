from __future__ import annotations

import csv
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from microplaite_ui.config import MIN_TARGET_C, THERMAL_TEST_MAX_TARGET_C
from microplaite_ui.core.controller import AppController
from microplaite_ui.core.state import normalize_pump_target_rpm
from microplaite_ui.esp32.client import Esp32ClientError
from microplaite_ui.esp32.fake_client import FakeEsp32Client
from microplaite_ui.esp32.parser import ParsedMessage
from microplaite_ui.esp32.v2_client import V2Esp32Error, V2Response, V2Status, V2TimeoutError
from microplaite_ui.esp32.v2_session import SessionState
from microplaite_ui.esp32.v2_ui_client import V2UiClient
from microplaite_ui.main import create_v2_ui_client
from microplaite_ui.services.phone_alerts import PhoneAlerts
from microplaite_ui.services.preferences import PreferencesStore, UserPreferences
from microplaite_ui.services.recipe_runner import (
    RecipeExecutionError,
    RecipeRunState,
    RecipeStatusSample,
)
from microplaite_ui.services.recipes import RecipeAction, RecipeDefinition, RecipeStep
from microplaite_ui.services.run_marker import RunMarker
from microplaite_ui.services.status_csv_logger import StatusCsvLogger
from microplaite_ui.ui.main_window import MainWindow


class RecordingV2Client:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.status_value = _status()
        self.status_started = threading.Event()
        self.release_status = threading.Event()
        self.block_status = False
        self.status_error: Exception | None = None
        self.pump_status_payload: dict[str, object] = {"pump_readback_valid": True}
        self.pump_rpm = 3.0
        self.pump_running = True
        self.pump_direction = "CW"
        self.pump_status_started = threading.Event()
        self.release_pump_status = threading.Event()
        self.block_pump_status = False

    def status(self) -> V2Status:
        self.calls.append(("status",))
        self.status_started.set()
        status = self.status_value
        if self.block_status:
            assert self.release_status.wait(1.0)
        if self.status_error is not None:
            raise self.status_error
        return status

    def clear_error(self) -> V2Response:
        return self._record("clear_error")

    def heater_set_target(self, value: float) -> V2Response:
        return self._record("heater_set_target", value)

    def heater_set_pid(self, kp: float, ki: float, kd: float) -> V2Response:
        return self._record("heater_set_pid", kp, ki, kd)

    def heater_set_pid_limit(self, value: float) -> V2Response:
        return self._record("heater_set_pid_limit", value)

    def heater_set_power_limit(self, value: float) -> V2Response:
        return self._record("heater_set_power_limit", value)

    def heater_enable(self, mode: str) -> V2Response:
        return self._record("heater_enable", mode)

    def heater_disable(self) -> V2Response:
        return self._record("heater_disable")

    def pump_start(self, rpm: float, direction: str | None = None) -> V2Response:
        self.pump_rpm, self.pump_running = rpm, True
        self.pump_direction = direction or "CW"
        args = (rpm,) if direction is None else (rpm, direction)
        return self._record("pump_start", *args)

    def pump_stop(self) -> V2Response:
        self.pump_rpm, self.pump_running = 0.1, False
        return self._record("pump_stop")

    def pump_set_rpm(self, rpm: float, direction: str | None = None) -> V2Response:
        self.pump_rpm = rpm
        self.pump_direction = direction or "CW"
        args = (rpm,) if direction is None else (rpm, direction)
        return self._record("pump_set_rpm", *args)

    def pump_prime(self) -> V2Response:
        return self._record("pump_prime")

    def pump_status(self) -> V2Response:
        self.pump_status_started.set()
        if self.block_pump_status:
            assert self.release_pump_status.wait(1.0)
        return self._record("pump_status", **{
            "pump_running": self.pump_running,
            "pump_rpm": self.pump_rpm,
            "pump_direction": self.pump_direction,
            "pump_full_speed": False,
            **self.pump_status_payload,
        })

    def neopixel_set(
        self,
        enabled: bool,
        brightness: int,
        keep_on: bool | None = None,
    ) -> V2Response:
        args = (enabled, brightness)
        if keep_on is not None:
            args += (keep_on,)
        return self._record("neopixel_set", *args)

    def stop(self) -> V2Response:
        return self._record("stop")

    def _record(self, name: str, *args, **payload) -> V2Response:
        self.calls.append((name, *args))
        return V2Response(1, "OK", name.upper(), payload)


class RecordingSession:
    loss_reason = ""

    def mark_lost(self, reason: str) -> None:
        if self.state is SessionState.READY:
            self.loss_reason = reason
            self.state = SessionState.LOST

    def confirm_supervision(self) -> bool:
        return self.state is SessionState.READY

    def __init__(self, client: RecordingV2Client) -> None:
        self.client = client
        self.state = SessionState.DISCONNECTED
        self.open_calls = 0
        self.stop_calls = 0

    def open(self) -> V2Status:
        self.open_calls += 1
        self.state = SessionState.READY
        return self.client.status_value

    def stop(self) -> None:
        self.stop_calls += 1
        self.state = SessionState.DISCONNECTED


class FailingSession(RecordingSession):
    def open(self) -> V2Status:
        self.state = SessionState.LOST
        raise RuntimeError("USB unavailable")


def _status(**changes) -> V2Status:
    values = {
        "uptime_ms": 1000,
        "temp_c": 24.5,
        "temperature_valid": True,
        "temperature_fault": 0,
        "heater_mode": "PID",
        "heater_target_c": 44.0,
        "heater_output_percent": 12.5,
        "heater_gpio_on": True,
        "safety": "OK",
        "last_error": "NONE",
        "error_latched": False,
        "pump_running": True,
        "pump_rpm": 3.0,
        "pump_full_speed": False,
        "pump_readback_valid": True,
        "neopixel_enabled": True,
        "neopixel_brightness": 35,
        "system_state": "RUNNING",
        "comm_state": "ACTIVE",
        "session_active": True,
        "heartbeat_age_ms": 125,
    }
    values.update(changes)
    return V2Status(**values)


def _ready_controller() -> tuple[AppController, RecordingV2Client, RecordingSession]:
    client = RecordingV2Client()
    session = RecordingSession(client)
    controller = AppController(V2UiClient(session))
    controller.open_connection()
    return controller, client, session


def _recipe(*steps: RecipeStep) -> RecipeDefinition:
    return RecipeDefinition("Test recipe", tuple(steps), Path("test.json"))


def _wait_recipe(controller: AppController, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while controller.recipe_progress.state is RecipeRunState.RUNNING:
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not reach a terminal state")
        time.sleep(0.005)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (10, 10.0),
        (-10, -10.0),
        (0.14, 0.1),
        (-0.14, -0.1),
        (0.15, 0.2),
        (-0.15, -0.2),
        (0.0, 0.0),
        (-0.0, 0.0),
        (100.0, 100.0),
        (-100.0, -100.0),
    ],
)
def test_normalizes_signed_pump_target_to_one_decimal(value, expected) -> None:
    result = normalize_pump_target_rpm(value)

    assert result == expected
    if expected == 0.0:
        assert str(result) == "0.0"


@pytest.mark.parametrize(
    "value",
    [True, "10", None, float("nan"), float("inf"), float("-inf"), 100.1, -100.1],
)
def test_rejects_invalid_signed_pump_target(value) -> None:
    with pytest.raises((TypeError, ValueError), match="pump target"):
        normalize_pump_target_rpm(value)


@pytest.mark.parametrize("direction", ["CW", "CCW"])
def test_status_propagates_bidirectional_capability_and_reported_direction(
    direction: str,
) -> None:
    controller, client, _ = _ready_controller()
    client.status_value = _status(
        pump_bidirectional_supported=True,
        pump_direction=direction,
        pump_readback_valid=True,
    )

    controller.refresh_status()

    assert controller.state.pump.bidirectional_supported is True
    assert controller.state.pump.direction == direction


def test_status_without_capability_clears_previous_bidirectional_support() -> None:
    controller, client, _ = _ready_controller()
    client.status_value = _status(
        pump_bidirectional_supported=True,
        pump_direction="CCW",
    )
    controller.refresh_status()
    client.status_value = _status(
        pump_bidirectional_supported=None,
        pump_direction=None,
    )

    controller.refresh_status()

    assert controller.state.pump.bidirectional_supported is None
    assert controller.state.pump.direction is None


def test_unconfirmed_status_direction_is_not_kept_as_controller_state() -> None:
    controller, client, _ = _ready_controller()
    client.status_value = _status(
        pump_bidirectional_supported=True,
        pump_direction="CCW",
        pump_readback_valid=False,
    )

    controller.refresh_status()

    assert controller.state.pump.direction is None


def test_old_firmware_positive_start_keeps_legacy_json_shape() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = None
    controller.state.pump.running = False
    controller.state.pump.readback = True
    client.calls.clear()

    controller.set_pump_target_rpm(10.0)
    controller.start_pump()

    assert client.calls == [("pump_start", 10.0), ("pump_status",)]


def test_old_firmware_rejects_negative_target_without_command() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = None
    controller.state.pump.running = False
    controller.state.pump.readback = True
    previous_target = controller.state.pump.target_rpm
    client.calls.clear()

    with pytest.raises(ValueError, match="bidirectional"):
        controller.set_pump_target_rpm(-10.0)

    assert controller.state.pump.target_rpm == previous_target
    assert client.calls == []


@pytest.mark.parametrize(
    ("target", "amplitude", "direction"),
    [
        (-100.0, 100.0, "CCW"),
        (-10.0, 10.0, "CCW"),
        (-0.1, 0.1, "CCW"),
        (0.1, 0.1, "CW"),
        (10.0, 10.0, "CW"),
        (100.0, 100.0, "CW"),
    ],
)
def test_bidirectional_start_sends_positive_amplitude_and_direction(
    target: float,
    amplitude: float,
    direction: str,
) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.running = False
    controller.state.pump.readback = True
    client.calls.clear()

    controller.set_pump_target_rpm(target)
    controller.start_pump()

    assert controller.state.pump.target_rpm == target
    assert client.calls == [("pump_start", amplitude, direction), ("pump_status",)]


@pytest.mark.parametrize(
    ("current_target", "reported_direction", "new_target", "direction"),
    [(5.0, "CW", 10.0, "CW"), (-5.0, "CCW", -10.0, "CCW")],
)
def test_running_same_direction_updates_signed_target(
    current_target: float,
    reported_direction: str,
    new_target: float,
    direction: str,
) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = current_target
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = reported_direction
    client.calls.clear()

    controller.set_pump_target_rpm(new_target)

    assert controller.state.pump.target_rpm == new_target
    assert client.calls == [("pump_set_rpm", abs(new_target), direction), ("pump_status",)]


@pytest.mark.parametrize(
    ("current_target", "reported_direction", "new_target"),
    [(10.0, "CW", -10.0), (-10.0, "CCW", 10.0)],
)
def test_running_sign_change_restarts_once_after_fresh_stop_confirmation(
    current_target: float,
    reported_direction: str,
    new_target: float,
) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = current_target
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = reported_direction
    client.pump_status_payload = {
        "pump_running": False,
        "pump_rpm": 0.1,
        "pump_readback_valid": True,
        "pump_direction": reported_direction,
    }
    client.calls.clear()

    controller.set_pump_target_rpm(new_target)

    assert controller.state.pump.target_rpm == new_target
    assert controller.state.pump.direction_change_pending is False
    expected_direction = "CCW" if new_target < 0 else "CW"
    assert client.calls == [
        ("pump_stop",),
        ("pump_status",),
        ("pump_start", abs(new_target), expected_direction),
        ("pump_status",),
    ]


@pytest.mark.parametrize(
    "pump_status_payload",
    [
        {"pump_running": False, "pump_readback_valid": False, "pump_direction": "CW"},
        {"pump_running": True, "pump_readback_valid": True, "pump_direction": "CW"},
    ],
)
def test_running_sign_change_stays_blocked_without_fresh_stop_confirmation(
    pump_status_payload: dict[str, object],
) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 10.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = pump_status_payload
    client.calls.clear()

    controller.set_pump_target_rpm(-10.0)
    controller.start_pump()

    assert controller.state.pump.target_rpm == -10.0
    assert controller.state.pump.direction_change_pending is True
    assert "not confirmed" in controller.state.pump.confirmation_error.lower()
    assert controller.state.last_error == ""
    assert client.calls == [("pump_stop",), ("pump_status",)]


def test_running_sign_change_transport_failure_never_starts_inverse_direction() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 10.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"

    def fail_status() -> V2Response:
        client.calls.append(("pump_status",))
        raise RuntimeError("pump status timeout")

    client.pump_status = fail_status
    client.calls.clear()

    controller.set_pump_target_rpm(-10.0)

    assert controller.state.connected is False
    assert controller.state.pump.direction_change_pending is False
    assert "pump status timeout" in controller.state.last_message
    assert client.calls == [("pump_stop",), ("pump_status",)]
    assert not any(call[0] == "pump_start" for call in client.calls)


def test_operator_stop_invalidates_reverse_start_before_late_rj_confirmation() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 10.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.block_pump_status = True
    client.calls.clear()

    controller.request_pump_target_rpm(-10.0, allow_restart=True)
    assert client.pump_status_started.wait(1.0)
    stop_thread = threading.Thread(target=controller.stop_pump)
    stop_thread.start()
    client.release_pump_status.set()
    stop_thread.join(1.0)
    assert controller.wait_for_pump_updates(1.0)

    assert stop_thread.is_alive() is False
    assert not any(call[0] == "pump_start" for call in client.calls)
    assert client.calls[-2:] == [("pump_stop",), ("pump_status",)]


def test_lost_invalidates_reverse_start_before_late_rj_confirmation() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 10.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.block_pump_status = True
    client.calls.clear()

    controller.request_pump_target_rpm(-10.0, allow_restart=True)
    assert client.pump_status_started.wait(1.0)
    controller._mark_connection_lost("USB disconnected")
    client.release_pump_status.set()
    assert controller.wait_for_pump_updates(1.0)

    assert not any(call[0] == "pump_start" for call in client.calls)


def test_fault_invalidates_reverse_start_before_late_rj_confirmation() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 10.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.block_pump_status = True
    client.calls.clear()

    controller.request_pump_target_rpm(-10.0, allow_restart=True)
    assert client.pump_status_started.wait(1.0)
    controller._apply(
        ParsedMessage(
            ok=True,
            is_status=True,
            fields={"system_state": "FAULT"},
            raw="V2 STATUS",
        )
    )
    client.release_pump_status.set()
    assert controller.wait_for_pump_updates(1.0)

    assert not any(call[0] == "pump_start" for call in client.calls)


def test_shutdown_invalidates_reverse_start_before_late_rj_confirmation() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 10.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.block_pump_status = True
    client.calls.clear()

    controller.request_pump_target_rpm(-10.0, allow_restart=True)
    assert client.pump_status_started.wait(1.0)
    shutdown_thread = threading.Thread(target=controller.shutdown)
    shutdown_thread.start()
    client.release_pump_status.set()
    shutdown_thread.join(1.0)

    assert shutdown_thread.is_alive() is False
    assert not any(call[0] == "pump_start" for call in client.calls)


def test_rapid_running_updates_keep_latest_value_without_unbounded_queue() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.02
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 3.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": True,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.calls.clear()

    for target in (4.0, 5.0, 6.0, 7.0, 8.0):
        controller.request_pump_target_rpm(target, allow_restart=True)
    assert controller.wait_for_pump_updates(1.0)

    updates = [call for call in client.calls if call[0] == "pump_set_rpm"]
    assert updates[-1] == ("pump_set_rpm", 8.0, "CW")
    assert len(updates) <= 2


def test_latest_target_during_reversal_is_started_exactly_once() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 5.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.block_pump_status = True
    generation = controller.pump_activation_generation
    client.calls.clear()

    controller.request_pump_target_rpm(
        -5.0,
        allow_restart=True,
        activation_generation=generation,
    )
    assert client.pump_status_started.wait(1.0)
    controller.request_pump_target_rpm(
        -7.0,
        allow_restart=True,
        activation_generation=generation,
    )
    client.release_pump_status.set()
    assert controller.wait_for_pump_updates(1.0)

    starts = [call for call in client.calls if call[0] == "pump_start"]
    assert starts == [("pump_start", 7.0, "CCW")]


def test_async_target_from_stopped_never_starts_pump() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.running = False
    controller.state.pump.readback = True
    client.calls.clear()

    controller.request_pump_target_rpm(-4.0, allow_restart=False)
    assert controller.wait_for_pump_updates(1.0)

    assert controller.state.pump.target_rpm == -4.0
    assert client.calls == []


def test_running_slider_intent_can_cross_zero_and_restart_once() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 4.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    generation = controller.pump_activation_generation
    client.calls.clear()

    controller.request_pump_target_rpm(
        0.0,
        allow_restart=True,
        activation_generation=generation,
    )
    assert controller.wait_for_pump_updates(1.0)
    controller.request_pump_target_rpm(
        -4.0,
        allow_restart=True,
        activation_generation=generation,
    )
    assert controller.wait_for_pump_updates(1.0)

    assert client.calls == [
        ("pump_stop",),
        ("pump_status",),
        ("pump_start", 4.0, "CCW"),
        ("pump_status",),
    ]


def test_final_zero_from_running_intent_stays_stopped() -> None:
    controller, client, _ = _ready_controller()
    controller.PUMP_UPDATE_INTERVAL_S = 0.0
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.calls.clear()

    controller.request_pump_target_rpm(0.0, allow_restart=True)
    assert controller.wait_for_pump_updates(1.0)

    assert controller.state.pump.target_rpm == 0.0
    assert client.calls == [("pump_stop",), ("pump_status",)]
    assert not any(call[0] == "pump_start" for call in client.calls)


@pytest.mark.parametrize("stop_kind", ["pump", "global"])
def test_operator_stop_cancels_pending_direction_change(stop_kind: str) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.direction_change_pending = True
    client.calls.clear()

    if stop_kind == "pump":
        controller.stop_pump()
    else:
        controller.stop()

    assert controller.state.pump.direction_change_pending is False
    expected = [("pump_stop",), ("pump_status",)] if stop_kind == "pump" else [("stop",)]
    assert client.calls == expected
    assert not any(call[0] == "pump_start" for call in client.calls)


def test_lost_and_reconnect_cancel_pending_change_without_resuming_pump() -> None:
    controller, client, session = _ready_controller()
    controller.state.pump.direction_change_pending = True
    session.state = SessionState.LOST

    controller.poll_serial()

    assert controller.state.pump.direction_change_pending is False
    client.status_value = _status(
        pump_running=False,
        pump_readback_valid=True,
        pump_bidirectional_supported=True,
        pump_direction="CW",
        system_state="READY",
    )
    client.calls.clear()
    controller.reconnect()

    assert controller.state.pump.direction_change_pending is False
    assert not any(call[0] == "pump_start" for call in client.calls)


def test_fault_cancels_pending_direction_change() -> None:
    controller, _, _ = _ready_controller()
    controller.state.pump.direction_change_pending = True

    controller._apply(
        ParsedMessage(
            ok=True,
            is_status=True,
            fields={"system_state": "FAULT"},
            raw="V2 STATUS",
        )
    )

    assert controller.state.pump.direction_change_pending is False


@pytest.mark.parametrize("zero", [0.0, -0.0])
def test_zero_target_uses_pump_stop_never_zero_motion_command(zero: float) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.calls.clear()

    controller.set_pump_target_rpm(zero)

    assert controller.state.pump.target_rpm == 0.0
    assert client.calls == [("pump_stop",), ("pump_status",)]


def test_prime_refusal_is_reported_without_automatic_stop_or_connection_loss() -> None:
    controller, client, _ = _ready_controller()

    def reject_prime() -> V2Response:
        client.calls.append(("pump_prime",))
        raise V2Esp32Error(12, "PUMP_PRIME", "PUMP_REQUIRES_STOP")

    client.pump_prime = reject_prime
    client.calls.clear()

    controller.prime_pump()

    assert controller.state.connected is True
    assert controller.state.last_error == "PUMP_REQUIRES_STOP"
    assert client.calls == [("pump_prime",), ("pump_status",)]
    assert ("pump_stop",) not in client.calls
    assert ("stop",) not in client.calls


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (
            RecipeStep(RecipeAction.SET_TEMPERATURE, target_c=44.3),
            [("heater_set_target", 44.3)],
        ),
        (RecipeStep(RecipeAction.HEATER_OFF), [("heater_disable",)]),
        (
            RecipeStep(RecipeAction.PUMP_START, rpm=3.0),
            [("pump_start", 3.0), ("pump_status",)],
        ),
        (
            RecipeStep(RecipeAction.PUMP_SET_RPM, rpm=4.0),
            [("pump_set_rpm", 4.0), ("pump_status",)],
        ),
        (
            RecipeStep(RecipeAction.PUMP_STOP),
            [("pump_stop",), ("pump_status",)],
        ),
        (
            RecipeStep(RecipeAction.PUMP_PRIME),
            [("pump_prime",), ("pump_status",)],
        ),
        (
            RecipeStep(RecipeAction.NEOPIXEL, enabled=True, brightness=35),
            [("neopixel_set", True, 35)],
        ),
    ],
)
def test_recipe_action_maps_to_existing_v2_command(
    step: RecipeStep,
    expected: list[tuple],
) -> None:
    controller, client, _ = _ready_controller()
    client.calls.clear()
    controller.state.pump.running = step.action is RecipeAction.PUMP_SET_RPM
    controller.state.pump.readback = True

    controller.start_recipe(_recipe(step))
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED
    assert client.calls == expected


def test_recipe_negative_start_maps_to_positive_amplitude_and_ccw() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.running = False
    controller.state.pump.readback = True
    client.calls.clear()

    controller.start_recipe(
        _recipe(RecipeStep(RecipeAction.PUMP_START, rpm=-3.0))
    )
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED
    assert controller.state.pump.target_rpm == -3.0
    assert client.calls == [("pump_start", 3.0, "CCW"), ("pump_status",)]


def test_recipe_negative_target_is_rejected_without_bidirectional_capability() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = None
    controller.state.pump.running = False
    controller.state.pump.readback = True
    client.calls.clear()

    controller.start_recipe(
        _recipe(RecipeStep(RecipeAction.PUMP_START, rpm=-3.0))
    )
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.ERROR
    assert "bidirectional" in controller.recipe_progress.error
    assert not any(call[0] == "pump_start" for call in client.calls)
    assert client.calls == [("stop",)]


def test_recipe_negative_same_direction_update_uses_ccw() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = -3.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CCW"
    client.calls.clear()

    controller.start_recipe(
        _recipe(RecipeStep(RecipeAction.PUMP_SET_RPM, rpm=-4.0))
    )
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED
    assert client.calls == [("pump_set_rpm", 4.0, "CCW"), ("pump_status",)]


@pytest.mark.parametrize(
    "action",
    [RecipeAction.PUMP_START, RecipeAction.PUMP_SET_RPM],
)
def test_recipe_zero_stops_running_pump_without_zero_motion_command(
    action: RecipeAction,
) -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.calls.clear()

    controller.start_recipe(_recipe(RecipeStep(action, rpm=0.0)))
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED
    assert client.calls == [("pump_stop",), ("pump_status",)]
    assert not any(call[0] in {"pump_start", "pump_set_rpm"} for call in client.calls)


def test_recipe_sign_change_stops_confirms_and_starts_new_direction() -> None:
    controller, client, _ = _ready_controller()
    controller.state.pump.bidirectional_supported = True
    controller.state.pump.target_rpm = 3.0
    controller.state.pump.running = True
    controller.state.pump.readback = True
    controller.state.pump.direction = "CW"
    client.pump_status_payload = {
        "pump_running": False,
        "pump_readback_valid": True,
        "pump_direction": "CW",
    }
    client.calls.clear()

    controller.start_recipe(
        _recipe(RecipeStep(RecipeAction.PUMP_SET_RPM, rpm=-4.0))
    )
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED
    assert controller.state.pump.target_rpm == -4.0
    assert client.calls == [
        ("pump_stop",),
        ("pump_status",),
        ("pump_start", 4.0, "CCW"),
        ("pump_status",),
    ]


def test_recipe_pid_on_uses_existing_ordered_pid_start_sequence() -> None:
    controller, client, _ = _ready_controller()
    client.calls.clear()

    controller.start_recipe(
        _recipe(
            RecipeStep(RecipeAction.SET_TEMPERATURE, target_c=44.3),
            RecipeStep(RecipeAction.HEATER_PID_ON),
        )
    )
    _wait_recipe(controller)

    assert client.calls == [
        ("heater_set_target", 44.3),
        ("clear_error",),
        ("heater_set_target", 44.3),
        ("heater_set_pid", 8.0, 0.03, 20.0),
        ("heater_set_pid_limit", 15.0),
        ("heater_enable", "PID"),
        ("status",),
    ]


def test_recipe_rejects_legacy_client_before_any_command() -> None:
    client = FakeEsp32Client()
    controller = AppController(client)
    controller.refresh_status()

    with pytest.raises(RecipeExecutionError, match="V2 session"):
        controller.start_recipe(_recipe(RecipeStep(RecipeAction.HEATER_OFF)))

    assert controller.recipe_progress.state is RecipeRunState.STOPPED


def test_only_successful_v2_status_messages_publish_recipe_samples() -> None:
    controller, _, _ = _ready_controller()
    initial_sequence = controller._recipe_status_sequence
    samples: list[RecipeStatusSample] = []
    controller._recipe_runner.publish_status = samples.append

    controller._apply(ParsedMessage(ok=True, raw="V2 PING"))
    controller._apply(
        ParsedMessage(
            ok=False,
            is_status=True,
            raw="V2 STATUS ERROR",
            fields={"temp_c": 44.0, "temperature_valid": True},
        )
    )
    controller._apply(
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"temp_c": 44.1, "temperature_valid": True},
        )
    )

    assert [sample.sequence for sample in samples] == [initial_sequence + 1]
    assert samples[0].temp_c == 44.1
    assert samples[0].temperature_valid is True


def test_recipe_status_sample_never_reuses_stale_app_state_temperature() -> None:
    controller, _, _ = _ready_controller()
    initial_sequence = controller._recipe_status_sequence
    controller.state.temp_c = 55.0
    controller.state.temperature_valid = True
    samples: list[RecipeStatusSample] = []
    controller._recipe_runner.publish_status = samples.append

    controller._apply(
        ParsedMessage(ok=True, is_status=True, raw="V2 STATUS", fields={})
    )
    controller._apply(
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"temp_c": 44.0},
        )
    )

    assert [sample.sequence for sample in samples] == [
        initial_sequence + 1,
        initial_sequence + 2,
    ]
    assert samples[0].temp_c is None
    assert samples[0].temperature_valid is None
    assert samples[1].temp_c == 44.0
    assert samples[1].temperature_valid is None


def test_legacy_log_does_not_publish_recipe_status_sample() -> None:
    controller = AppController(FakeEsp32Client())
    samples: list[RecipeStatusSample] = []
    controller._recipe_runner.publish_status = samples.append

    controller._apply(
        ParsedMessage(
            ok=True,
            is_log=True,
            raw="LOG,1000,44.3",
            fields={"temp_c": 44.3, "temperature_valid": True},
        )
    )

    assert samples == []


def test_wait_temperature_ignores_pre_wait_status_and_accepts_next_status() -> None:
    controller, _, _ = _ready_controller()
    matching = ParsedMessage(
        ok=True,
        is_status=True,
        raw="V2 STATUS",
        fields={"temp_c": 44.3, "temperature_valid": True},
    )
    controller._apply(matching)

    controller.start_recipe(
        _recipe(
            RecipeStep(
                RecipeAction.WAIT_TEMPERATURE,
                target_c=44.3,
                tolerance_c=0.3,
                timeout_s=1.0,
            )
        )
    )
    deadline = time.monotonic() + 0.2
    while controller.recipe_progress.current_step != "WAIT_TEMPERATURE":
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not enter WAIT_TEMPERATURE")
        time.sleep(0.005)
    assert controller.recipe_progress.state is RecipeRunState.RUNNING

    controller._apply(matching)
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED


def test_stop_recipe_sets_stopped_before_sending_global_stop() -> None:
    controller, client, _ = _ready_controller()
    observed: list[RecipeRunState] = []
    stop_called = threading.Event()
    original_stop = client.stop

    def observing_stop() -> V2Response:
        observed.append(controller.recipe_progress.state)
        stop_called.set()
        return original_stop()

    client.stop = observing_stop
    client.calls.clear()
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.WAIT, seconds=30.0)))

    controller.stop_recipe()

    assert stop_called.wait(0.2)
    assert observed == [RecipeRunState.STOPPED]
    assert client.calls == [("stop",)]


def test_global_stop_cancels_recipe_before_sending_hardware_stop() -> None:
    controller, client, _ = _ready_controller()
    observed: list[RecipeRunState] = []
    original_stop = client.stop

    def observing_stop() -> V2Response:
        observed.append(controller.recipe_progress.state)
        return original_stop()

    client.stop = observing_stop
    client.calls.clear()
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.WAIT, seconds=30.0)))

    controller.stop()

    assert observed == [RecipeRunState.STOPPED]
    assert client.calls == [("stop",)]


@pytest.mark.parametrize("global_stop", [True, False])
def test_stop_cancels_recipe_pid_enable_between_serial_commands(monkeypatch, global_stop) -> None:
    controller, client, _ = _ready_controller()
    before_enable = threading.Event()
    release_recipe = threading.Event()
    call_message = controller._call_message

    def pause_before_enable(action, **kwargs):
        if action == controller.client.pid_on:
            before_enable.set()
            assert release_recipe.wait(1.0)
        return call_message(action, **kwargs)

    monkeypatch.setattr(controller, "_call_message", pause_before_enable)
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.HEATER_PID_ON)))
    try:
        assert before_enable.wait(1.0)
        if global_stop:
            controller.stop()
        else:
            controller.stop_recipe()
    finally:
        release_recipe.set()
        controller._recipe_runner.close()

    assert controller.recipe_progress.state is RecipeRunState.STOPPED
    assert client.calls[-1] == ("stop",)
    assert ("heater_enable", "PID") not in client.calls
    assert client.calls.count(("stop",)) == 1


def test_connection_lost_interrupts_recipe_without_hardware_stop() -> None:
    controller, client, session = _ready_controller()
    client.calls.clear()
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.WAIT, seconds=30.0)))

    session.state = SessionState.LOST
    controller.poll_serial()
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.ERROR
    assert controller.recipe_progress.error == "Connection LOST"
    assert ("stop",) not in client.calls


def test_read_available_transport_error_interrupts_recipe_without_stop() -> None:
    controller, client, _ = _ready_controller()
    client.calls.clear()
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.WAIT, seconds=30.0)))

    def fail_read() -> list[ParsedMessage]:
        raise Esp32ClientError("USB disappeared")

    controller.client.read_available = fail_read
    controller.poll_serial()
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.ERROR
    assert ("stop",) not in client.calls


@pytest.mark.parametrize(
    "fault_fields",
    [
        {"system_state": "FAULT"},
        {"safety": "ERROR"},
        {"error_latched": True},
    ],
)
def test_fault_status_interrupts_recipe_before_stop_and_skips_steps(
    fault_fields: dict[str, object],
) -> None:
    controller, client, _ = _ready_controller()
    stop_states: list[RecipeRunState] = []
    stop_called = threading.Event()
    original_stop = client.stop

    def observing_stop() -> V2Response:
        stop_states.append(controller.recipe_progress.state)
        stop_called.set()
        return original_stop()

    client.stop = observing_stop
    client.calls.clear()
    controller.start_recipe(
        _recipe(
            RecipeStep(
                RecipeAction.WAIT_TEMPERATURE,
                target_c=44.3,
                tolerance_c=0.3,
                timeout_s=30.0,
            ),
            RecipeStep(RecipeAction.HEATER_OFF),
        )
    )
    deadline = time.monotonic() + 0.2
    while controller.recipe_progress.current_step != "WAIT_TEMPERATURE":
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not enter WAIT_TEMPERATURE")
        time.sleep(0.005)

    controller._apply(
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={
                "temp_c": 44.3,
                "temperature_valid": True,
                **fault_fields,
            },
        )
    )
    _wait_recipe(controller)

    assert controller.recipe_progress.state is RecipeRunState.ERROR
    assert stop_called.wait(0.2)
    assert stop_states == [RecipeRunState.ERROR]
    assert ("heater_disable",) not in client.calls


def test_reconnect_does_not_resume_terminal_recipe() -> None:
    controller, client, session = _ready_controller()
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.WAIT, seconds=30.0)))
    session.state = SessionState.LOST
    controller.poll_serial()
    _wait_recipe(controller)
    client.status_value = _status(system_state="READY", comm_state="ACTIVE")
    client.calls.clear()

    controller.reconnect()
    time.sleep(0.01)

    assert controller.recipe_progress.state is RecipeRunState.ERROR
    assert not any(call[0] in {"heater_enable", "pump_start"} for call in client.calls)


def test_shutdown_stops_recipe_worker_before_closing_client_without_stop() -> None:
    controller, client, _ = _ready_controller()
    states_at_close: list[RecipeRunState] = []
    original_close = controller.client.close

    def observing_close() -> None:
        states_at_close.append(controller.recipe_progress.state)
        original_close()

    controller.client.close = observing_close
    client.calls.clear()
    controller.start_recipe(_recipe(RecipeStep(RecipeAction.WAIT, seconds=30.0)))

    controller.shutdown()

    assert states_at_close == [RecipeRunState.STOPPED]
    assert ("stop",) not in client.calls


def test_setpoint_is_bounded_by_the_esp32_reported_thermal_profile() -> None:
    client = RecordingV2Client()
    client.status_value = _status(max_target_c=37.5, emergency_cutoff_c=38.0)
    session = RecordingSession(client)
    controller = AppController(V2UiClient(session))
    controller.open_connection()

    controller.set_target_from_ui(51.1)

    assert controller.state.max_target_c == 37.5
    assert controller.state.safety_limit == 38.0
    assert controller.max_target_c == 37.5
    assert controller.state.target_c == 37.5


def test_setpoint_falls_back_to_config_limit_without_esp32_profile() -> None:
    controller, _client, _session = _ready_controller()

    controller.set_target_from_ui(99.0)

    assert controller.state.max_target_c is None
    assert controller.state.target_c == THERMAL_TEST_MAX_TARGET_C


def test_setpoint_never_goes_below_the_esp32_minimum() -> None:
    controller, client, _session = _ready_controller()
    client.calls.clear()

    controller.set_target_from_ui(5.0)

    assert MIN_TARGET_C == 20.0
    assert controller.state.target_c == 20.0
    assert client.calls == [("heater_set_target", 20.0)]

    QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    controller.state.mode = "IDLE"
    window._manual_target_c = 20.5
    window._nudge_target(-1.0)

    assert window._manual_target_c == 20.0


def test_minimum_setpoint_matches_the_esp32_firmware() -> None:
    header = (
        Path(__file__).resolve().parents[3]
        / "firmware/Microplaite_ESP32/include/configSafety.h"
    ).read_text(encoding="utf-8")

    assert f"SAFETY_MIN_TARGET_TEMP_C = {MIN_TARGET_C}f;" in header


def test_v2_status_maps_all_ui_state_fields() -> None:
    client = RecordingV2Client()
    client.status_value = _status(
        neopixel_keep_on=True,
        neopixel_auto_off_supported=True,
    )
    session = RecordingSession(client)
    controller = AppController(V2UiClient(session))
    controller.open_connection()

    state = controller.state

    assert session.state is SessionState.READY
    assert state.connected is True
    assert state.temp_c == 24.5
    assert state.temperature_valid is True
    assert state.temperature_fault == 0
    assert state.heater_mode == "PID"
    assert state.heater_target_c == 44.0
    assert state.heater_output_percent == 12.5
    assert state.heater_gpio_on is True
    assert state.safety == "OK"
    assert state.last_error == ""
    assert state.error_latched is False
    assert state.pump_running is True
    assert state.pump_rpm == 3.0
    assert state.pump_full_speed is False
    assert state.pump_readback_valid is True
    assert state.neopixel_enabled is True
    assert state.neopixel_brightness == 35
    assert state.neopixel_keep_on is True
    assert state.neopixel_auto_off_supported is True
    assert state.system_state == "RUNNING"
    assert state.comm_state == "ACTIVE"
    assert state.session_state == "READY"
    assert state.session_active is True
    assert state.heartbeat_age_ms == 125


def test_v2_controller_routes_heating_pump_neopixel_and_global_stop() -> None:
    controller, client, _ = _ready_controller()
    client.calls.clear()
    controller.state.target_c = 44.0
    controller.state.pump.target_rpm = 3.0

    controller.start_pid()
    controller.start_pump()
    controller.set_neopixel_brightness(35)
    controller.set_neopixel_enabled(True)
    controller.stop()

    assert client.calls == [
        ("clear_error",),
        ("heater_set_target", 44.0),
        ("heater_set_pid", 8.0, 0.03, 20.0),
        ("heater_set_pid_limit", 15.0),
        ("heater_enable", "PID"),
        ("status",),
        ("pump_start", 3.0),
        ("pump_status",),
        ("neopixel_set", True, 35),
        ("neopixel_set", True, 35),
        ("stop",),
    ]


@pytest.mark.parametrize(("saved_target", "expected"), [(None, 41.0), (37.5, 37.5)])
def test_manual_pid_starts_at_the_selected_setpoint_after_status_poll(saved_target, expected) -> None:
    app = QApplication.instance() or QApplication([])
    if saved_target is not None:
        PreferencesStore().save(UserPreferences(target_c=saved_target))
    controller, client, _ = _ready_controller()
    client.status_value = _status(heater_mode="IDLE", heater_target_c=38.0)
    window = MainWindow(controller)
    window.timer.stop()
    window._refresh()

    assert window.home_setpoint.text() == f"{expected:.2f} °C"
    client.calls.clear()
    window.start_button.click()
    app.processEvents()

    assert client.calls[:2] == [("clear_error",), ("heater_set_target", expected)]
    assert ("heater_enable", "PID") in client.calls
    window.close()


def test_startup_with_saved_target_sends_no_heater_command() -> None:
    QApplication.instance() or QApplication([])
    PreferencesStore().save(UserPreferences(target_c=41.1))
    controller, client, _ = _ready_controller()
    client.calls.clear()

    window = MainWindow(controller)
    window.timer.stop()

    assert controller.state.target_c == 41.1
    assert not any(call[0].startswith("heater") for call in client.calls)
    window.close()


def test_manual_setpoint_survives_stop_and_restart_after_status_poll() -> None:
    app = QApplication.instance() or QApplication([])
    controller, client, _ = _ready_controller()
    client.status_value = _status(heater_mode="IDLE", heater_target_c=37.5)
    window = MainWindow(controller)
    window.timer.stop()
    window._refresh()

    window.home_target_plus_button.click()
    window.stop_button.click()
    window._refresh()
    window.close()
    app.processEvents()

    assert PreferencesStore().load().target_c == 41.1
    next_controller, next_client, _ = _ready_controller()
    next_client.status_value = _status(heater_mode="IDLE", heater_target_c=37.5)
    restarted = MainWindow(next_controller)
    restarted.timer.stop()
    restarted._refresh()
    assert restarted.home_setpoint.text() == "41.10 °C"
    restarted.close()


def test_v2_ui_client_forwards_optional_neopixel_keep_on() -> None:
    client = RecordingV2Client()
    session = RecordingSession(client)
    adapter = V2UiClient(session)
    session.state = SessionState.READY

    adapter.neopixel_set(True, 50, keep_on=True)
    adapter.neopixel_set(False, 50)

    assert client.calls == [
        ("neopixel_set", True, 50, True),
        ("neopixel_set", False, 50),
    ]


def test_neopixel_keep_on_selection_while_off_is_local_only() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.enabled = False
    controller.state.neopixel.auto_off_supported = True
    client.calls.clear()

    controller.set_neopixel_keep_on(True)

    assert controller.state.neopixel.keep_on_requested is True
    assert client.calls == []


def test_neopixel_keep_on_change_while_on_is_sent_when_supported() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.enabled = True
    controller.state.neopixel.auto_off_supported = True
    client.calls.clear()

    controller.set_neopixel_keep_on(True)

    assert client.calls == [("neopixel_set", True, 35, True)]


def test_old_firmware_keeps_historical_neopixel_command_and_rejects_keep_on() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.auto_off_supported = None
    client.calls.clear()

    controller.set_neopixel_keep_on(True)
    controller.set_neopixel_enabled(True)

    assert controller.state.neopixel.keep_on_requested is False
    assert client.calls == [("neopixel_set", True, 35)]


def test_timelapse_neopixel_never_inherits_live_keep_on() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.auto_off_supported = True
    controller.state.neopixel.keep_on_requested = True
    client.calls.clear()

    controller.timelapse_neopixel_on()
    controller.timelapse_neopixel_off()

    assert controller.state.neopixel.keep_on_requested is True
    assert client.calls == [
        ("neopixel_set", True, 35, False),
        ("neopixel_set", False, 35, False),
    ]


def test_live_neopixel_starts_once_with_selected_keep_on_policy() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.enabled = False
    controller.state.neopixel.auto_off_supported = True
    controller.state.neopixel.keep_on_requested = True
    client.calls.clear()

    controller.start_live_neopixel(50)

    assert controller.state.neopixel.brightness_percent == 50
    assert client.calls == [("neopixel_set", True, 50, True)]


def test_reported_neopixel_auto_off_does_not_erase_local_keep_on_choice() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.keep_on_requested = True
    client.status_value = _status(
        neopixel_enabled=False,
        neopixel_keep_on=False,
        neopixel_auto_off_supported=True,
    )

    controller.refresh_status()

    assert controller.state.neopixel.enabled is False
    assert controller.state.neopixel.keep_on_reported is False
    assert controller.state.neopixel.keep_on_requested is True


def test_neopixel_keep_on_ui_is_synchronized_and_capability_gated() -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.enabled = False
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._render()

    assert window.test_keep_neopixel_on_check.isEnabled() is False
    assert window.camera_keep_neopixel_on_check.isEnabled() is False

    controller.state.neopixel.auto_off_supported = True
    client.calls.clear()
    window._render()
    window.camera_keep_neopixel_on_check.click()
    app.processEvents()

    assert window.camera_keep_neopixel_on_check.isChecked() is True
    assert window.test_keep_neopixel_on_check.isChecked() is True
    assert client.calls == []


def test_manual_neopixel_off_during_live_is_not_undone_by_render(monkeypatch) -> None:
    controller, client, _ = _ready_controller()
    controller.state.neopixel.auto_off_supported = True
    controller.state.neopixel.keep_on_requested = True
    controller.state.neopixel.enabled = False
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()

    def fake_start_usb_camera(mode: str, video=None) -> bool:
        window._camera_mode = mode
        return True

    monkeypatch.setattr(window, "_start_usb_camera", fake_start_usb_camera)
    client.calls.clear()

    window._start_live_video()
    window._camera_status_changed("ready", "")
    window.camera_neopixel_off_button.click()
    window._render()
    app.processEvents()

    assert client.calls[-2:] == [
        ("neopixel_set", True, 80, True),
        ("neopixel_set", False, 80, False),
    ]
    assert controller.state.neopixel.enabled is False


def test_ui_stop_uses_hardware_stop_not_session_stop() -> None:
    controller, client, session = _ready_controller()
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    client.calls.clear()

    window.stop_button.click()
    app.processEvents()

    assert ("stop",) in client.calls
    assert session.stop_calls == 0


def test_v2_status_poll_never_starts_a_second_request_while_one_is_running() -> None:
    controller, client, _ = _ready_controller()
    client.calls.clear()
    client.block_status = True

    controller.poll_serial()
    assert client.status_started.wait(0.2)
    controller.poll_serial()
    controller.poll_serial()

    assert client.calls == [("status",)]
    client.release_status.set()
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and controller.state.temp_c != 24.5:
        controller.poll_serial()
        time.sleep(0.005)


def test_status_poll_reply_older_than_a_command_status_is_dropped(tmp_path) -> None:
    client = RecordingV2Client()
    session = RecordingSession(client)
    controller = AppController(V2UiClient(session), status_logger=StatusCsvLogger(tmp_path))
    controller.open_connection()
    controller.start_logging()
    client.status_value = _status(uptime_ms=2000, heater_mode="IDLE")
    client.block_status = True
    controller.poll_serial()
    assert client.status_started.wait(0.2)

    # START PID ends with its own STATUS, newer than the poll still in flight.
    client.block_status = False
    client.status_value = _status(uptime_ms=3000, heater_mode="PID")
    controller.refresh_status()
    client.release_status.set()
    deadline = time.monotonic() + 0.3
    while time.monotonic() < deadline:
        controller.poll_serial()
        time.sleep(0.005)

    assert controller.state.heater_mode == "PID"
    assert controller.state.uptime_ms == 3000

    client.status_value = _status(uptime_ms=4000, heater_mode="IDLE")
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and controller.state.uptime_ms != 4000:
        controller.poll_serial()
        time.sleep(0.005)
    controller.stop_logging()

    assert controller.state.heater_mode == "IDLE"
    rows = controller.logging_path.read_text().splitlines()[1:]
    uptimes = [int(row.split(",")[2]) for row in rows]
    assert uptimes == sorted(uptimes)


@pytest.mark.parametrize(
    ("session_state", "system_state"),
    [(SessionState.LOST, "IDLE"), (SessionState.READY, "FAULT")],
)
def test_lost_or_fault_disables_activation_but_keeps_stop_available(
    session_state: SessionState,
    system_state: str,
) -> None:
    controller, client, session = _ready_controller()
    session.state = session_state
    controller.state.session_state = session_state.value
    controller.state.system_state = system_state
    controller.state.comm_state = "LOST" if session_state is SessionState.LOST else "ACTIVE"
    controller.state.connected = session_state is SessionState.READY
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._render()
    client.calls.clear()

    assert window.start_button.isEnabled() is False
    assert window.temperature_start_button.isEnabled() is False
    assert window.pump_start_button.isEnabled() is False
    assert window.pump_prime_button.isEnabled() is False
    assert window.home_target_minus_button.isEnabled() is False
    assert window.home_target_plus_button.isEnabled() is False
    assert window.thermal_target_minus_button.isEnabled() is False
    assert window.thermal_target_plus_button.isEnabled() is False
    assert window.test_neopixel_on_button.isEnabled() is False
    assert window.test_neopixel_off_button.isEnabled() is True
    assert window.stop_button.isEnabled() is True
    window.stop_button.click()
    app.processEvents()

    assert client.calls[0] == ("stop",)
    assert client.calls.count(("stop",)) == 1
    assert not any(call[0] in {"heater_enable", "pump_start", "pump_prime"} for call in client.calls)


def test_unconfirmed_pump_is_not_rendered_as_confirmed_stopped() -> None:
    controller, _, _ = _ready_controller()
    controller.state.pump_running = False
    controller.state.pump_readback_valid = False
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._render()
    app.processEvents()

    assert window.home_pump_status.text() == "Unconfirmed"
    assert window.pump_status.text() == "Unconfirmed"


def test_close_stops_session_without_sending_hardware_stop() -> None:
    controller, client, session = _ready_controller()
    client.calls.clear()

    controller.shutdown()

    assert session.stop_calls == 1
    assert ("stop",) not in client.calls


def test_lost_session_stops_status_polling_and_reports_connection_loss() -> None:
    controller, client, session = _ready_controller()
    client.calls.clear()
    session.state = SessionState.LOST

    controller.poll_serial()
    controller.poll_serial()

    assert client.calls == []
    assert controller.state.connected is False
    assert controller.state.session_state == "LOST"
    assert controller.state.comm_state == "LOST"
    assert controller.state.last_error == "ESP32 not connected"
    assert list(controller.logs).count("V2 session LOST") == 1


def test_failed_status_poll_does_not_queue_another_status() -> None:
    controller, client, _ = _ready_controller()
    client.calls.clear()
    client.status_error = RuntimeError("status failed")

    controller.poll_serial()
    assert client.status_started.wait(0.2)
    deadline = time.monotonic() + 0.5
    while controller.state.connected and time.monotonic() < deadline:
        controller.poll_serial()
        time.sleep(0.005)

    assert controller.state.connected is False
    assert client.calls == [("status",)]


def test_v2_adapter_translates_session_errors_to_controller_errors() -> None:
    controller, _, session = _ready_controller()
    session.state = SessionState.LOST

    with pytest.raises(Esp32ClientError):
        controller.client.read_available()


def test_production_factory_owns_one_v2_serial_transport() -> None:
    ui_client = create_v2_ui_client("/dev/test-esp32", baudrate=57600)

    assert isinstance(ui_client, V2UiClient)
    assert ui_client.client.transport.port == "/dev/test-esp32"
    assert ui_client.client.transport.baudrate == 57600
    assert ui_client.session.client is ui_client.client


def test_connection_failure_still_allows_ui_to_open_disconnected() -> None:
    client = RecordingV2Client()
    controller = AppController(V2UiClient(FailingSession(client)))

    controller.open_connection()
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    app.processEvents()

    assert controller.state.connected is False
    assert controller.state.session_state == "LOST"
    assert window.start_button.isEnabled() is False
    assert window.stop_button.isEnabled() is True


def test_v2_status_adds_valid_temperature_to_existing_history() -> None:
    controller, client, _ = _ready_controller()
    controller.state.temp_history.clear()
    client.status_value = _status(uptime_ms=1250, temp_c=25.25, temperature_valid=True)

    controller.refresh_status()

    assert list(controller.state.temp_history) == [(1250, 25.25)]


def test_v2_status_does_not_add_invalid_temperature_to_history() -> None:
    controller, client, _ = _ready_controller()
    controller.state.temp_history.clear()
    client.status_value = _status(uptime_ms=1250, temp_c=25.25, temperature_valid=False)

    controller.refresh_status()

    assert list(controller.state.temp_history) == []


def _sensor_invalid_status() -> V2Status:
    """STATUS sent when the MAX31856 stopped converting: no temperature, no fault bit."""
    return _status(
        uptime_ms=1200,
        temp_c=None,
        temperature_valid=False,
        temperature_fault=0,
        heater_output_percent=0.0,
        heater_gpio_on=False,
        safety="ERROR",
        last_error="SENSOR_INVALID",
        error_latched=True,
        system_state="FAULT",
    )


def test_status_without_temperature_clears_the_last_value(tmp_path: Path) -> None:
    client = RecordingV2Client()
    client.status_value = _status(temp_c=41.1)
    controller = AppController(
        V2UiClient(RecordingSession(client)), status_logger=StatusCsvLogger(tmp_path)
    )
    controller.open_connection()
    path = controller.start_logging()
    controller.refresh_status()
    trend = list(controller.state.trend_history)
    QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()

    client.status_value = _sensor_invalid_status()
    controller.refresh_status()
    controller.stop_logging()
    window._render()

    assert controller.state.temp_c is None
    assert [temp for _, temp in controller.state.temp_history][-1] == 41.1
    assert list(controller.state.trend_history) == trend
    for label in (window.home_temp_value, window.temperature_temp_value, window.thermal_temp_value):
        assert label.text() == "--.- °C"
    assert window.home_last_temp.text() == "Last value 41.10 °C"
    with path.open(newline="", encoding="utf-8") as csv_file:
        rows = list(csv.DictReader(csv_file))
    assert [row["temp_c"] for row in rows] == ["41.1", ""]
    assert rows[-1]["temperature_valid"] == "False"


def test_command_reply_without_temperature_keeps_the_last_value() -> None:
    controller, client, _ = _ready_controller()

    controller.set_target_from_ui(41.1)

    assert ("heater_set_target", 41.1) in client.calls
    assert controller.state.temp_c == 24.5


@pytest.mark.parametrize(
    ("last_error", "restart_advised"), [("SENSOR_INVALID", True), ("OVERTEMP", False)]
)
def test_sensor_invalid_alarm_advises_an_esp32_restart(last_error: str, restart_advised: bool) -> None:
    controller, client, _ = _ready_controller()
    QApplication.instance() or QApplication([])
    sent: list[tuple[str, str, str]] = []
    alerts = PhoneAlerts("https://ntfy.example/topic")
    alerts.send = lambda *args: sent.append(args)
    window = MainWindow(controller, phone_alerts=alerts)
    window.timer.stop()

    client.status_value = replace(_sensor_invalid_status(), last_error=last_error)
    controller.refresh_status()
    window._render()

    detail = window.alarm_detail.text()
    assert "press CLEAR ERROR" in detail
    assert ("restart the ESP32" in detail) is restart_advised
    assert sent[-1] == ("Alarm", f"ESP32 fault: {last_error}", detail)


def test_v2_temperature_history_uses_local_time_when_uptime_is_missing() -> None:
    controller, client, _ = _ready_controller()
    controller.state.temp_history.clear()
    client.status_value = _status(uptime_ms=None, temp_c=25.25, temperature_valid=True)

    controller.refresh_status()

    [(time_ms, temp_c)] = controller.state.temp_history
    assert time_ms >= 0
    assert temp_c == 25.25


def test_temperature_graph_receives_multiple_v2_status_points() -> None:
    controller, client, _ = _ready_controller()
    controller.state.temp_history.clear()
    for uptime_ms, temp_c in ((1200, 25.0), (1400, 25.5), (1600, 26.0)):
        client.status_value = _status(uptime_ms=uptime_ms, temp_c=temp_c)
        controller.refresh_status()
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._render()
    app.processEvents()

    xs, ys = window._plot_curves[0].getData()

    assert list(xs) == pytest.approx([0.0, 0.2, 0.4])
    assert list(ys) == pytest.approx([25.0, 25.5, 26.0])


def test_stale_status_cannot_overwrite_newer_confirmed_pump_status() -> None:
    controller, client, _ = _ready_controller()
    adapter = controller.client
    client.calls.clear()
    client.status_started.clear()
    client.block_status = True
    client.status_value = _status(pump_running=False, pump_readback_valid=False)

    controller.poll_serial()
    assert client.status_started.wait(0.2)

    command = threading.Thread(target=controller.start_pump)
    command.start()
    time.sleep(0.02)
    client.release_status.set()
    command.join(1.0)
    assert not command.is_alive()
    assert controller.state.pump_readback_valid is True

    client.block_status = False
    client.status_value = _status(pump_running=True, pump_readback_valid=True)
    controller.poll_serial()

    assert adapter.session_state == "READY"
    assert controller.state.pump_readback_valid is True


def test_newer_unconfirmed_status_is_not_hidden_after_pump_confirmation() -> None:
    controller, client, _ = _ready_controller()
    controller.start_pump()
    assert controller.state.pump_readback_valid is True
    client.status_value = _status(pump_running=True, pump_readback_valid=False)

    controller.refresh_status()

    assert controller.state.pump_running is True
    assert controller.state.pump_readback_valid is False


def test_lost_waits_before_the_first_automatic_reconnect() -> None:
    controller, _, session = _ready_controller()
    session.state = SessionState.LOST

    controller.poll_serial()
    controller.poll_serial()
    controller.poll_serial()

    assert session.open_calls == 1
    assert controller.state.session_state == "LOST"


class FlakySession(RecordingSession):
    fail_opens = 0

    def open(self) -> V2Status:
        if self.fail_opens:
            self.fail_opens -= 1
            self.state = SessionState.LOST
            raise RuntimeError("USB unavailable")
        return super().open()


def _poll_until(controller: AppController, condition, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        controller.poll_serial()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


_ACTUATOR_CALLS = {"heater_enable", "pump_start", "pump_set_rpm", "pump_prime", "neopixel_set"}


def test_lost_session_reconnects_automatically_without_resuming_outputs(tmp_path) -> None:
    client = RecordingV2Client()
    session = RecordingSession(client)
    controller = AppController(V2UiClient(session), status_logger=StatusCsvLogger(tmp_path))
    controller.AUTO_RECONNECT_DELAYS_S = (0.0,)
    controller.open_connection()
    first_csv = controller.start_logging()

    session.state = SessionState.LOST
    controller.poll_serial()

    assert controller.state.connected is False
    assert controller.logging_active is False
    assert controller.link_alarm.startswith("ESP32 link lost at ")

    client.status_value = _status(
        heater_mode="IDLE",
        heater_output_percent=0.0,
        heater_gpio_on=False,
        pump_running=False,
        system_state="READY",
        comm_state="ACTIVE",
    )
    client.calls.clear()

    assert _poll_until(controller, lambda: controller.state.connected)
    assert session.stop_calls == 0  # the serial port is kept open
    assert session.open_calls == 2
    assert controller.state.session_state == "READY"
    assert controller.state.heater_mode == "IDLE"
    assert controller.state.pump_running is False
    assert not any(call[0] in _ACTUATOR_CALLS for call in client.calls)
    assert controller.logging_active is True
    assert controller.logging_path != first_csv
    assert "restored at" in controller.link_alarm

    controller.clear_error()

    assert controller.link_alarm == ""


def test_failed_automatic_reconnects_back_off_and_keep_the_first_loss_time(caplog) -> None:
    client = RecordingV2Client()
    session = FlakySession(client)
    controller = AppController(V2UiClient(session))
    controller.AUTO_RECONNECT_DELAYS_S = (0.0, 0.05)
    controller.open_connection()
    session.fail_opens = 2

    session.state = SessionState.LOST
    controller.poll_serial()
    lost_at = controller.link_alarm.split(",")[0]

    with caplog.at_level("WARNING"):
        assert _poll_until(controller, lambda: controller.state.connected)

    failures = [r.getMessage() for r in caplog.records if "reconnect attempt" in r.getMessage()]
    assert failures == [
        "Automatic ESP32 reconnect attempt 1 failed: USB unavailable",
        "Automatic ESP32 reconnect attempt 2 failed: USB unavailable",
    ]
    assert session.open_calls == 2
    assert controller.state.session_state == "READY"
    assert controller.link_alarm.startswith(lost_at + ", restored at ")


def test_link_alarm_is_shown_until_the_operator_restarts_the_heater() -> None:
    controller, client, session = _ready_controller()
    controller.AUTO_RECONNECT_DELAYS_S = (0.0,)
    session.state = SessionState.LOST
    client.status_value = _status(system_state="READY", comm_state="ACTIVE")
    assert _poll_until(controller, lambda: controller.state.connected)
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()

    window._render()
    app.processEvents()

    assert window.alarm_bar.objectName() == "alarmBarWarning"
    assert "ESP32 link lost at" in window.alarm_title.text()
    assert "restored at" in window.alarm_title.text()
    assert window.clear_button.isVisibleTo(window)

    controller.start_pid()
    window._render()

    assert "ESP32 link lost" not in window.alarm_title.text()
    assert window.alarm_bar.objectName() == "alarmBarNone"


def test_restart_after_unclean_stop_resumes_csv_and_raises_an_alarm(tmp_path) -> None:
    marker = RunMarker(tmp_path / "microplaite-running.json", boot_id="boot-a")
    marker.write(logging_wanted=True)
    client = RecordingV2Client()
    session = RecordingSession(client)
    controller = AppController(
        V2UiClient(session), status_logger=StatusCsvLogger(tmp_path / "csv"), run_marker=marker
    )

    controller.recover_previous_run()
    controller.open_connection()

    assert controller.logging_active is True
    assert controller.alarms[0].startswith("Application restarted after an unexpected stop, ")
    assert not any(call[0] in _ACTUATOR_CALLS for call in client.calls)
    assert marker.previous_run() == {"logging": True, "boot_id": "boot-a"}

    controller.stop_logging()
    assert marker.previous_run() == {"logging": False, "boot_id": "boot-a"}
    controller.clear_error()
    assert controller.alarms == []
    controller.shutdown()
    assert marker.previous_run() is None


def test_restart_after_pi_reboot_names_the_reboot(tmp_path) -> None:
    path = tmp_path / "microplaite-running.json"
    RunMarker(path, boot_id="boot-a").write(logging_wanted=False)
    controller = AppController(
        V2UiClient(RecordingSession(RecordingV2Client())),
        status_logger=StatusCsvLogger(tmp_path / "csv"),
        run_marker=RunMarker(path, boot_id="boot-b"),
    )

    controller.recover_previous_run()

    assert controller.alarms[0].startswith("Raspberry Pi restarted (reboot or power loss), ")
    assert controller.logging_active is False


def test_clean_previous_run_starts_without_alarm_or_logging(tmp_path) -> None:
    marker = RunMarker(tmp_path / "microplaite-running.json", boot_id="boot-a")
    controller = AppController(
        V2UiClient(RecordingSession(RecordingV2Client())),
        status_logger=StatusCsvLogger(tmp_path / "csv"),
        run_marker=marker,
    )

    controller.recover_previous_run()

    assert controller.alarms == []
    assert controller.logging_active is False
    assert marker.previous_run() == {"logging": False, "boot_id": "boot-a"}


def test_reconnect_button_reopens_session_without_resuming_outputs() -> None:
    controller, client, session = _ready_controller()
    controller.OUTPUTS_STOPPED_S = 0.0
    session.state = SessionState.LOST
    controller.poll_serial()
    controller.state.mode = "PID"
    controller.state.pump_running = True
    controller.state.neopixel_enabled = True
    client.status_value = _status(
        heater_mode="IDLE",
        heater_output_percent=0.0,
        heater_gpio_on=False,
        pump_running=False,
        pump_rpm=0.1,
        pump_readback_valid=True,
        neopixel_enabled=False,
        system_state="READY",
        comm_state="ACTIVE",
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._render()
    client.calls.clear()

    assert window.reconnect_button.isEnabled() is True
    window.reconnect_button.click()
    app.processEvents()

    assert _poll_until(controller, lambda: controller.state.session_state == "READY")
    window._render()
    assert session.stop_calls == 0  # the serial port is kept open
    assert session.open_calls == 2
    assert controller.state.connected is True
    assert controller.state.session_state == "READY"
    assert controller.state.mode == "IDLE"
    assert controller.state.pump_running is False
    assert controller.state.neopixel_enabled is False
    assert not any(
        call[0] in {"heater_enable", "pump_start", "pump_prime", "neopixel_set"}
        for call in client.calls
    )
    assert window.reconnect_button.isEnabled() is False


def test_stop_is_operational_again_after_manual_reconnect() -> None:
    controller, client, session = _ready_controller()
    session.state = SessionState.LOST
    controller.poll_serial()
    client.status_value = _status(system_state="READY", comm_state="ACTIVE")

    controller.reconnect()
    client.calls.clear()
    controller.stop()

    assert client.calls == [("stop",)]


class BlockingSession(RecordingSession):
    def __init__(self, client: RecordingV2Client) -> None:
        super().__init__(client)
        self.release = threading.Event()
        self.opening = threading.Event()

    def open(self) -> V2Status:
        if self.open_calls:
            self.opening.set()
            assert self.release.wait(5)
        return super().open()


def test_operator_reconnect_runs_in_background_and_sends_stop_when_it_ends() -> None:
    client = RecordingV2Client()
    session = BlockingSession(client)
    controller = AppController(V2UiClient(session))
    controller.OUTPUTS_STOPPED_S = 0.0
    controller.open_connection()
    session.state = SessionState.LOST
    controller.poll_serial()

    started = time.monotonic()
    controller.request_reconnect()
    controller.poll_serial()
    assert session.opening.wait(2)
    client.calls.clear()
    controller.stop()

    assert time.monotonic() - started < 0.5
    assert controller.state.last_message == "STOP pending: sent when the ESP32 link is back"
    assert client.calls == []
    session.release.set()
    assert _poll_until(controller, lambda: controller.state.session_state == "READY")
    assert client.calls[0] == ("stop",)
    controller.poll_serial()
    assert client.calls.count(("stop",)) == 1


def test_stop_without_reply_is_sent_again_after_the_link_is_back() -> None:
    controller, client, _session = _ready_controller()
    controller.AUTO_RECONNECT_DELAYS_S = (0.0,)
    original_stop = client.stop
    client.stop = lambda: (_ for _ in ()).throw(V2TimeoutError("no reply"))

    controller.stop()

    assert controller.state.session_state == "LOST"
    client.stop = original_stop
    client.calls.clear()
    assert _poll_until(controller, lambda: controller.state.session_state == "READY")
    assert client.calls.count(("stop",)) == 1


def test_manual_reconnect_waits_until_the_esp32_has_stopped_its_outputs() -> None:
    """A SYNC less than 3 s after the last HEARTBEAT would keep heater and pump on."""
    assert AppController.OUTPUTS_STOPPED_S > 3.0
    controller, _client, session = _ready_controller()
    controller.OUTPUTS_STOPPED_S = 0.3
    session.state = SessionState.LOST
    controller.poll_serial()
    lost_at = time.monotonic()

    controller.request_reconnect()

    assert "next reconnect in" in controller.link_alarm
    while time.monotonic() - lost_at < 0.2:
        controller.poll_serial()
        assert session.open_calls == 1
        time.sleep(0.01)
    assert _poll_until(controller, lambda: controller.state.session_state == "READY")
    assert session.open_calls == 2


def test_link_lost_again_during_the_reconnect_is_not_shown_as_restored() -> None:
    controller, _client, session = _ready_controller()
    controller.AUTO_RECONNECT_DELAYS_S = (0.0, 60.0)
    session.state = SessionState.LOST
    controller.poll_serial()
    controller.poll_serial()
    controller._auto_reconnect_thread.join(1.0)
    session.state = SessionState.LOST  # Lost again before the GUI applies the result.

    controller.poll_serial()

    assert controller.state.session_state == "LOST"
    assert "restored" not in controller.link_alarm
    assert "next reconnect in" in controller.link_alarm


def test_stop_is_sent_at_once_while_the_manual_reconnect_waits() -> None:
    controller, client, session = _ready_controller()
    session.state = SessionState.LOST
    controller.poll_serial()
    controller.request_reconnect()
    client.calls.clear()

    controller.stop()

    assert client.calls == [("stop",)]


def test_late_gui_tick_is_logged(caplog) -> None:
    controller, _client, _session = _ready_controller()
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()
    window._last_tick_at = time.monotonic() - 1.5

    with caplog.at_level("WARNING"):
        window._poll_serial()
    app.processEvents()

    assert "GUI thread was blocked for 1.5 s" in caplog.text


def test_esp32_restart_seen_after_reconnect_raises_an_alarm_until_cleared() -> None:
    client = RecordingV2Client()
    session = RecordingSession(client)
    controller = AppController(V2UiClient(session))
    controller.AUTO_RECONNECT_DELAYS_S = (0.0,)
    client.status_value = _status(uptime_ms=5_000_000, system_state="READY", heater_mode="IDLE")
    controller.open_connection()
    assert controller.alarms == []

    session.state = SessionState.LOST
    controller.poll_serial()
    client.status_value = _status(uptime_ms=4_000, system_state="READY", heater_mode="IDLE")
    assert _poll_until(controller, lambda: controller.state.session_state == "READY")

    alarm = controller.alarms[-1]
    assert alarm.startswith("ESP32 restarted before ")
    assert "(uptime 5000 s -> 4 s)" in alarm
    controller.clear_error()
    assert not any(alarm.startswith("ESP32 restarted") for alarm in controller.alarms)


def test_v2_status_adds_one_trend_sample_per_period_with_heater_output() -> None:
    controller, client, _ = _ready_controller()
    controller.state.trend_history.clear()
    client.status_value = _status(temp_c=40.5, heater_output_percent=33.0)
    controller.refresh_status()
    client.status_value = _status(temp_c=40.7, heater_output_percent=34.0)
    controller.refresh_status()

    [(time_s, temp_c, heater)] = controller.state.trend_history
    assert time_s <= time.monotonic()
    assert (temp_c, heater) == (40.5, 33.0)


def test_v2_status_does_not_add_invalid_temperature_to_trend() -> None:
    controller, client, _ = _ready_controller()
    controller.state.trend_history.clear()
    client.status_value = _status(temp_c=25.25, temperature_valid=False)

    controller.refresh_status()

    assert list(controller.state.trend_history) == []
