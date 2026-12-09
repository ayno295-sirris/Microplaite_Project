from __future__ import annotations

import csv
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from microplaite_ui.core.controller import AppController
from microplaite_ui.core.state import AppState
from microplaite_ui.esp32.parser import ParsedMessage
from microplaite_ui.services import storage
from microplaite_ui.services.recipe_runner import RecipeRunState
from microplaite_ui.services.recipes import RecipeAction, RecipeDefinition, RecipeStep

EXPECTED_COLUMNS = [
    "timestamp_iso",
    "rpi_monotonic_ms",
    "esp32_uptime_ms",
    "temp_c",
    "temperature_valid",
    "temperature_fault",
    "heater_target_c",
    "heater_mode",
    "heater_output_percent",
    "heater_gpio_on",
    "safety",
    "last_error",
    "error_latched",
    "pump_running",
    "pump_rpm",
    "pump_full_speed",
    "pump_readback_valid",
    "system_state",
    "comm_state",
    "session_active",
    "heartbeat_age_ms",
    "neopixel_enabled",
    "neopixel_brightness",
]


def _logger(tmp_path):
    from microplaite_ui.services.status_csv_logger import StatusCsvLogger

    return StatusCsvLogger(
        tmp_path,
        now=lambda: datetime(2026, 9, 25, 18, 30, 45, tzinfo=UTC),
        monotonic=lambda: 123.456,
    )


class StatusStreamClient:
    port = "TEST"
    requires_active_session = True
    supports_legacy_logging = False

    def __init__(self) -> None:
        self.session_state = "READY"
        self.available: list[ParsedMessage] = []
        self.closed = False

    def read_available(self) -> list[ParsedMessage]:
        messages = self.available
        self.available = []
        return messages

    def close(self) -> None:
        self.closed = True

    def clear_error(self) -> ParsedMessage:
        return ParsedMessage(ok=True, raw="V2 CLEAR_ERROR")

    def status(self) -> ParsedMessage:
        return ParsedMessage(ok=True, raw="V2 STATUS")


def test_start_creates_named_csv_with_expected_header(tmp_path) -> None:
    logger = _logger(tmp_path)

    path = logger.start()
    logger.stop()

    assert path.name == "microplaite_2026-09-25_183045.csv"
    with path.open(newline="", encoding="utf-8") as csv_file:
        assert next(csv.reader(csv_file)) == EXPECTED_COLUMNS


def test_write_status_records_multiple_snapshots_and_blank_none_values(tmp_path) -> None:
    logger = _logger(tmp_path)
    state = AppState()
    state.uptime_ms = 5000
    state.temp_c = 24.75
    state.temperature_valid = True
    state.temperature_fault = 0
    state.heater_target_c = 37.5
    state.heater_mode = "PID"
    state.heater_output_percent = 12.5
    state.heater_gpio_on = True
    state.safety = "OK"
    state.last_error = ""
    state.error_latched = False
    state.pump_running = True
    state.pump_rpm = 3.0
    state.pump_full_speed = False
    state.pump_readback_valid = True
    state.system_state = "RUNNING"
    state.comm_state = "ACTIVE"
    state.session_active = True
    state.heartbeat_age_ms = 120
    state.neopixel_enabled = True
    state.neopixel_brightness = 35

    path = logger.start()
    logger.write_status(state)
    state.temp_c = None
    state.temperature_valid = None
    state.heartbeat_age_ms = None
    logger.write_status(state)
    logger.stop()

    with path.open(newline="", encoding="utf-8") as csv_file:
        rows = list(csv.DictReader(csv_file))
    assert len(rows) == 2
    assert rows[0] == {
        "timestamp_iso": "2026-09-25T18:30:45+00:00",
        "rpi_monotonic_ms": "123456",
        "esp32_uptime_ms": "5000",
        "temp_c": "24.75",
        "temperature_valid": "True",
        "temperature_fault": "0",
        "heater_target_c": "37.5",
        "heater_mode": "PID",
        "heater_output_percent": "12.5",
        "heater_gpio_on": "True",
        "safety": "OK",
        "last_error": "",
        "error_latched": "False",
        "pump_running": "True",
        "pump_rpm": "3.0",
        "pump_full_speed": "False",
        "pump_readback_valid": "True",
        "system_state": "RUNNING",
        "comm_state": "ACTIVE",
        "session_active": "True",
        "heartbeat_age_ms": "120",
        "neopixel_enabled": "True",
        "neopixel_brightness": "35",
    }
    assert rows[1]["temp_c"] == ""
    assert rows[1]["temperature_valid"] == ""
    assert rows[1]["heartbeat_age_ms"] == ""
    assert "nan" not in path.read_text(encoding="utf-8").lower()


def test_start_is_idempotent_and_stop_is_safe(tmp_path) -> None:
    logger = _logger(tmp_path)

    first_path = logger.start()
    second_path = logger.start()
    logger.stop()
    logger.stop()

    assert first_path == second_path
    assert list(tmp_path.glob("*.csv")) == [first_path]
    assert logger.active is False
    assert logger.path == first_path


def test_controller_logs_each_v2_status_without_a_second_poll_loop(tmp_path) -> None:
    logger = _logger(tmp_path)
    client = StatusStreamClient()
    controller = AppController(client, status_logger=logger)
    controller.state.connected = True
    client.available = [
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"uptime_ms": 1000, "temp_c": 24.5, "temperature_valid": True},
        ),
        ParsedMessage(ok=True, raw="V2 PING"),
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"uptime_ms": 1200, "temp_c": 24.6, "temperature_valid": True},
        ),
    ]

    path = controller.start_logging()
    controller.poll_serial()
    controller.stop_logging()

    with path.open(newline="", encoding="utf-8") as csv_file:
        rows = list(csv.DictReader(csv_file))
    assert [row["esp32_uptime_ms"] for row in rows] == ["1000", "1200"]
    assert [row["temp_c"] for row in rows] == ["24.5", "24.6"]


def test_lost_session_flushes_and_stops_active_logging(tmp_path) -> None:
    logger = _logger(tmp_path)
    client = StatusStreamClient()
    controller = AppController(client, status_logger=logger)
    controller.state.connected = True
    client.available = [
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"uptime_ms": 1000, "temp_c": 24.5, "temperature_valid": True},
        )
    ]

    path = controller.start_logging()
    controller.poll_serial()
    client.session_state = "LOST"
    controller.poll_serial()

    assert controller.logging_active is False
    with path.open(newline="", encoding="utf-8") as csv_file:
        assert len(list(csv.DictReader(csv_file))) == 1


def test_shutdown_closes_active_logger_before_client(tmp_path) -> None:
    logger = _logger(tmp_path)
    client = StatusStreamClient()
    controller = AppController(client, status_logger=logger)
    controller.state.connected = True
    controller.start_logging()

    controller.shutdown()

    assert controller.logging_active is False
    assert client.closed is True


def test_logs_button_controls_csv_logging_and_displays_active_file(tmp_path) -> None:
    # PySide6 must be selected before pyqtgraph is imported by MainWindow.
    from PySide6.QtWidgets import QApplication

    from microplaite_ui.ui.main_window import MainWindow

    logger = _logger(tmp_path)
    controller = AppController(StatusStreamClient(), status_logger=logger)
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()

    assert window.logs_button.text() == "START LOGGING"
    assert "Logging OFF" in window.bottom_status.text()

    window.logs_button.click()
    app.processEvents()

    assert controller.logging_active is True
    assert window.logs_button.text() == "STOP LOGGING"
    assert "Recording to microplaite_2026-09-25_183045.csv" in window.bottom_status.text()
    assert f"in {tmp_path}" in window.bottom_status.text()
    assert window.logging_chip.text() == "CSV recording"

    window.logs_button.click()
    app.processEvents()

    assert controller.logging_active is False
    assert window.logs_button.text() == "START LOGGING"
    assert "Logging OFF" in window.bottom_status.text()


def test_logging_falls_back_to_sd_card_without_usb_and_uses_usb_once_inserted(tmp_path, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    from microplaite_ui.services.status_csv_logger import StatusCsvLogger
    from microplaite_ui.ui.main_window import MainWindow

    usb_mount = tmp_path / "USB drive"
    usb_mount.mkdir()
    sd_logs = tmp_path / "sd" / "logs"
    devices = json.dumps({"blockdevices": [
        {"tran": "mmc", "mountpoints": [str(tmp_path)]},
        {"tran": "usb", "mountpoints": [], "children": [{"mountpoints": [str(usb_mount)]}]},
    ]})
    mounts = {tmp_path}
    monkeypatch.setattr(storage, "USB_MOUNT_ROOTS", (tmp_path.parent,))
    monkeypatch.setattr(Path, "is_mount", lambda path: path in mounts)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, devices)
    )

    controller = AppController(StatusStreamClient(), status_logger=StatusCsvLogger(fallback_dir=sd_logs))
    app = QApplication.instance() or QApplication([])
    window = MainWindow(controller)
    window.timer.stop()

    window.logs_button.click()
    app.processEvents()

    path = controller.logging_path
    assert path is not None and path.parent == sd_logs
    assert window.logs_button.text() == "STOP LOGGING"
    # The ESP32 is not connected here: that alarm comes first, the SD card one is counted.
    assert window.alarm_detail.text().endswith("(+1 more)")
    assert "CSV logging on the SD card since " in window.alarm_bar.toolTip()
    assert "No USB key detected" in window.alarm_bar.toolTip()
    assert f"in {sd_logs}" in window.bottom_status.text()
    window.logs_button.click()
    controller.clear_error()

    mounts.add(usb_mount)
    window.logs_button.click()
    app.processEvents()

    path = controller.logging_path
    assert path is not None and path.parent == usb_mount / "Microplaite" / "logs"
    assert f"Recording to {path.name}" in window.bottom_status.text()
    assert f"in {path.parent}" in window.bottom_status.text()
    assert "SD card" not in window.alarm_title.text()
    window.logs_button.click()


def test_usb_write_failure_moves_logging_to_sd_card_until_acknowledged(tmp_path) -> None:
    from microplaite_ui.services.status_csv_logger import StatusCsvLogger

    usb_logs = tmp_path / "usb"
    sd_logs = tmp_path / "sd"
    usb_logs.mkdir()
    logger = StatusCsvLogger(fallback_dir=sd_logs, now=lambda: datetime(2026, 9, 25, 18, 30, 45, tzinfo=UTC))
    logger._start_on_usb = lambda: logger._start_in(usb_logs, usb_logs)
    client = StatusStreamClient()
    controller = AppController(client, status_logger=logger)
    controller.state.connected = True
    status = ParsedMessage(
        ok=True, is_status=True, raw="V2 STATUS",
        fields={"uptime_ms": 1000, "temp_c": 24.5, "temperature_valid": True},
    )
    controller.start_logging()
    assert logger.on_usb is True

    real_write = logger.write_status

    def failing_write(state):
        if logger.on_usb:
            raise OSError("[Errno 5] Input/output error")
        real_write(state)

    logger.write_status = failing_write
    client.available = [status]
    controller.poll_serial()

    assert controller.logging_active is True
    assert logger.on_usb is False
    assert controller.logging_path.parent == sd_logs
    assert controller.alarms[-1].startswith("CSV logging on the SD card since ")
    assert controller.alarms[-1].endswith("USB write failed: [Errno 5] Input/output error")

    controller.clear_error()
    assert not any("SD card" in alarm for alarm in controller.alarms)
    sd_path = controller.logging_path
    controller.stop_logging()
    with sd_path.open(newline="", encoding="utf-8") as csv_file:
        assert [row["esp32_uptime_ms"] for row in csv.DictReader(csv_file)] == ["1000"]


def test_recipe_wait_temperature_coexists_with_existing_status_csv_logging(
    tmp_path,
) -> None:
    logger = _logger(tmp_path)
    client = StatusStreamClient()
    controller = AppController(client, status_logger=logger)
    controller.state.connected = True
    controller.state.session_state = "READY"
    controller.state.system_state = "READY"
    controller.state.comm_state = "ACTIVE"
    controller.state.safety = "OK"
    controller.state.error_latched = False
    recipe = RecipeDefinition(
        "Logged wait",
        (
            RecipeStep(
                RecipeAction.WAIT_TEMPERATURE,
                target_c=44.3,
                tolerance_c=0.3,
                timeout_s=2.0,
            ),
        ),
        Path("logged-wait.json"),
    )

    path = controller.start_logging()
    controller.start_recipe(recipe)
    deadline = time.monotonic() + 0.2
    while controller.recipe_progress.current_step != "WAIT_TEMPERATURE":
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not enter WAIT_TEMPERATURE")
        time.sleep(0.005)
    client.available = [
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"uptime_ms": 1000, "temp_c": 40.0, "temperature_valid": True},
        ),
        ParsedMessage(
            ok=True,
            is_status=True,
            raw="V2 STATUS",
            fields={"uptime_ms": 1200, "temp_c": 44.2, "temperature_valid": True},
        ),
    ]

    controller.poll_serial()
    deadline = time.monotonic() + 0.5
    while controller.recipe_progress.state is RecipeRunState.RUNNING:
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not complete")
        time.sleep(0.005)

    assert controller.recipe_progress.state is RecipeRunState.COMPLETED
    assert controller.logging_active is True
    controller.stop_logging()
    with path.open(newline="", encoding="utf-8") as csv_file:
        rows = list(csv.DictReader(csv_file))
    assert [row["esp32_uptime_ms"] for row in rows] == ["1000", "1200"]


def _state(uptime_ms: int) -> AppState:
    state = AppState()
    state.uptime_ms = uptime_ms
    return state


class _BrokenFile:
    def __init__(self, real) -> None:
        self.real = real

    def write(self, text: str) -> int:
        raise OSError("USB write failed")

    def flush(self) -> None:
        self.real.flush()

    def close(self) -> None:
        self.real.close()


def test_write_failure_in_writer_thread_is_raised_on_the_next_status(tmp_path, monkeypatch) -> None:
    import threading

    from microplaite_ui.services import status_csv_logger as module

    logger = _logger(tmp_path)
    started = threading.Event()
    original_write_rows = module.StatusCsvLogger._write_rows

    def broken_write_rows(self, csv_file, writer, rows):
        started.set()
        broken = _BrokenFile(csv_file)
        original_write_rows(self, broken, csv.DictWriter(broken, fieldnames=EXPECTED_COLUMNS), rows)

    monkeypatch.setattr(module.StatusCsvLogger, "_write_rows", broken_write_rows)
    logger.start()
    assert started.wait(2)
    logger.write_status(_state(1))
    deadline = time.monotonic() + 2
    while logger._thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)

    with pytest.raises(OSError, match="USB write failed"):
        logger.write_status(_state(2))
    logger.stop()
    assert logger.active is False


def test_stalled_storage_never_blocks_the_caller(tmp_path, monkeypatch) -> None:
    import threading

    from microplaite_ui.services import status_csv_logger as module

    monkeypatch.setattr(module, "WRITE_QUEUE_ROWS", 2)
    monkeypatch.setattr(module, "STOP_JOIN_TIMEOUT_S", 0.1)
    release = threading.Event()
    original_write_rows = module.StatusCsvLogger._write_rows

    def stalled_write_rows(self, csv_file, writer, rows):
        release.wait(5)
        original_write_rows(self, csv_file, writer, rows)

    monkeypatch.setattr(module.StatusCsvLogger, "_write_rows", stalled_write_rows)
    logger = _logger(tmp_path)
    path = logger.start()

    started = time.monotonic()
    logger.write_status(_state(1))
    logger.write_status(_state(2))
    with pytest.raises(OSError, match="CSV writes stalled"):
        logger.write_status(_state(3))
    logger.stop()

    assert time.monotonic() - started < 0.5
    release.set()
    assert path.exists()
