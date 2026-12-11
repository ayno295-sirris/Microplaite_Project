import json
import math
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt
from PySide6.QtGui import (
    QEventPoint,
    QFontInfo,
    QImage,
    QInputDevice,
    QMouseEvent,
    QPointingDevice,
    QTouchEvent,
)
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton

from microplaite_ui.config import DEFAULT_TARGET_C, SCREEN_HEIGHT, SCREEN_WIDTH
from microplaite_ui.core.controller import AppController
from microplaite_ui.core.state import (
    TEMP_HISTORY_MAXLEN,
    TREND_PERIOD_S,
    AppState,
    derive_system_status,
)
from microplaite_ui.esp32.client import Esp32ClientError
from microplaite_ui.esp32.fake_client import FakeEsp32Client
from microplaite_ui.esp32.parser import ParsedMessage, parse_line
from microplaite_ui.services import camera_worker, timelapse as timelapse_module
from microplaite_ui.services.recipe_runner import RecipeRunState
from microplaite_ui.services.recipes import (
    RecipeAction,
    RecipeDefinition,
    RecipeStep,
    RecipeStore,
)
from microplaite_ui.services.status_csv_logger import StatusCsvLogger
from microplaite_ui.ui import main_window as main_window_module
from microplaite_ui.ui.main_window import MainWindow


def test_maintenance_title_short_click_does_nothing() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")
    title._hold_timer.setInterval(25)
    title.show()
    emissions: list[bool] = []
    title.maintenance_requested.connect(lambda: emissions.append(True))

    _send_mouse_event(title, QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
    _send_mouse_event(title, QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)
    _process_events_for(app, 0.04)

    assert emissions == []


def test_maintenance_title_long_press_emits_once() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")
    title._hold_timer.setInterval(25)
    title.show()
    emissions: list[bool] = []
    title.maintenance_requested.connect(lambda: emissions.append(True))

    _send_mouse_event(title, QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
    _process_events_for(app, 0.04)
    _send_mouse_event(title, QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)

    assert emissions == [True]


def test_maintenance_title_touch_long_press_emits_once() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")
    title._hold_timer.setInterval(25)
    title.resize(300, 60)
    title.show()
    emissions: list[bool] = []
    title.maintenance_requested.connect(lambda: emissions.append(True))

    _send_touch_event(
        title,
        QEvent.Type.TouchBegin,
        QEventPoint.State.Pressed,
        QPointF(20.0, 20.0),
    )
    _process_events_for(app, 0.04)
    _send_touch_event(
        title,
        QEvent.Type.TouchEnd,
        QEventPoint.State.Released,
        QPointF(20.0, 20.0),
    )

    assert emissions == [True]


def test_maintenance_title_opts_in_to_touch_events() -> None:
    QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")

    assert title.testAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents) is True


def test_maintenance_title_touch_short_tap_does_nothing() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")
    title._hold_timer.setInterval(25)
    title.resize(300, 60)
    title.show()
    emissions: list[bool] = []
    title.maintenance_requested.connect(lambda: emissions.append(True))

    _send_touch_event(
        title,
        QEvent.Type.TouchBegin,
        QEventPoint.State.Pressed,
        QPointF(20.0, 20.0),
    )
    _send_touch_event(
        title,
        QEvent.Type.TouchEnd,
        QEventPoint.State.Released,
        QPointF(20.0, 20.0),
    )
    _process_events_for(app, 0.04)

    assert emissions == []


def test_maintenance_title_touch_leaving_area_cancels_hold() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")
    title._hold_timer.setInterval(25)
    title.resize(300, 60)
    title.show()
    emissions: list[bool] = []
    title.maintenance_requested.connect(lambda: emissions.append(True))

    _send_touch_event(
        title,
        QEvent.Type.TouchBegin,
        QEventPoint.State.Pressed,
        QPointF(20.0, 20.0),
    )
    _send_touch_event(
        title,
        QEvent.Type.TouchUpdate,
        QEventPoint.State.Updated,
        QPointF(320.0, 20.0),
    )
    _process_events_for(app, 0.04)

    assert emissions == []


def test_maintenance_title_touch_release_allows_another_long_press() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    title = main_window_module.MaintenanceTitleLabel("Microplaite Control")
    title._hold_timer.setInterval(25)
    title.resize(300, 60)
    title.show()
    emissions: list[bool] = []
    title.maintenance_requested.connect(lambda: emissions.append(True))

    for _ in range(2):
        _send_touch_event(
            title,
            QEvent.Type.TouchBegin,
            QEventPoint.State.Pressed,
            QPointF(20.0, 20.0),
        )
        _process_events_for(app, 0.04)
        _send_touch_event(
            title,
            QEvent.Type.TouchEnd,
            QEventPoint.State.Released,
            QPointF(20.0, 20.0),
        )

    assert emissions == [True, True]


def test_main_title_long_press_opens_maintenance_dialog() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show()
    window.maintenance_title_label._hold_timer.setInterval(25)

    _send_mouse_event(
        window.maintenance_title_label,
        QEvent.Type.MouseButtonPress,
        Qt.MouseButton.LeftButton,
    )
    _process_events_for(app, 0.04)
    _send_mouse_event(
        window.maintenance_title_label,
        QEvent.Type.MouseButtonRelease,
        Qt.MouseButton.NoButton,
    )

    assert window._maintenance_dialog is not None
    assert window._maintenance_dialog.isVisible() is True
    assert window._maintenance_dialog.windowTitle() == "Maintenance"
    window._maintenance_dialog.reject()
    window.close()


def test_maintenance_display_button_toggles_fullscreen_and_windowed() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.showFullScreen()
    app.processEvents()

    window._show_maintenance_dialog()
    assert window.maintenance_display_button.text() == "EXIT FULLSCREEN"
    window.maintenance_display_button.click()
    app.processEvents()

    assert window.isFullScreen() is False
    assert window._maintenance_dialog is None

    window._show_maintenance_dialog()
    assert window.maintenance_display_button.text() == "ENTER FULLSCREEN"
    window.maintenance_display_button.click()
    app.processEvents()

    assert window.isFullScreen() is True
    assert window._maintenance_dialog is None
    window.close()


def test_maintenance_cancel_closes_only_dialog() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show()
    app.processEvents()

    window._show_maintenance_dialog()
    dialog = window._maintenance_dialog
    window.maintenance_cancel_button.click()
    app.processEvents()

    assert dialog is not None
    assert dialog.isVisible() is False
    assert window.isVisible() is True
    window.close()


def test_maintenance_quit_ready_stops_recipe_hardware_logging_and_client(
    tmp_path: Path,
) -> None:
    logger = StatusCsvLogger(tmp_path)
    controller, client = ready_recipe_controller(status_logger=logger)
    controller.start_logging()
    controller.start_recipe(
        RecipeDefinition(
            name="Quit test",
            steps=(RecipeStep(RecipeAction.WAIT, seconds=30.0),),
            source=Path("quit-test.json"),
        )
    )
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path / "recipes"))
    window.timer.stop()
    window.show()
    app.processEvents()
    client.commands.clear()

    window._show_maintenance_dialog()
    window.maintenance_quit_button.click()
    app.processEvents()

    assert controller.recipe_progress.state is RecipeRunState.STOPPED
    assert controller.logging_active is False
    assert client.commands.index("STOP") < client.commands.index("CLOSE")
    assert window.isVisible() is False
    assert window.timer.isActive() is False


def test_maintenance_quit_lost_closes_despite_transport_errors(tmp_path: Path) -> None:
    client = LostClosingClient()
    controller = AppController(client, status_logger=StatusCsvLogger(tmp_path))
    controller.state.connected = False
    controller.state.session_state = "LOST"
    controller.state.comm_state = "LOST"
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path / "recipes"))
    window.timer.stop()
    window.show()
    app.processEvents()

    window._show_maintenance_dialog()
    window.maintenance_quit_button.click()
    app.processEvents()

    assert "STOP" not in client.commands
    assert "CLOSE_ATTEMPT" in client.commands
    assert window.isVisible() is False
    assert window.timer.isActive() is False


def _send_mouse_event(
    widget: QLabel,
    event_type: QEvent.Type,
    buttons: Qt.MouseButton,
) -> None:
    event = QMouseEvent(
        event_type,
        QPointF(1.0, 1.0),
        QPointF(1.0, 1.0),
        QPointF(1.0, 1.0),
        Qt.MouseButton.LeftButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, event)


def _send_touch_event(
    widget: QLabel,
    event_type: QEvent.Type,
    state: QEventPoint.State,
    position: QPointF,
) -> None:
    device = QPointingDevice(
        "test touchscreen",
        1,
        QInputDevice.DeviceType.TouchScreen,
        QPointingDevice.PointerType.Finger,
        QInputDevice.Capability.Position,
        1,
        0,
    )
    global_position = QPointF(widget.mapToGlobal(position.toPoint()))
    point = QEventPoint(
        0,
        state,
        position,
        global_position,
    )
    event = QTouchEvent(
        event_type,
        device,
        Qt.KeyboardModifier.NoModifier,
        [point],
    )
    QApplication.sendEvent(widget, event)


def _process_events_for(app: QApplication, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)


class RecordingClient:
    port = "TEST"

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.available: list[ParsedMessage] = []
        self.mode = "IDLE"

    def status(self) -> ParsedMessage:
        self.commands.append("STATUS")
        return ParsedMessage(ok=True, raw="OK STATUS", fields={"mode": self.mode, "last_error": "NONE"})

    def read_temp(self) -> ParsedMessage:
        self.commands.append("READ_TEMP")
        return ParsedMessage(ok=True)

    def clear_error(self) -> ParsedMessage:
        self.commands.append("CLEAR_ERROR")
        return ParsedMessage(ok=True, fields={"last_error": ""})

    def set_target(self, temp_c: float) -> ParsedMessage:
        self.commands.append(f"SET_TARGET {temp_c:.2f}")
        return ParsedMessage(ok=True, fields={"target_c": temp_c})

    def set_pid(self, kp: float, ki: float, kd: float) -> ParsedMessage:
        self.commands.append(f"SET_PID {kp:g} {ki:g} {kd:g}")
        return ParsedMessage(ok=True)

    def set_pid_limit(self, percent: float) -> ParsedMessage:
        self.commands.append(f"SET_PID_LIMIT {percent:g}")
        return ParsedMessage(ok=True)

    def pid_on(self) -> ParsedMessage:
        self.commands.append("PID_ON")
        self.mode = "PID"
        return ParsedMessage(ok=True, fields={"mode": "PID"})

    def pid_off(self) -> ParsedMessage:
        self.commands.append("PID_OFF")
        self.mode = "IDLE"
        return ParsedMessage(ok=True, fields={"mode": "IDLE"})

    def stop(self) -> ParsedMessage:
        self.commands.append("STOP")
        self.mode = "IDLE"
        return ParsedMessage(
            ok=True,
            fields={
                "mode": "IDLE",
                "heater_output_percent": 0.0,
                "pump_running": False,
                "pump_rpm": 0.0,
                "pump_full_speed": False,
            },
        )

    def pump_start(self, rpm: float) -> ParsedMessage:
        self.commands.append(f"PUMP_START {rpm:.1f}")
        return ParsedMessage(
            ok=True,
            fields={"pump_running": True, "pump_rpm": rpm, "pump_full_speed": False},
        )

    def pump_stop(self) -> ParsedMessage:
        self.commands.append("PUMP_STOP")
        return ParsedMessage(
            ok=True,
            fields={"pump_running": False, "pump_rpm": 0.0, "pump_full_speed": False},
        )

    def pump_set_rpm(self, rpm: float) -> ParsedMessage:
        self.commands.append(f"PUMP_SET_RPM {rpm:.1f}")
        return ParsedMessage(ok=True, fields={"pump_running": True, "pump_rpm": rpm})

    def pump_prime(self) -> ParsedMessage:
        self.commands.append("PUMP_PRIME")
        return ParsedMessage(
            ok=True,
            fields={"pump_running": True, "pump_rpm": 100.0, "pump_full_speed": True},
        )

    def pump_status(self) -> ParsedMessage:
        self.commands.append("PUMP_STATUS")
        return ParsedMessage(ok=True, fields={"pump_readback": True})

    def neopixel_on(self) -> ParsedMessage:
        self.commands.append("NEOPIXEL_ON")
        return ParsedMessage(ok=True, fields={"neopixel_enabled": True})

    def neopixel_off(self) -> ParsedMessage:
        self.commands.append("NEOPIXEL_OFF")
        return ParsedMessage(ok=True, fields={"neopixel_enabled": False})

    def neopixel_brightness(self, percent: int) -> ParsedMessage:
        self.commands.append(f"NEOPIXEL_BRIGHTNESS {percent}")
        return ParsedMessage(ok=True, fields={"neopixel_brightness_percent": percent})

    def log_on(self, period_ms: int) -> ParsedMessage:
        self.commands.append(f"LOG_ON {period_ms}")
        return ParsedMessage(ok=True)

    def log_off(self) -> ParsedMessage:
        self.commands.append("LOG_OFF")
        return ParsedMessage(ok=True)

    def read_available(self) -> list[ParsedMessage]:
        messages = self.available
        self.available = []
        return messages

    def close(self) -> None:
        self.commands.append("CLOSE")


class ReadyRecipeClient(RecordingClient):
    requires_active_session = True
    supports_legacy_logging = False
    session_state = "READY"


class LostClosingClient(ReadyRecipeClient):
    session_state = "LOST"

    def stop(self) -> ParsedMessage:
        raise AssertionError("STOP must not be attempted while LOST")

    def neopixel_off(self) -> ParsedMessage:
        raise Esp32ClientError("transport lost")

    def close(self) -> None:
        self.commands.append("CLOSE_ATTEMPT")
        raise Esp32ClientError("transport already closed")


def ready_recipe_controller(
    *,
    status_logger: StatusCsvLogger | None = None,
) -> tuple[AppController, ReadyRecipeClient]:
    client = ReadyRecipeClient()
    controller = AppController(client, status_logger=status_logger)
    controller.state.connected = True
    controller.state.session_state = "READY"
    controller.state.system_state = "READY"
    controller.state.comm_state = "ACTIVE"
    controller.state.safety = "OK"
    controller.state.error_latched = False
    return controller, client


def write_recipe(path: Path, steps: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"name": "UI recipe", "steps": steps}),
        encoding="utf-8",
    )


def wait_for_recipe(controller: AppController, state: RecipeRunState) -> None:
    deadline = time.monotonic() + 1.0
    while controller.recipe_progress.state is not state:
        if time.monotonic() >= deadline:
            raise AssertionError(f"recipe did not reach {state.value}")
        time.sleep(0.005)


def test_controller_starts_pid_with_fake_client() -> None:
    controller = AppController(FakeEsp32Client())

    controller.start_pid()

    assert controller.state.connected is True
    assert controller.state.mode == "PID"
    assert controller.state.target_c == DEFAULT_TARGET_C


def test_controller_stop_is_always_available() -> None:
    controller = AppController(FakeEsp32Client())
    controller.start_pid()

    controller.stop()

    assert controller.state.mode == "IDLE"
    assert controller.state.heater_output_percent == 0.0


def test_controller_updates_state_from_log_line() -> None:
    client = RecordingClient()
    controller = AppController(client)
    controller.state.connected = True
    client.available.append(parse_line("LOG TEMP 25.10C SENSOR_VALID 1 FAULT 0 MODE PID HEATER_OUTPUT 9.0%"))

    controller.poll_serial()

    assert controller.state.temp_c == 25.10
    assert controller.state.sensor_valid is True
    assert controller.state.fault is False
    assert controller.state.mode == "PID"
    assert controller.state.heater_output_percent == 9.0


def test_controller_updates_state_from_csv_log_line() -> None:
    client = RecordingClient()
    controller = AppController(client)
    controller.state.connected = True
    client.available.append(parse_line("LOG,799678,34.70,37.50,15.0,ON,PID,1,0"))

    controller.poll_serial()

    assert controller.state.time_ms == 799678
    assert controller.state.temp_c == 34.70
    assert controller.state.target_c == 37.50
    assert controller.state.heater_output_percent == 15.0
    assert controller.state.gpio14 == "ON"
    assert controller.state.mode == "PID"
    assert controller.state.sensor_valid is True
    assert controller.state.fault is False


def test_derive_system_status_values() -> None:
    disconnected = AppState(connected=False)
    idle = AppState(connected=True)
    running = AppState(connected=True)
    running.mode = "PID"
    heater_running = AppState(connected=True)
    heater_running.heater_output_percent = 1.0
    error = AppState(connected=True)
    error.last_error = "SENSOR"

    assert derive_system_status(disconnected) == "DISCONNECTED"
    assert derive_system_status(idle) == "IDLE"
    assert derive_system_status(running) == "RUNNING"
    assert derive_system_status(heater_running) == "RUNNING"
    assert derive_system_status(error) == "ERROR"


def test_neopixel_controls_send_esp32_commands() -> None:
    client = RecordingClient()
    controller = AppController(client)

    controller.set_neopixel_enabled(True)
    controller.set_neopixel_brightness(80)
    controller.set_neopixel_enabled(False)

    assert controller.state.neopixel.enabled is False
    assert controller.state.neopixel.brightness_percent == 80
    assert client.commands == ["NEOPIXEL_ON", "NEOPIXEL_BRIGHTNESS 80", "NEOPIXEL_OFF"]


def test_pump_controls_send_esp32_commands() -> None:
    client = RecordingClient()
    controller = AppController(client)

    controller.set_pump_target_rpm(80)
    controller.start_pump()
    controller.set_pump_target_rpm(60)
    controller.prime_pump()
    controller.stop_pump()

    assert controller.state.pump.running is False
    assert controller.state.pump.target_rpm == 60
    assert controller.state.pump.actual_rpm == 0
    assert client.commands == [
        "PUMP_START 80.0",
        "PUMP_STATUS",
        "PUMP_SET_RPM 60.0",
        "PUMP_STATUS",
        "PUMP_PRIME",
        "PUMP_STATUS",
        "PUMP_STOP",
        "PUMP_STATUS",
    ]


def test_pump_target_accepts_decimal_rpm() -> None:
    client = RecordingClient()
    controller = AppController(client)

    controller.set_pump_target_rpm(9.9)
    controller.start_pump()
    controller.set_pump_target_rpm(9.8)

    assert controller.state.pump.target_rpm == 9.8
    assert controller.state.pump.actual_rpm == 9.8
    assert client.commands == [
        "PUMP_START 9.9",
        "PUMP_STATUS",
        "PUMP_SET_RPM 9.8",
        "PUMP_STATUS",
    ]


def test_start_pump_updates_state_from_serial_response() -> None:
    client = RecordingClient()
    controller = AppController(client)

    controller.set_pump_target_rpm(80)
    controller.start_pump()

    assert controller.state.pump.running is True
    assert controller.state.pump.target_rpm == 80
    assert controller.state.pump.actual_rpm == 80
    assert controller.state.pump.readback is True
    assert client.commands == ["PUMP_START 80.0", "PUMP_STATUS"]


def test_stop_pump_sends_serial_command() -> None:
    client = RecordingClient()
    controller = AppController(client)
    controller.set_pump_target_rpm(70)
    controller.start_pump()

    controller.stop_pump()

    assert controller.state.pump.running is False
    assert controller.state.pump.actual_rpm == 0
    assert client.commands == ["PUMP_START 70.0", "PUMP_STATUS", "PUMP_STOP", "PUMP_STATUS"]


def test_start_pid_sends_expected_sequence() -> None:
    client = RecordingClient()
    controller = AppController(client)
    controller.state.target_c = 37.5

    controller.start_pid()

    assert client.commands == [
        "CLEAR_ERROR",
        "SET_TARGET 37.50",
        "SET_PID 8 0.03 20",
        "SET_PID_LIMIT 15",
        "PID_ON",
        "STATUS",
    ]


def test_stop_sends_stop_immediately() -> None:
    client = RecordingClient()
    controller = AppController(client)

    controller.stop()

    assert client.commands == ["STOP"]
    assert controller.state.pump.running is False


def test_state_history_receives_log_point_and_caps_to_1500() -> None:
    client = RecordingClient()
    controller = AppController(client)
    controller.state.connected = True

    for i in range(1600):
        client.available.append(parse_line(f"LOG,{i * 200},{30.0 + (i % 5):.2f},37.50,0.0,OFF,IDLE,1,0"))
        controller.poll_serial()

    assert len(controller.state.temp_history) == TEMP_HISTORY_MAXLEN
    assert controller.state.temp_history[-1][1] == 34.0


def test_layout_constants_fit_1280x720(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client(), status_logger=StatusCsvLogger(tmp_path))
    window = MainWindow(controller)
    window.timer.stop()
    window.show()
    app.processEvents()

    assert window.width() == SCREEN_WIDTH
    assert window.height() == SCREEN_HEIGHT
    assert window.log_view.height() <= 80
    assert window.log_view.isVisible() is False
    assert window.stop_button.height() >= 50
    assert window.start_button.isVisible()
    assert window.start_button.width() == 200
    assert window.start_button.sizeHint().width() <= window.start_button.width()
    window.start_button.setText("STOP PID")
    assert window.start_button.sizeHint().width() <= window.start_button.width()
    window.start_button.setText("START")
    window.home_temp_value.setText("88.88 °C")
    assert window.home_temp_value.sizeHint().width() <= window.home_temp_value.width()
    assert window.home_setpoint.sizeHint().width() <= window.home_setpoint.width()
    assert window.home_setpoint.sizeHint().height() <= window.home_setpoint.height()
    assert window.home_heater.sizeHint().height() <= window.home_heater.height()
    assert window.home_heater.y() > window.home_setpoint.geometry().bottom()
    assert not hasattr(window, "home_system_status")
    temperature_cards = [card for card in window.home_page.findChildren(QFrame) if card.objectName() == "temperatureCard"]
    camera_cards = [card for card in window.home_page.findChildren(QFrame) if card.objectName() == "cameraCard"]
    pump_cards = [card for card in window.home_page.findChildren(QFrame) if card.objectName() == "pumpCard"]
    timelapse_cards = [card for card in window.home_page.findChildren(QFrame) if card.objectName() == "timelapseCard"]
    logging_cards = [card for card in window.home_page.findChildren(QFrame) if card.objectName() == "loggingCard"]
    assert camera_cards[0].width() >= 500
    assert camera_cards[0].height() >= 300
    assert abs(camera_cards[0].y() - temperature_cards[0].y()) <= 2
    assert camera_cards[0].x() > temperature_cards[0].geometry().right()
    for card in (pump_cards[0], timelapse_cards[0], logging_cards[0]):
        assert card.y() > camera_cards[0].geometry().bottom()
        assert card.geometry().bottom() <= window.home_page.height()
    assert pump_cards[0].geometry().right() < timelapse_cards[0].x()
    assert timelapse_cards[0].geometry().right() < logging_cards[0].x()
    assert window.home_camera_preview.size().width() == 336
    assert window.home_camera_preview.size().height() == 252
    window._camera_mode = "live"
    window.timelapse_service._set_snapshot(live_running=True)
    window._camera_image = QImage(320, 240, QImage.Format.Format_RGB32)
    window._camera_image.fill(0x216EE5)
    window._paint_camera_image()
    preview_pixmap = window.home_camera_preview.pixmap()
    assert preview_pixmap.width() <= window.home_camera_preview.width()
    assert preview_pixmap.height() <= window.home_camera_preview.height()
    preview_ratio = preview_pixmap.width() / preview_pixmap.height()
    assert abs(preview_ratio - (4 / 3)) <= 0.02
    assert not [card for card in window.home_page.findChildren(QFrame) if card.objectName() == "thermalCard"]
    assert window.stop_button.isVisible()
    # STOP stays in the top bar above every page; CLEAR ERROR only shows with an alarm.
    assert window.stop_button.mapTo(window, window.stop_button.rect().topLeft()).y() < 64
    assert window.clear_button.isVisible() is False
    assert window.logs_button.isVisible()
    assert not hasattr(window, "refresh_button")
    assert window.log_view.geometry().bottom() <= window.home_page.height()
    assert window.logs_button.text() == "START LOGGING"
    window.logs_button.click()
    app.processEvents()
    assert controller.logging_active is True
    assert window.log_view.isVisible() is False
    assert window.logs_button.text() == "STOP LOGGING"
    assert window.log_view.geometry().bottom() <= window.home_page.height()
    window.logs_button.click()
    app.processEvents()
    assert controller.logging_active is False
    assert window.logs_button.text() == "START LOGGING"
    assert window.log_view.isVisible() is False

    for button, pages in window._nav_buttons:
        button.click()
        app.processEvents()
        assert window.pages.currentIndex() == pages[0]
        assert button.objectName() == "navButtonActive"
        assert window.stop_button.isVisible()
    assert window.log_view.isVisible() is False


def test_recipes_page_discovers_files_and_reports_invalid_selection(tmp_path: Path) -> None:
    good = tmp_path / "a-good.json"
    good.write_text(
        '{"name":"Good recipe","steps":[{"action":"WAIT","seconds":1}]}',
        encoding="utf-8",
    )
    (tmp_path / "z-bad.json").write_text("{", encoding="utf-8")
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(
        AppController(FakeEsp32Client()),
        recipe_store=RecipeStore(tmp_path),
    )
    window.timer.stop()
    window.show()
    app.processEvents()

    assert window.recipes_button.isVisible()
    assert window.recipes_button.geometry().right() <= window.home_page.width()
    assert window.stop_button.isVisible()
    assert window.logs_button.isVisible()
    assert window.recipe_combo.count() == 3
    assert [window.recipe_combo.itemText(index) for index in range(3)] == [
        "a-good.json",
        "test_simple.json",
        "z-bad.json",
    ]

    window.recipes_button.click()
    app.processEvents()
    assert window.pages.currentIndex() == window.PAGE_RECIPES

    window.recipe_combo.setCurrentText("a-good.json")
    app.processEvents()
    assert window.recipe_name_label.text() == "Good recipe"

    window.recipe_combo.setCurrentText("z-bad.json")
    app.processEvents()
    assert window.recipe_state_label.text() == "Error"
    assert window.recipe_start_button.isEnabled() is False


def test_recipes_designer_page_preserves_navigation_and_global_stop(tmp_path: Path) -> None:
    client = RecordingClient()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(
        AppController(client),
        recipe_store=RecipeStore(tmp_path),
    )
    window.timer.stop()
    window.show()
    app.processEvents()

    back_button = window.recipes_page.findChild(QPushButton, "recipes_back_button")
    reconnect_button = window.recipes_page.findChild(
        QPushButton,
        "recipes_reconnect_button",
    )
    stop_button = window.recipes_page.findChild(
        QPushButton,
        "recipes_global_stop_button",
    )

    assert back_button is not None
    assert reconnect_button is not None
    assert stop_button is not None

    window.show_recipes_page()
    back_button.click()
    assert window.pages.currentIndex() == window.PAGE_HOME

    client.commands.clear()
    stop_button.click()
    assert "STOP" in client.commands


def test_recipe_preview_shows_selected_steps_in_order_without_running(tmp_path: Path) -> None:
    write_recipe(
        tmp_path / "recipe_1.json",
        [
            {"action": "SET_TEMPERATURE", "target_c": 44.25},
            {"action": "HEATER_PID_ON"},
            {"action": "WAIT_TEMPERATURE", "target_c": 44.25, "tolerance_c": 0.3, "timeout_s": 60},
            {"action": "PUMP_PRIME"},
            {"action": "PUMP_START", "rpm": -3.5},
            {"action": "PUMP_SET_RPM", "rpm": 4},
            {"action": "NEOPIXEL", "enabled": False, "brightness": 80},
            {"action": "WAIT", "seconds": 2.5},
            {"action": "PUMP_STOP"},
            {"action": "HEATER_OFF"},
        ],
    )
    (tmp_path / "z-invalid.json").write_text("{", encoding="utf-8")
    controller, client = ready_recipe_controller()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path))
    window.timer.stop()
    window.show_recipes_page()
    window.show()
    app.processEvents()
    client.commands.clear()

    assert window.recipe_preview.isVisible()
    assert window.recipe_preview.isReadOnly()
    assert window.recipe_preview.toPlainText().splitlines() == [
        "1. Set temperature to 44.25 °C",
        "2. Start PID heating",
        "3. Wait for 44.25 °C (±0.3 °C, max 60 s)",
        "4. Prime pump",
        "5. Start pump at 3.5 rpm (CCW)",
        "6. Set pump speed to 4 rpm (CW)",
        "7. NeoPixel off · brightness 80%",
        "8. Wait 2.5 s",
        "9. Stop pump",
        "10. Stop heating",
    ]

    window.recipe_combo.setCurrentText("test_simple.json")
    assert window.recipe_preview.toPlainText().startswith("1. Set temperature to 44.3 °C\n")

    window.recipe_combo.setCurrentText("z-invalid.json")
    window._render()
    assert window.recipe_preview.toPlainText() == ""
    assert window.recipe_state_label.text() == "Error"
    assert client.commands == []


def test_recipe_start_renders_progress_and_disables_manual_activation(
    tmp_path: Path,
) -> None:
    write_recipe(
        tmp_path / "a-running.json",
        [
            {"action": "WAIT", "seconds": 30},
            {"action": "HEATER_OFF"},
        ],
    )
    controller, client = ready_recipe_controller()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path))
    window.timer.stop()
    window.show()
    app.processEvents()
    client.commands.clear()

    window.recipe_start_button.click()
    deadline = time.monotonic() + 0.2
    while controller.recipe_progress.step_number != 1:
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not start first step")
        time.sleep(0.005)
    window._render()
    app.processEvents()

    assert window.recipe_state_label.text() == "Running"
    assert window.recipe_progress_label.text() == "step 1 / 2"
    assert window.recipe_step_label.text() == "WAIT"
    highlighted = window.recipe_preview.extraSelections()
    assert len(highlighted) == 1
    assert highlighted[0].cursor.block().blockNumber() == 0
    assert window.recipe_start_button.isEnabled() is False
    for control in (
        window.start_button,
        window.temperature_start_button,
        window.pump_start_button,
        window.pump_prime_button,
        window.test_neopixel_on_button,
        window.test_brightness_spin,
    ):
        assert control.isEnabled() is False
    global_stops = [
        button
        for button in window.findChildren(QPushButton)
        if button.text() == "STOP"
    ]
    assert global_stops
    assert all(button.isEnabled() for button in global_stops)

    controller.cancel_recipe()


def test_stop_recipe_skips_remaining_steps_and_renders_stopped(tmp_path: Path) -> None:
    write_recipe(
        tmp_path / "a-stop.json",
        [
            {"action": "WAIT", "seconds": 30},
            {"action": "HEATER_OFF"},
        ],
    )
    controller, client = ready_recipe_controller()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path))
    window.timer.stop()
    client.commands.clear()
    window.recipe_start_button.click()
    deadline = time.monotonic() + 0.2
    while controller.recipe_progress.step_number != 1:
        if time.monotonic() >= deadline:
            raise AssertionError("recipe did not start first step")
        time.sleep(0.005)

    window.recipe_stop_button.click()
    wait_for_recipe(controller, RecipeRunState.STOPPED)
    deadline = time.monotonic() + 0.2
    while "STOP" not in client.commands and time.monotonic() < deadline:
        time.sleep(0.005)
    window._render()

    assert window.recipe_state_label.text() == "Stopped"
    assert "STOP" in client.commands
    assert "PID_OFF" not in client.commands


def test_recipe_completion_timeout_and_terminal_errors_render(tmp_path: Path) -> None:
    write_recipe(tmp_path / "a-complete.json", [{"action": "WAIT", "seconds": 0}])
    controller, _ = ready_recipe_controller()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path))
    window.timer.stop()

    window.recipe_start_button.click()
    wait_for_recipe(controller, RecipeRunState.COMPLETED)
    window._render()
    assert window.recipe_state_label.text() == "Completed"
    assert window.recipe_progress_label.text() == "step 1 / 1"

    write_recipe(
        tmp_path / "a-timeout.json",
        [
            {
                "action": "WAIT_TEMPERATURE",
                "target_c": 44.3,
                "tolerance_c": 0.3,
                "timeout_s": 0.02,
            }
        ],
    )
    window.recipe_combo.insertItem(0, "a-timeout.json", tmp_path / "a-timeout.json")
    window.recipe_combo.setCurrentIndex(0)
    window.recipe_start_button.click()
    wait_for_recipe(controller, RecipeRunState.ERROR)
    window._render()

    assert window.recipe_state_label.text() == "Error"
    assert "temperature timeout" in window.recipe_error_label.text()

    window.recipe_combo.setCurrentText("test_simple.json")
    window._render()

    assert window.recipe_name_label.text() == "Test simple"
    assert window.recipe_progress_label.text() == "step 0 / 0"
    assert window.recipe_error_label.text() == ""


def test_fault_and_lost_errors_stay_terminal_after_ready_render(tmp_path: Path) -> None:
    write_recipe(tmp_path / "a-wait.json", [{"action": "WAIT", "seconds": 30}])
    controller, _ = ready_recipe_controller()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path))
    window.timer.stop()

    for reason in ("ESP32 FAULT", "Connection LOST"):
        window.recipe_start_button.click()
        deadline = time.monotonic() + 0.2
        while controller.recipe_progress.step_number != 1:
            if time.monotonic() >= deadline:
                raise AssertionError("recipe did not start")
            time.sleep(0.005)
        controller._recipe_runner.fail(reason, request_stop=False)
        wait_for_recipe(controller, RecipeRunState.ERROR)
        controller.state.connected = True
        controller.state.session_state = "READY"
        controller.state.system_state = "READY"
        controller.state.comm_state = "ACTIVE"
        window._render()

        assert window.recipe_state_label.text() == "Error"
        assert window.recipe_error_label.text() == reason
        assert controller.recipe_progress.state is RecipeRunState.ERROR


def test_recipe_does_not_change_existing_logging_lifecycle(tmp_path: Path) -> None:
    recipe_dir = tmp_path / "recipes"
    write_recipe(recipe_dir / "a-complete.json", [{"action": "WAIT", "seconds": 0}])
    logger = StatusCsvLogger(tmp_path / "logs")
    controller, _ = ready_recipe_controller(status_logger=logger)
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(recipe_dir))
    window.timer.stop()
    controller.start_logging()

    window.recipe_start_button.click()
    wait_for_recipe(controller, RecipeRunState.COMPLETED)
    window._render()

    assert controller.logging_active is True
    controller.stop_logging()


def test_global_stop_sends_hardware_stop_before_camera_cleanup(
    tmp_path: Path,
) -> None:
    write_recipe(tmp_path / "a-wait.json", [{"action": "WAIT", "seconds": 30}])
    controller, _ = ready_recipe_controller()
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(controller, recipe_store=RecipeStore(tmp_path))
    window.timer.stop()
    window.recipe_start_button.click()
    order: list[str] = []

    controller.cancel_recipe = lambda reason="Stopped by operator": order.append("cancel")
    window.timelapse_service.stop = lambda **_: order.append("timelapse")
    window._stop_camera = lambda *_: order.append("camera")
    controller.stop = lambda: order.append("hardware_stop")

    window._stop()

    assert order == [
        "cancel",
        "hardware_stop",
        "camera",
        "timelapse",
    ]


def test_camera_format_selection_prefers_largest_four_three_mode() -> None:
    class FakeFormat:
        def __init__(self, width: int, height: int, fps: float = 30.0) -> None:
            self._size = QSize(width, height)
            self._fps = fps

        def isNull(self) -> bool:
            return False

        def resolution(self) -> QSize:
            return self._size

        def maxFrameRate(self) -> float:
            return self._fps

    selected = camera_worker._best_camera_format(
        [
            FakeFormat(1920, 1080),
            FakeFormat(1280, 720),
            FakeFormat(1600, 1200, 15.0),
            FakeFormat(640, 480),
        ]
    )

    assert selected.resolution() == QSize(1600, 1200)
    live = camera_worker._best_camera_format(
        [FakeFormat(4032, 3040, 10), FakeFormat(640, 480, 80)], live=True,
    )
    assert live.resolution() == QSize(640, 480)
    assert camera_worker._best_camera_format([FakeFormat(4032, 3040, 10)], live=True) is None


def test_picamera_capture_plan_prefers_reported_sensor_resolution() -> None:
    class FakePicamera:
        sensor_resolution = (4056, 3040)
        camera_properties = {"PixelArraySize": (3280, 2464)}
        sensor_modes = [
            {"size": (1920, 1080)},
            {"size": (1600, 1200)},
        ]

    assert camera_worker._picamera_capture_plan(FakePicamera()) == (
        (4056, 3040),
        {"output_size": (4056, 3040)},
    )


def test_picamera_capture_plan_uses_pixel_array_before_sensor_modes() -> None:
    class FakePicamera:
        camera_properties = {"PixelArraySize": (3280, 2464)}
        sensor_modes = [
            {"size": (4056, 2280)},
            {"size": (1600, 1200)},
        ]

    assert camera_worker._picamera_capture_plan(FakePicamera()) == (
        (3280, 2464),
        {"output_size": (3280, 2464)},
    )


def test_picamera_capture_plan_falls_back_to_largest_reported_mode() -> None:
    class FakePicamera:
        sensor_modes = [
            {"size": (1920, 1080)},
            {"size": (4056, 3040)},
            {"size": (1600, 1200)},
        ]

    assert camera_worker._picamera_capture_plan(FakePicamera()) == (
        (4056, 3040),
        {"output_size": (4056, 3040)},
    )


def test_picamera_capture_plan_leaves_driver_default_when_size_unknown() -> None:
    class FakePicamera:
        sensor_modes = []

    assert camera_worker._picamera_capture_plan(FakePicamera()) == (None, {})


def test_rgb_array_conversion_keeps_full_image_size() -> None:
    import numpy as np

    array = np.zeros((567, 1234, 3), dtype=np.uint8)
    array[0, 0] = [255, 0, 0]

    image = camera_worker._qimage_from_rgb_array(array)

    assert image.width() == 1234
    assert image.height() == 567
    assert image.pixelColor(0, 0).red() == 255


def test_photo_save_uses_preview_from_camera_process(tmp_path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    fresh = QImage(11, 7, QImage.Format.Format_RGB32)
    calls = []

    def capture(destination):
        calls.append(destination)
        return fresh

    monkeypatch.setattr(window._camera_process, "capture", capture)
    saved = window._save_camera_image(tmp_path / "fresh.jpg")

    assert calls == [saved]
    assert window._last_picture_image.size() == fresh.size()


def test_camera_preview_zoom_crops_last_picture_and_resets_pan() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    image = QImage(400, 300, QImage.Format.Format_RGB32)
    image.fill(0x216EE5)
    with window._camera_image_lock:
        window._last_picture_image = image

    window._set_camera_zoom(2.0)
    zoomed = window._zoomed_camera_image(image)

    assert window.camera_zoom_label.text() == "200%"
    assert zoomed.width() == 200
    assert zoomed.height() == 150

    window._pan_camera_preview(100, 0)

    assert window._camera_pan_x < 0

    window._set_camera_zoom(1.0)

    assert window.camera_zoom_label.text() == "100%"
    assert window._camera_pan_x == 0.0
    assert window._camera_pan_y == 0.0


def test_camera_preview_zoom_uses_live_frame() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    live_image = QImage(320, 240, QImage.Format.Format_RGB32)
    live_image.fill(0x149653)
    last_picture = QImage(640, 480, QImage.Format.Format_RGB32)
    last_picture.fill(0x216EE5)
    with window._camera_image_lock:
        window._camera_image = live_image
        window._last_picture_image = last_picture
    window._camera_mode = "live"

    window._set_camera_zoom(2.0)

    assert window._preview_image().size() == live_image.size()
    assert window.camera_preview.pixmap() is not None


def test_main_window_starts_status_then_log_on_when_connected() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()

    window = MainWindow(AppController(client))
    window.timer.stop()

    assert client.commands[:2] == ["STATUS", "LOG_ON 200"]


def test_home_pid_button_starts_and_stops_pid() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    client.commands.clear()

    window.start_button.click()

    assert window.start_button.text() == "STOP PID"
    assert client.commands == [
        "CLEAR_ERROR",
        "SET_TARGET 41.00",
        "SET_PID 8 0.03 20",
        "SET_PID_LIMIT 15",
        "PID_ON",
        "STATUS",
        "LOG_ON 200",
    ]

    client.commands.clear()
    window.start_button.click()

    assert window.start_button.text() == "START"
    assert client.commands == ["PID_OFF"]


def test_temperature_dashboard_has_pid_controls_and_no_footer_cards() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_temperature_page()
    window.show()
    app.processEvents()

    assert window.temperature_start_button.isVisible()
    assert window.temperature_target_minus_button.isVisible()
    assert window.temperature_target_plus_button.isVisible()
    assert window.temperature_target_minus_button.width() >= 56
    assert window.temperature_target_plus_button.height() >= 50
    target_card = window.temperature_target_minus_button.parentWidget()
    assert window.temperature_target_minus_button.geometry().bottom() <= target_card.height()
    assert window.temperature_target_plus_button.geometry().bottom() <= target_card.height()
    assert window.temperature_plot.height() >= 300
    assert not hasattr(window, "temperature_mode")
    assert not hasattr(window, "temperature_sensor")
    assert not hasattr(window, "temperature_fault")
    assert not hasattr(window, "temperature_error")
    page_text = "\n".join(label.text() for label in window.temperature_page.findChildren(QLabel))
    assert "Mode" not in page_text
    assert "Last error" not in page_text


def test_temperature_dashboard_controls_pid_and_setpoint() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    window.show_temperature_page()
    client.commands.clear()

    window.temperature_target_plus_button.click()

    assert window.controller.state.target_c == 41.1
    assert window.temperature_target_value.text() == "41.10 °C"
    assert client.commands == ["SET_TARGET 41.10"]

    client.commands.clear()
    window.temperature_start_button.click()

    assert window.temperature_start_button.text() == "STOP PID"
    assert window.start_button.text() == "STOP PID"
    assert client.commands == [
        "CLEAR_ERROR",
        "SET_TARGET 41.10",
        "SET_PID 8 0.03 20",
        "SET_PID_LIMIT 15",
        "PID_ON",
        "STATUS",
        "LOG_ON 200",
    ]


def test_temperature_setpoint_is_limited_to_experimental_maximum() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    window._nudge_target(18.9)
    client.commands.clear()

    window._nudge_target(0.1)
    window._nudge_target(0.1)

    assert window.controller.state.target_c == 60.0
    assert client.commands == ["SET_TARGET 60.00", "SET_TARGET 60.00"]


def test_main_window_restores_user_preferences_between_sessions() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    first = MainWindow(AppController(FakeEsp32Client()))
    first.timer.stop()

    first._nudge_target(0.1)
    first._set_pump_target_rpm(9.8)
    first._set_neopixel_enabled(False)
    first._set_neopixel_brightness(35)
    first.storage_combo.setCurrentIndex(1)
    first.interval_spin.setValue(7)
    first.interval_unit.setCurrentIndex(1)
    first._set_timelapse_brightness_value(42, send_to_esp32=False)
    first.light_stabilization_spin.setValue(2300)
    first.total_duration_spin.setValue(90)
    first.infinite_check.setChecked(True)
    first.test_record_video_check.setChecked(True)
    first.camera_video_storage_combo.setCurrentIndex(1)
    first._save_preferences()

    second = MainWindow(AppController(FakeEsp32Client()))
    second.timer.stop()

    assert second.controller.state.target_c == 41.1
    assert second.controller.state.pump.target_rpm == 9.8
    assert second.controller.state.neopixel.enabled is False
    assert second.controller.state.neopixel.brightness_percent == 35
    assert second.storage_combo.currentData() == "external"
    assert second.interval_spin.value() == 7
    assert second.interval_unit.currentData() == 60
    assert second.timelapse_brightness_spin.value() == 42
    assert second.test_brightness_spin.value() == 42
    assert second.light_stabilization_spin.value() == 2300
    assert second.total_duration_spin.value() == 90
    assert second.infinite_check.isChecked() is True
    assert second.test_record_video_check.isChecked() is True
    assert second.camera_record_video_check.isChecked() is True
    assert second.test_video_storage_combo.currentData() == "external"
    assert second.camera_video_storage_combo.currentData() == "external"


def test_navigation_methods_select_expected_pages() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window.show_temperature_page()
    assert window.pages.currentIndex() == MainWindow.PAGE_TEMPERATURE
    window.show_thermal_page()
    assert window.pages.currentIndex() == MainWindow.PAGE_THERMAL
    window.show_pump_page()
    assert window.pages.currentIndex() == MainWindow.PAGE_PUMP
    window.show_timelapse_page()
    assert window.pages.currentIndex() == MainWindow.PAGE_TIMELAPSE
    window.show_camera_page()
    assert window.pages.currentIndex() == MainWindow.PAGE_CAMERA
    window.show_home_page()
    assert window.pages.currentIndex() == MainWindow.PAGE_HOME


def test_thermal_detail_layout_starts_high_and_fits_screen() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_thermal_page()
    window.show()
    app.processEvents()

    assert window.thermal_hero_card.y() <= 140
    assert window.thermal_hero_card.geometry().bottom() < SCREEN_HEIGHT
    assert window.thermal_error.parentWidget().geometry().bottom() <= SCREEN_HEIGHT
    assert window.pid_card.width() < 500
    assert window.pid_card.height() >= 160
    assert window.thermal_start_button.isVisible()
    assert window.thermal_graph_card.width() >= 740
    assert window.thermal_graph_card.height() >= 260
    assert window.thermal_plot.height() >= 200
    assert window.thermal_heater_plot.height() >= 80
    page_text = "\n".join(label.text() for label in window.thermal_page.findChildren(QLabel))
    assert "Read-only tuning values" not in page_text


def test_status_pills_are_compact() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show()
    app.processEvents()

    for pill in window._status_pills:
        assert pill.width() <= 230
        assert pill.height() <= 50
    # The longest state still fits in the top bar pill.
    top_bar_pill = window._status_pills[0]
    top_bar_pill.setText("ESP32 DISCONNECTED")
    top_bar_pill.setObjectName("statusPillDisconnected")
    top_bar_pill.style().polish(top_bar_pill)
    assert top_bar_pill.sizeHint().width() <= top_bar_pill.width()


def test_timelapse_page_replaces_neopixel_card_and_shows_controls() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_timelapse_page()
    window.show()
    app.processEvents()

    assert window.pages.currentIndex() == MainWindow.PAGE_TIMELAPSE
    assert window.storage_combo.currentData() == "internal"
    assert window.timelapse_brightness_spin.value() == 80
    assert window.light_stabilization_spin.value() == 2500
    assert window._timelapse_settings().light_duration_s == 2.5
    labels = {label.text() for label in window.timelapse_page.findChildren(QLabel)}
    assert "LED warm-up (ms)" in labels
    assert window.home_timelapse_status.text() == "Stopped"
    assert "Path:" in window.timelapse_path.text()
    assert window.timelapse_stack.currentIndex() == 0
    texts = {button.text() for button in window.timelapse_page.findChildren(QPushButton)}
    assert {
        "ACQUISITION",
        "TEST PHOTO",
        "START TIMELAPSE",
        "STOP TIMELAPSE",
        "TEST CAPTURE",
        "START LIVE",
        "STOP LIVE",
        "ON",
        "OFF",
    } <= texts

    window._show_timelapse_tab(1)

    assert window.timelapse_stack.currentIndex() == 1
    assert window.timelapse_test_tab.objectName() == "tabButtonActive"
    assert window.timelapse_acquisition_tab.objectName() == "tabButton"
    assert round(window.timelapse_live_preview.width() / window.timelapse_live_preview.height(), 2) == round(4 / 3, 2)


def test_timelapse_displays_storage_error_after_usb_is_gone(tmp_path, monkeypatch) -> None:
    from microplaite_ui.services.preferences import PreferencesStore

    app = QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller, preferences_store=PreferencesStore(tmp_path / "preferences.json"))
    window.timer.stop()
    try:
        monkeypatch.setattr(window.timelapse_service, "external_storage_path", lambda: None)
        window.storage_combo.setCurrentIndex(window.storage_combo.findData("external"))
        window._timelapse_notice = "A previous notice"
        window._camera_mode = "timelapse"
        error = "USB storage disconnected. Timelapse stopped."
        window.timelapse_service._set_error(error, "device=/dev/sda1", storage=True)
        window._render_timelapse()

        assert window.timelapse_error.text() == error
        assert window.home_timelapse_status.text() == "Storage error"
        assert window._camera_mode == "idle"
        assert any("[Timelapse]" in line and "device=/dev/sda1" in line for line in controller.logs)
    finally:
        window.close()
        app.processEvents()


def test_timelapse_fields_use_large_step_buttons() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    for button in (
        window.interval_minus_button,
        window.interval_plus_button,
        window.timelapse_brightness_minus_button,
        window.timelapse_brightness_plus_button,
        window.light_stabilization_minus_button,
        window.light_stabilization_plus_button,
        window.total_duration_minus_button,
        window.total_duration_plus_button,
        window.test_brightness_minus_button,
        window.test_brightness_plus_button,
    ):
        assert button.width() >= 56
        assert button.height() >= 44


def test_timelapse_step_buttons_update_numeric_fields() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window.interval_plus_button.click()
    assert window.interval_spin.value() == 11
    window.interval_minus_button.click()
    assert window.interval_spin.value() == 10

    window.timelapse_brightness_plus_button.click()
    assert window.timelapse_brightness_spin.value() == 81
    assert window.test_brightness_spin.value() == 81

    window.light_stabilization_minus_button.click()
    assert window.light_stabilization_spin.value() == 2400
    window.light_stabilization_plus_button.click()
    assert window.light_stabilization_spin.value() == 2500

    window.total_duration_minus_button.click()
    assert window.total_duration_spin.value() == 59
    window.total_duration_plus_button.click()
    assert window.total_duration_spin.value() == 60

    window._show_timelapse_tab(1)
    window.test_brightness_minus_button.click()
    assert window.timelapse_brightness_spin.value() == 80
    assert window.test_brightness_spin.value() == 80


def test_timelapse_start_refuses_when_live_video_is_active() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    assert window.timelapse_service.set_live_running(True) is True
    window._camera_mode = "live"
    window._start_timelapse()

    snap = window.timelapse_service.snapshot()
    assert snap.running is False
    assert snap.live_running is True
    assert window._camera_mode == "live"
    assert window._pending_timelapse is None
    notice = "Stop the current camera operation before starting timelapse"
    assert notice in window.timelapse_error.text()
    assert notice in window.controller.logs


def test_live_video_start_refuses_when_timelapse_is_active() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window.timelapse_service._set_snapshot(running=True, status="timelapse running")
    window._camera_mode = "timelapse"
    window._start_live_video()

    snap = window.timelapse_service.snapshot()
    assert snap.running is True
    assert snap.live_running is False
    assert "Stop timelapse before starting live video" in window.timelapse_error.text()
    assert "Stop timelapse before starting live video" in window.controller.logs


def test_live_video_start_turns_neopixel_on_and_stop_turns_it_off(monkeypatch) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    window.test_brightness_spin.setValue(66)
    client.commands.clear()

    def fake_start_usb_camera(mode: str, video: Path | None = None) -> bool:
        window._camera_mode = mode
        image = QImage(32, 24, QImage.Format.Format_RGB32)
        image.fill(0x216EE5)
        with window._camera_image_lock:
            window._camera_image = image
        return True

    monkeypatch.setattr(window, "_start_usb_camera", fake_start_usb_camera)

    window._start_live_video()
    window._camera_status_changed("ready", "")
    window._receive_camera_preview(QImage(32, 24, QImage.Format.Format_RGB32))

    assert window.timelapse_service.snapshot().live_running is True
    assert window.controller.state.neopixel.enabled is True
    assert window.home_camera_badge.text() == "Live"
    assert window.timelapse_camera_badge.text() == "Live"
    assert window.camera_preview_badge.text() == "Live"
    assert client.commands == ["NEOPIXEL_BRIGHTNESS 66", "NEOPIXEL_ON"]
    assert window._camera_process.state != "recording"

    client.commands.clear()
    window._stop_live_video()

    assert window.timelapse_service.snapshot().live_running is False
    assert window.controller.state.neopixel.enabled is False
    assert client.commands == ["NEOPIXEL_OFF"]


def test_live_video_recording_uses_selected_internal_storage(tmp_path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    client.commands.clear()

    destinations = []

    def fake_start_usb_camera(mode: str, video: Path | None = None) -> bool:
        window._camera_mode = mode
        destinations.append(video)
        return True

    monkeypatch.setattr(main_window_module, "resolve_storage_path", lambda kind, mode: tmp_path / kind)
    monkeypatch.setattr(window, "_start_usb_camera", fake_start_usb_camera)
    window.test_record_video_check.setChecked(True)

    window._start_live_video()
    window._camera_process._set_status("recording")
    window._receive_camera_preview(QImage(32, 24, QImage.Format.Format_RGB32))

    assert destinations[0].parent == tmp_path / "video"
    assert destinations[0].name.startswith("video_")
    assert destinations[0].suffix == ".mp4"
    assert window.home_camera_badge.text() == "Live"
    assert window.camera_preview_badge.text() == "Recording"

    window._stop_live_video()
    window._camera_process.video_saved.emit(str(destinations[0]))

    assert window._camera_process.state == "idle"
    assert window._last_video_path == str(destinations[0])
    assert "Video saved" in "\n".join(window.controller.logs)


def test_live_video_recording_refuses_absent_external_storage(monkeypatch) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    called = {"camera": False}

    def fake_start_usb_camera(mode: str, video: Path | None = None) -> bool:
        called["camera"] = True
        return True

    monkeypatch.setattr(main_window_module, "resolve_storage_path", lambda kind, mode: Path("/media"))
    monkeypatch.setattr(window, "_start_usb_camera", fake_start_usb_camera)
    window.test_record_video_check.setChecked(True)
    window.test_video_storage_combo.setCurrentIndex(1)

    window._start_live_video()

    assert called["camera"] is False
    assert window._camera_mode == "idle"
    assert window.timelapse_service.snapshot().live_running is False
    assert "External disk absent or not writable" in window.timelapse_error.text()


def test_live_video_record_controls_are_synchronized() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window.test_record_video_check.setChecked(True)
    assert window.camera_record_video_check.isChecked() is True

    window.camera_record_video_check.setChecked(False)
    assert window.test_record_video_check.isChecked() is False

    window.camera_video_storage_combo.setCurrentIndex(1)
    assert window.test_video_storage_combo.currentData() == "external"

    window.test_video_storage_combo.setCurrentIndex(0)
    assert window.camera_video_storage_combo.currentData() == "internal"


def test_test_capture_refuses_when_live_video_is_active() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window._show_timelapse_tab(1)
    assert window.timelapse_service.set_live_running(True) is True
    window._camera_mode = "live"
    window._test_capture()

    assert window.timelapse_service.snapshot().last_file == ""
    assert "Stop live video before test capture" in window.timelapse_error.text()
    assert "Stop live video before test capture" in window.controller.logs


def test_test_capture_runs_without_live_and_toggles_neopixel(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    window._show_timelapse_tab(1)
    window.show()
    app.processEvents()
    client.commands.clear()

    def fake_start_usb_camera(mode: str, video: Path | None = None) -> bool:
        window._camera_mode = mode
        image = QImage(32, 24, QImage.Format.Format_RGB32)
        image.fill(0x216EE5)
        with window._camera_image_lock:
            window._camera_image = image
        return True

    monkeypatch.setattr(window, "_start_usb_camera", fake_start_usb_camera)
    window.light_stabilization_spin.setValue(0)

    def capture(destination):
        image = QImage(32, 24, QImage.Format.Format_RGB32)
        assert image.save(str(destination))
        return image

    monkeypatch.setattr(window._camera_process, "capture", capture)
    window._test_capture()
    window._camera_status_changed("ready", "")
    deadline = time.monotonic() + 2
    while window._camera_mode != "idle" and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)

    saved = list(tmp_path.glob("test_capture_*.jpg"))
    assert len(saved) == 1
    assert window.timelapse_service.snapshot().last_file == str(saved[0])
    assert window._camera_mode == "idle"
    assert window.home_camera_badge.text() == "No active preview"
    assert window.timelapse_camera_badge.text() == "Last picture"
    assert window.camera_preview_badge.text() == "Last picture"
    assert window.home_camera_preview.pixmap().isNull()
    assert window.home_camera_preview.text() == (
        "No active preview\n"
        "Start Live Preview or a Time-lapse to view images."
    )
    assert window.timelapse_live_preview.pixmap() is not None
    assert window.camera_preview.pixmap() is not None
    assert client.commands == [
        "NEOPIXEL_BRIGHTNESS 80",
        "NEOPIXEL_ON",
        "NEOPIXEL_OFF",
    ]


def test_timelapse_camera_preview_uses_only_saved_images(tmp_path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    last_picture = QImage(8, 8, QImage.Format.Format_RGB32)
    last_picture.fill(0xAA0000)
    live_frame = QImage(8, 8, QImage.Format.Format_RGB32)
    live_frame.fill(0x0022CC)
    with window._camera_image_lock:
        window._last_picture_image = last_picture
        window._camera_image = live_frame
    window._camera_mode = "timelapse"

    assert window._preview_badge_text() == "Last picture"
    assert window._preview_image().pixelColor(0, 0).name() == "#aa0000"

    monkeypatch.setattr(window._camera_process, "capture", lambda _: live_frame)
    saved = window._save_camera_image(tmp_path / "saved.jpg")

    assert saved == tmp_path / "saved.jpg"
    assert window._last_picture_path == str(saved)
    assert window._preview_badge_text() == "Last picture"
    assert window._preview_image().pixelColor(0, 0).name() == "#0022cc"


def test_dashboard_camera_idle_clears_stale_capture_and_explains_how_to_start() -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    stale = QImage(32, 24, QImage.Format.Format_RGB32)
    stale.fill(0xAA0000)
    with window._camera_image_lock:
        window._last_picture_image = stale
        window._last_picture_path = "/tmp/old-session.jpg"
    window._camera_mode = "idle"

    window._render()

    assert window.home_camera_badge.text() == "No active preview"
    assert window.home_camera_preview.pixmap().isNull()
    assert window.home_camera_preview.text() == (
        "No active preview\n"
        "Start Live Preview or a Time-lapse to view images."
    )


def test_dashboard_camera_waits_for_first_current_timelapse_image() -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    stale = QImage(32, 24, QImage.Format.Format_RGB32)
    stale.fill(0xAA0000)
    with window._camera_image_lock:
        window._last_picture_image = stale
        window._last_picture_path = "/tmp/old-session.jpg"
    window._camera_mode = "timelapse"
    window.timelapse_service._set_snapshot(running=True, last_file="")

    window._render()

    assert window.home_camera_badge.text() == "Time-lapse"
    assert window.home_camera_preview.pixmap().isNull()
    assert window.home_camera_preview.text() == "Waiting for first time-lapse image..."


def test_dashboard_camera_uses_latest_image_from_current_timelapse_session(
    tmp_path,
) -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    current_path = tmp_path / "current.jpg"
    current = QImage(40, 30, QImage.Format.Format_RGB32)
    current.fill(0x0022CC)
    assert current.save(str(current_path), "JPG")
    window._camera_mode = "timelapse"
    window.timelapse_service._set_snapshot(
        running=True,
        last_file=str(current_path),
    )

    window._render()

    assert window.home_camera_badge.text() == "Time-lapse"
    assert window.home_camera_preview.pixmap() is not None


def test_dashboard_camera_live_frame_has_priority() -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    live = QImage(32, 24, QImage.Format.Format_RGB32)
    live.fill(0x149653)
    with window._camera_image_lock:
        window._camera_image = live
    window._camera_mode = "live"
    window.timelapse_service._set_snapshot(live_running=True, running=True)

    window._render()

    assert window.home_camera_badge.text() == "Live"
    assert window.home_camera_preview.pixmap() is not None


def test_timelapse_stop_button_stays_visible_on_both_tabs() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_timelapse_page()
    window.show()
    app.processEvents()

    for index in (0, 1):
        window._show_timelapse_tab(index)
        app.processEvents()
        assert window.stop_timelapse_button.text() == "STOP TIMELAPSE"
        assert window.stop_timelapse_button.isVisible()
        assert window.stop_timelapse_button.x() < 900


def test_timelapse_cards_and_bottom_buttons_fit_screen() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_timelapse_page()
    window.show()
    app.processEvents()

    assert window.timelapse_acquisition_card.geometry().bottom() <= window.timelapse_page.height()
    assert window.timelapse_status_card.geometry().bottom() <= window.timelapse_page.height()
    assert window.start_timelapse_button.geometry().bottom() <= window.start_timelapse_button.parentWidget().height()

    window._show_timelapse_tab(1)
    app.processEvents()

    assert window.test_photo_controls_card.geometry().bottom() <= window.timelapse_page.height()
    assert window.test_photo_preview_card.geometry().bottom() <= window.timelapse_page.height()
    assert window.test_capture_button.geometry().bottom() <= window.test_capture_button.parentWidget().height()
    assert window.start_live_button.sizeHint().width() <= window.start_live_button.width()
    assert window.stop_live_button.sizeHint().width() <= window.stop_live_button.width()


def test_pump_page_controls_update_local_state_and_home_card() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    client = RecordingClient()
    window = MainWindow(AppController(client))
    window.timer.stop()
    client.commands.clear()

    window.pump_slider.setValue(75)
    window._start_pump()

    assert window.controller.state.pump.running is True
    assert window.controller.state.pump.target_rpm == 75
    assert window.controller.state.pump.actual_rpm == 75
    assert window.pump_spin.value() == 75
    assert window.home_pump_status.text() == "Running"
    assert window.home_pump_rpm.text() == "75 RPM"
    assert client.commands == ["PUMP_START 75.0", "PUMP_STATUS"]


def test_stopped_pump_shows_zero_rpm_although_the_drive_reports_its_speed_setting() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    pump = window.controller.state.pump
    pump.readback = True
    pump.running = False
    pump.actual_rpm = 0.1

    window._render()

    assert window.home_pump_status.text() == "Stopped"
    assert window.home_pump_rpm.text() == "0 RPM"
    assert window.pump_actual_rpm.text() == "0 RPM"

    pump.running = True
    pump.actual_rpm = 3.0
    window._render()

    assert window.home_pump_rpm.text() == "3 RPM"
    window.close()


def test_home_trend_keeps_the_setpoint_line_in_view() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller)
    window.timer.stop()
    controller.state.temp_history.clear()
    for index in range(50):
        controller.state.temp_history.append((index * 200, 26.6))

    window._render()

    low, high = window.home_temp_plot.getPlotItem().viewRange()[1]
    assert low <= 26.6 <= high
    assert low <= window._display_target_c() <= high
    window.close()


def test_pump_page_large_step_buttons_use_fine_steps_below_10_rpm() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window._set_pump_target_rpm(9.8)
    window._nudge_pump_target(1)
    assert window.controller.state.pump.target_rpm == 9.9
    assert window.pump_spin.value() == 9.9
    assert window.pump_target_rpm.text() == "+9.9 RPM"

    window._nudge_pump_target(1)
    assert window.controller.state.pump.target_rpm == 10.0
    assert window.pump_target_rpm.text() == "+10.0 RPM"

    window._nudge_pump_target(1)
    assert window.controller.state.pump.target_rpm == 11.0
    assert window.pump_target_rpm.text() == "+11.0 RPM"

    window._set_pump_target_rpm(10.0)
    window._nudge_pump_target(-1)
    assert window.controller.state.pump.target_rpm == 9.9


def test_pump_slider_gesture_preserves_fractional_target_with_relative_steps() -> None:
    QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller)
    window.timer.stop()
    controller.state.pump.target_rpm = 3.5
    controller.state.pump.running = False
    window._render()

    window._begin_pump_slider_gesture()
    initial_position = window.pump_slider.value()
    window.pump_slider.setValue(initial_position + 1)
    assert controller.state.pump.target_rpm == 4.5
    window.pump_slider.setValue(initial_position + 2)
    assert controller.state.pump.target_rpm == 5.5
    window.pump_slider.setValue(initial_position + 7)
    assert controller.state.pump.target_rpm == 10.5
    window._end_pump_slider_gesture()

    assert controller.wait_for_pump_updates(1.0)
    assert controller.state.pump.running is False


def test_pump_page_accepts_full_signed_range() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    assert window.pump_slider.minimum() == -100
    assert window.pump_slider.maximum() == 100
    assert window.pump_spin.minimum() == -100.0
    assert window.pump_spin.maximum() == 100.0
    assert window.pump_spin.singleStep() == 0.1

    window._set_pump_target_rpm(-10.0)
    app.processEvents()

    assert window.controller.state.pump.target_rpm == -10.0
    assert window.pump_target_rpm.text() == "-10.0 RPM"
    assert "Target: -10.0 RPM" in window.pump_info.text()
    assert "Requested direction: CCW" in window.pump_info.text()


def test_pump_page_displays_only_confirmed_reported_direction() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window._set_pump_target_rpm(-10.0)
    window._start_pump()
    app.processEvents()

    assert window.controller.state.pump.direction == "CCW"
    assert "Reported direction: CCW" in window.pump_info.text()

    window.controller.state.pump.readback = False
    window._render()

    assert "Reported direction: Unconfirmed" in window.pump_info.text()


def test_fake_pump_models_bidirectional_capability_and_direction() -> None:
    client = FakeEsp32Client()

    start = client.pump_start(10.0, "CCW")
    update = client.pump_set_rpm(4.0, "CCW")
    prime = client.pump_prime()

    assert start.fields["pump_bidirectional_supported"] is True
    assert start.fields["pump_direction"] == "CCW"
    assert update.fields["pump_rpm"] == 4.0
    assert update.fields["pump_direction"] == "CCW"
    assert prime.fields["pump_direction"] == "CW"


def test_pump_page_uses_large_step_buttons() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    assert window.pump_minus_button.text() == "-"
    assert window.pump_plus_button.text() == "+"
    assert window.pump_minus_button.width() >= 90
    assert window.pump_plus_button.height() >= 70


def test_pump_page_puts_controls_left_and_status_right() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_pump_page()
    window.show()
    app.processEvents()

    assert window.pump_control_card.width() >= 700
    assert window.pump_slider.width() >= 650
    assert window.pump_status_card.x() > window.pump_control_card.geometry().right()
    assert window.pump_status_card.geometry().bottom() <= window.pump_page.height()
    assert window.pump_slider.height() >= 48
    assert window.pump_target_rpm.objectName() == "hugeValue"
    assert window.pump_start_button.width() >= 200
    assert window.pump_stop_button.width() >= 200
    assert window.pump_start_button.height() >= 68
    assert window.pump_stop_button.height() >= 68


def test_pump_page_keeps_critical_status_and_removes_future_placeholders() -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.controller.state.last_error = "PUMP TEST ERROR"
    window._render()

    status = window.pump_info.text()
    page_text = "\n".join(label.text() for label in window.pump_page.findChildren(QLabel))
    assert "Requested direction:" in status
    assert "Reported direction:" in status
    assert "Readback:" in status
    assert "PUMP TEST ERROR" in status
    assert "Tubing:" not in page_text
    assert "future calibration" not in page_text


def test_camera_page_contains_live_controls_and_full_preview() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    window.show_camera_page()
    window.show()
    app.processEvents()

    buttons = window.camera_page.findChildren(QPushButton)

    assert window.camera_start_live_button in buttons
    assert window.camera_stop_live_button in buttons
    assert window.camera_start_live_button.text() == "START LIVE"
    assert window.camera_stop_live_button.text() == "STOP LIVE"
    assert window.camera_preview.objectName() == "cameraFullPreview"
    assert window.camera_preview.height() >= 500
    assert window.camera_preview.geometry().bottom() <= window.camera_page.height()
    assert round(window.camera_preview.width() / window.camera_preview.height(), 2) == round(4 / 3, 2)
    assert not hasattr(window, "camera_status")
    assert window.camera_preview.x() < window.camera_start_live_button.mapTo(window.camera_page, QPoint()).x()
    for control in (window.camera_start_live_button, window.camera_neopixel_on_button, window.camera_keep_neopixel_on_check):
        assert control.mapTo(window.camera_page, QPoint(0, control.height())).y() <= window.camera_page.height()


def test_temperature_is_hidden_when_esp32_link_is_down(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client(), status_logger=StatusCsvLogger(tmp_path))
    window = MainWindow(controller)
    window.timer.stop()
    controller.state.connected = True
    controller.state.temp_c = 41.1
    controller.state.sensor_valid = True
    window._render()
    app.processEvents()

    assert window.home_temp_value.text() == "41.10 °C"
    assert window.thermal_temp_value.text() == "41.10 °C"

    controller.state.connected = False
    window._render()

    for label in (
        window.home_temp_value,
        window.temperature_temp_value,
        window.thermal_temp_value,
    ):
        assert label.text() == "--.- °C"
    assert window.home_thermo_label.text() == "Thermocouple Unknown"
    # Unknown is grey: the red alarm bar already reports the lost link.
    assert window.home_thermo_label.objectName() == "chipNeutral"
    assert window.home_temp_value.objectName() == "temperatureValueStale"
    assert window.alarm_bar.objectName() == "alarmBarAlarm"
    assert window.alarm_title.text() == "ESP32 not connected"
    window.close()


def test_sigterm_closes_the_window() -> None:
    import signal

    from microplaite_ui import main as main_module

    class Window:
        closed = 0

        def close(self) -> None:
            self.closed += 1

    window = Window()
    previous = signal.getsignal(signal.SIGTERM)
    try:
        main_module._close_on_sigterm(window)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert window.closed == 1


def test_startup_preview_finds_the_latest_image_in_hourly_timelapse_folders(tmp_path) -> None:
    from PySide6.QtGui import QColor, QImage

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()
    older = tmp_path / "timelapse_20261207_100000" / "img_000001_20261207_100010.jpg"
    newer = tmp_path / "timelapse_20261207_110000" / "20261207_11h" / "img_000001_20261207_110010.jpg"
    for index, path in enumerate((older, newer)):
        path.parent.mkdir(parents=True)
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(QColor("white"))
        assert image.save(str(path), "JPG")
        os.utime(path, (1_000_000 + index, 1_000_000 + index))
    window.timelapse_service.resolve_storage_path = lambda _mode: tmp_path

    window._load_latest_picture_preview()
    app.processEvents()

    assert window._last_picture_path == str(newer)


def test_video_stopped_for_disk_space_is_shown_until_the_next_live_video() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window._video_stopped("Video stopped: 0.9 GiB free on /media/key, 1.0 GiB required")
    app.processEvents()

    assert window.camera_video_status.text() == "Video stopped: 0.9 GiB free on /media/key, 1.0 GiB required"
    assert window.controller.logs[-1].startswith("Video stopped: ")


def test_window_uses_the_bundled_inter_font() -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    assert QFontInfo(window.pump_target_rpm.font()).family() == "Inter"
    # A style change re-polishes the widget; it must keep the bundled font.
    window.show_pump_page()
    window.show_home_page()
    assert QFontInfo(window._nav_buttons[0][0].font()).family() == "Inter"
    window.close()


def test_active_nav_button_gets_the_light_icon() -> None:
    QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(AppController(FakeEsp32Client()))
    window.timer.stop()

    window.show_pump_page()

    for button, pages in window._nav_buttons:
        dark, light = window._nav_icons[button]
        expected = light if MainWindow.PAGE_PUMP in pages else dark
        assert button.icon().cacheKey() == expected.cacheKey()
    window.close()


def test_overview_keeps_the_last_valid_temperature_while_the_link_is_down() -> None:
    QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller)
    window.timer.stop()
    controller.state.connected = True
    controller.state.temp_c = 41.09
    controller.state.temp_history.append((1000, 41.09))
    window._render()
    assert window.home_last_temp.isHidden()

    controller.state.connected = False
    window._render()

    assert window.home_temp_value.text() == "--.- °C"
    assert not window.home_last_temp.isHidden()
    assert window.home_last_temp.text() == "Last value 41.09 °C"
    assert window.home_pid_chip.text() == "PID unknown"
    window.close()


def test_overview_chips_follow_pid_and_thermocouple_state() -> None:
    QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller)
    window.timer.stop()
    controller.state.connected = True
    controller.state.mode = "PID"
    controller.state.sensor_valid = False
    window._render()

    assert window.home_pid_chip.text() == "PID running"
    assert window.home_pid_chip.objectName() == "chipOk"
    assert window.home_thermo_label.text() == "Thermocouple Invalid"
    assert window.home_thermo_label.objectName() == "chipAlarm"
    assert window.home_pump_status.objectName() == "chipNeutral"
    window.close()


def test_trend_series_breaks_the_line_over_a_gap_and_keeps_the_range() -> None:
    samples = [(t, 41.0, 30.0) for t in (0.0, 2.0, 4.0, 40.0, 42.0)]

    xs, temps, heater = main_window_module._trend_series(samples, now=42.0, span_s=40.0)

    # The sample at 0 s is older than the range; the 4 s -> 40 s hole gets NaN edges.
    assert xs[0] == (2.0 - 42.0) / 60
    assert xs[-1] == 0.0
    assert [math.isnan(temp) for temp in temps] == [False, False, True, True, False, False]
    assert heater == [30.0, 30.0, 0.0, 0.0, 30.0, 30.0]


def test_trend_series_averages_a_full_day_down_to_the_point_limit() -> None:
    period = TREND_PERIOD_S
    samples = [(index * period, 40.0 + index % 2, 50.0) for index in range(int(24 * 3600 / period))]
    now = samples[-1][0]

    xs, temps, heater = main_window_module._trend_series(samples, now, 24 * 3600)

    assert len(xs) <= main_window_module.TREND_MAX_POINTS
    assert all(40.0 <= temp <= 41.0 for temp in temps)
    assert set(heater) == {50.0}


def test_trend_series_does_not_see_gaps_in_slightly_late_samples() -> None:
    samples = [(index * 2.2, 41.0, 30.0) for index in range(int(24 * 3600 / 2.2))]

    _, temps, _ = main_window_module._trend_series(samples, samples[-1][0], 24 * 3600)

    assert not any(math.isnan(temp) for temp in temps)


def test_trend_series_shows_a_short_outage_inside_an_averaged_group() -> None:
    period = TREND_PERIOD_S
    times = [index * period for index in range(int(24 * 3600 / period))]
    # 30 s outages: one inside the first averaged group, one in the middle of the day.
    times = [t for t in times if not (20.0 < t < 50.0 or 43_210.0 < t < 43_240.0)]
    samples = [(t, 41.0, 30.0) for t in times]

    xs, temps, _ = main_window_module._trend_series(samples, samples[-1][0], 24 * 3600)

    assert sum(math.isnan(temp) for temp in temps) == 4
    assert len(xs) <= main_window_module.TREND_MAX_POINTS + 4


def test_fake_client_readings_feed_the_thermal_trend() -> None:
    client = FakeEsp32Client()
    controller = AppController(client)
    controller.state.trend_history.clear()
    controller.refresh_status()
    controller.poll_serial()

    assert len(controller.state.trend_history) == 1

    controller.state.trend_history.clear()
    client.sensor_valid = False
    controller.poll_serial()

    assert list(controller.state.trend_history) == []


def test_thermal_trend_range_buttons_switch_the_graph() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller)
    window.timer.stop()
    now = time.monotonic()
    controller.state.trend_history.clear()
    controller.state.trend_history.extend(
        (now - age_s, 41.0, 35.0) for age_s in range(2 * 3600, -1, -2)
    )
    window.pages.setCurrentIndex(window.PAGE_THERMAL)
    window._render()
    app.processEvents()

    assert window.thermal_trend_caption.text().endswith("LAST 5 MIN")
    assert window.thermal_range_buttons[300].objectName() == "tabButtonActive"
    assert len(window.thermal_curve.xData) <= 152
    assert window.thermal_trend_since.text() == ""

    window.thermal_range_buttons[24 * 3600].click()
    window._render()

    assert window.thermal_trend_caption.text().endswith("LAST 24 H")
    assert window.thermal_range_buttons[300].objectName() == "tabButton"
    assert window.thermal_curve.xData[0] <= -119
    assert window.thermal_heater_curve.yData[-1] == 35.0
    assert window.thermal_trend_since.text().startswith("Data since ")
    window.close()
