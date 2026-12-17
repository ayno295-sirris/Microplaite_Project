"""Main PySide6 window."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImage,
    QImageReader,
    QPainter,
    QPen,
    QPixmap,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScroller,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from microplaite_ui.config import (
    DEFAULT_LOG_PERIOD_MS,
    MIN_TARGET_C,
    SCREEN_HEIGHT,
    SCREEN_WIDTH,
)
from microplaite_ui.core.controller import AppController
from microplaite_ui.core.state import TREND_PERIOD_S, AppState, derive_system_status
from microplaite_ui.services.camera_process import CameraProcess
from microplaite_ui.services.phone_alerts import PhoneAlerts
from microplaite_ui.services.preferences import PreferencesStore, UserPreferences
from microplaite_ui.services.recipe_runner import RecipeExecutionError, RecipeRunState
from microplaite_ui.services.recipes import (
    RecipeAction,
    RecipeDefinition,
    RecipeStep,
    RecipeStore,
    RecipeValidationError,
)
from microplaite_ui.services.storage import (
    ensure_writable,
    resolve_storage_path,
    stamp,
    unique_path,
)
from microplaite_ui.services.timelapse import TimelapseService, TimelapseSettings
from microplaite_ui.ui.fonts import load_fonts
from microplaite_ui.ui.icons import ICON_SIZE_PX, line_pixmap, nav_icon
from microplaite_ui.ui.screen_sleep import ScreenSleep
from microplaite_ui.ui.generated.ui_recipes_page import Ui_RecipesPage
from microplaite_ui.ui.styles import QSS

LOGGER = logging.getLogger(__name__)
# The ESP32 session is LOST when the GUI consumes no STATUS for 2 s. A late UI tick
# is logged so a freeze can be traced to what the operator was doing.
GUI_STALL_WARNING_S = 1.0
ALARM_ICON_SIZE_PX = 28
# Icon and stroke colour per alarm bar level, matching the bar text colour.
ALARM_ICONS = {"None": ("Ok", "#4a5563"), "Warning": ("Alert", "#7a4500"), "Alarm": ("Alert", "#ffffff")}
# Thermal trend ranges: button text, span (s), tick step (s), caption.
TREND_RANGES = (
    ("5 min", 300, 60, "LAST 5 MIN"),
    ("1 h", 3600, 900, "LAST HOUR"),
    ("24 h", 24 * 3600, 6 * 3600, "LAST 24 H"),
)
TREND_MAX_POINTS = 1500
# Samples land 2.0-2.2 s apart (status poll timing); a longer spacing is a missing stretch.
TREND_GAP_S = 3.5 * TREND_PERIOD_S
TREND_AXIS_WIDTH_PX = 56


class ClickableCard(QFrame):
    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class MaintenanceTitleLabel(QLabel):
    maintenance_requested = Signal()
    HOLD_DURATION_MS = 3000

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents, True)
        self._hold_source: str | None = None
        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.setInterval(self.HOLD_DURATION_MS)
        self._hold_timer.timeout.connect(self.maintenance_requested.emit)

    def event(self, event) -> bool:
        event_type = event.type()
        if event_type == QEvent.Type.TouchBegin:
            self._start_hold("touch")
        elif event_type == QEvent.Type.TouchUpdate:
            points = event.points()
            if not points or not self.rect().contains(
                self.mapFromGlobal(points[0].globalPosition().toPoint())
            ):
                self._end_hold("touch")
        elif event_type in (QEvent.Type.TouchEnd, QEvent.Type.TouchCancel):
            self._end_hold("touch")
        else:
            return super().event(event)
        event.accept()
        return True

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._start_hold("mouse")
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._end_hold("mouse")
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        self._end_hold("mouse")
        super().leaveEvent(event)

    def _start_hold(self, source: str) -> None:
        if self._hold_source is not None:
            return
        self._hold_source = source
        self._hold_timer.start()

    def _end_hold(self, source: str) -> None:
        if self._hold_source != source:
            return
        self._hold_timer.stop()
        self._hold_source = None


class ZoomableCameraView(QLabel):
    pan_requested = Signal(int, int)

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self._last_drag_pos: QPoint | None = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._last_drag_pos = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._last_drag_pos is not None:
            pos = event.position().toPoint()
            delta = pos - self._last_drag_pos
            self._last_drag_pos = pos
            if not delta.isNull():
                self.pan_requested.emit(delta.x(), delta.y())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._last_drag_pos = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(event)


class NeoRingPreview(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.enabled = True
        self.brightness_percent = 80
        self.setMinimumSize(260, 220)

    def set_state(self, enabled: bool, brightness_percent: int) -> None:
        self.enabled = enabled
        self.brightness_percent = brightness_percent
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        center_x = self.width() / 2
        center_y = self.height() / 2 + 8
        radius = min(self.width(), self.height()) * 0.34
        dot_radius = 7
        level = max(0.15, self.brightness_percent / 100)
        color = QColor("#149653" if self.enabled else "#9aa9b8")
        color.setAlphaF(level)
        painter.setPen(QPen(QColor("#c9d8e8"), 1))
        painter.setBrush(color)
        for index in range(16):
            angle = 2 * math.pi * index / 16 - math.pi / 2
            x = center_x + math.cos(angle) * radius
            y = center_y + math.sin(angle) * radius
            painter.drawEllipse(
                int(x - dot_radius),
                int(y - dot_radius),
                dot_radius * 2,
                dot_radius * 2,
            )


class MainWindow(QMainWindow):
    preview_refresh_requested = Signal()
    photo_finished = Signal()

    CAMERA_HOME_PREVIEW_SIZE = (336, 252)
    CAMERA_TEST_PREVIEW_SIZE = (468, 351)
    CAMERA_FULL_PREVIEW_SIZE = (688, 516)
    CAMERA_LAST_IMAGE_SIZE = (240, 180)
    CAMERA_ZOOM_MIN = 1.0
    CAMERA_ZOOM_MAX = 5.0
    CAMERA_ZOOM_STEP = 0.25

    PAGE_HOME = 0
    PAGE_TEMPERATURE = 1
    PAGE_THERMAL = 2
    PAGE_PUMP = 3
    PAGE_TIMELAPSE = 4
    PAGE_CAMERA = 5
    PAGE_RECIPES = 6

    PAGE_NAMES = {
        PAGE_HOME: "Overview",
        PAGE_TEMPERATURE: "Temperature",
        PAGE_THERMAL: "Thermal control",
        PAGE_PUMP: "Peristaltic pump",
        PAGE_TIMELAPSE: "Timelapse",
        PAGE_CAMERA: "Camera",
        PAGE_RECIPES: "Recipes",
    }
    # Bottom navigation: label and page; the temperature page belongs to "Thermal".
    NAV_ITEMS = (
        ("Overview", (PAGE_HOME,)),
        ("Thermal", (PAGE_THERMAL, PAGE_TEMPERATURE)),
        ("Pump", (PAGE_PUMP,)),
        ("Camera", (PAGE_CAMERA,)),
        ("Timelapse", (PAGE_TIMELAPSE,)),
        ("Recipes", (PAGE_RECIPES,)),
    )

    def __init__(
        self,
        controller: AppController,
        preferences_store: PreferencesStore | None = None,
        recipe_store: RecipeStore | None = None,
        *,
        phone_alerts: PhoneAlerts | None = None,
        screen_sleep: ScreenSleep | None = None,
    ) -> None:
        super().__init__()
        self.controller = controller
        self._phone_alerts = phone_alerts
        self._screen_sleep = screen_sleep
        self._alerted_alarm: tuple[str, str] = ("None", "")
        self._preferences_store = preferences_store or PreferencesStore()
        preferences = self._preferences_store.load()
        self._manual_target_c = preferences.target_c
        self._recipe_store = recipe_store or RecipeStore()
        self._selected_recipe: RecipeDefinition | None = None
        self._show_recipe_progress = False
        self._highlighted_recipe_step = 0
        self._loading_preferences = False
        self._port_labels: list[QLabel] = []
        self._status_pills: list[QLabel] = []
        self._reconnect_buttons: list[QPushButton] = []
        self._plot_curves: list[pg.PlotDataItem] = []
        self._target_lines: list[pg.InfiniteLine] = []
        self._logs_visible = False
        self._camera_process = CameraProcess(self)
        self._camera_process.frame_ready.connect(self._receive_camera_preview)
        self._camera_process.status_changed.connect(self._camera_status_changed)
        self._camera_process.video_saved.connect(self._video_saved)
        self._camera_process.video_stopped.connect(self._video_stopped)
        self._camera_mode = "idle"
        self._camera_image = QImage()
        self._camera_image_at = ""
        self._camera_preview_key = None
        self._camera_notice = ""
        self._live_light_started = False
        self._pending_timelapse: TimelapseSettings | None = None
        self._photo_thread: threading.Thread | None = None
        self._camera_zoom = self.CAMERA_ZOOM_MIN
        self._camera_pan_x = 0.0
        self._camera_pan_y = 0.0
        self._last_picture_image = QImage()
        self._last_picture_path = ""
        self._last_video_path = ""
        self._video_notice = ""
        self._camera_image_lock = threading.Lock()
        self._timelapse_notice = ""
        self._maintenance_dialog: QDialog | None = None
        self._close_cleanup_done = False
        self._pump_slider_active = False
        self._pump_slider_base_position = 0
        self._pump_slider_base_target = 0.0
        self._pump_slider_started_running = False
        self._pump_slider_generation = 0
        self.timelapse_service = TimelapseService(
            capture_image=self._save_camera_image,
            neopixel_on=self.controller.timelapse_neopixel_on,
            neopixel_off=self.controller.timelapse_neopixel_off,
            set_neopixel_brightness=self.controller.timelapse_neopixel_brightness,
            log=self._log_timelapse,
        )
        if load_fonts():
            # A style sheet font-family does not reach child widgets; a widget font does.
            font = self.font()
            font.setFamily("Inter")
            self.setFont(font)
        self._load_latest_picture_preview()
        self._build()
        self.preview_refresh_requested.connect(self._refresh_camera_previews)
        self.photo_finished.connect(self._finish_test_capture)
        self.pages.currentChanged.connect(self._refresh_camera_previews)
        self.setWindowTitle("Microplaite Control")
        self.setFixedSize(SCREEN_WIDTH, SCREEN_HEIGHT)
        self.setStyleSheet(QSS)
        if getattr(self.controller.client, "requires_active_session", False):
            self._render()
        else:
            self._refresh()
        if self.controller.state.connected:
            self.controller.start_live_updates()
        self._apply_preferences(preferences)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll_serial)
        self._last_tick_at: float | None = None
        self.timer.start(DEFAULT_LOG_PERIOD_MS)

    def _build(self) -> None:
        shell = QWidget()
        shell.setObjectName("appShell")
        layout = QVBoxLayout(shell)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._top_bar())
        layout.addWidget(self._alarm_bar())
        self.pages = QStackedWidget()
        self.home_page = self._build_home_page()
        self.temperature_page = self._build_temperature_page()
        self.thermal_page = self._build_thermal_page()
        self.pump_page = self._build_pump_page()
        self.timelapse_page = self._build_timelapse_page()
        self.camera_page = self._build_camera_page()
        self.recipes_page = self._build_recipes_page()
        for page in (
            self.home_page,
            self.temperature_page,
            self.thermal_page,
            self.pump_page,
            self.timelapse_page,
            self.camera_page,
            self.recipes_page,
        ):
            self.pages.addWidget(page)
        layout.addWidget(self.pages, 1)
        layout.addWidget(self._nav_bar())
        self.pages.currentChanged.connect(self._page_changed)
        self._page_changed(self.pages.currentIndex())
        self.setCentralWidget(shell)

    def _top_bar(self) -> QWidget:
        """Always visible: title, ESP32 and CSV state, clock and the global STOP."""
        bar = QWidget()
        bar.setObjectName("topBar")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        bar.setFixedHeight(64)
        row = QHBoxLayout(bar)
        row.setContentsMargins(16, 4, 16, 4)
        row.setSpacing(12)

        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        title_label = MaintenanceTitleLabel("Microplaite")
        title_label.setObjectName("pageTitle")
        title_label.maintenance_requested.connect(self._show_maintenance_dialog)
        self.maintenance_title_label = title_label
        title_box.addWidget(title_label)
        subtitle = QHBoxLayout()
        subtitle.setSpacing(10)
        self.page_name_label = QLabel()
        self.page_name_label.setObjectName("pageName")
        port = QLabel()
        port.setObjectName("portLabel")
        self._port_labels.append(port)
        subtitle.addWidget(self.page_name_label)
        subtitle.addWidget(port)
        subtitle.addStretch()
        title_box.addLayout(subtitle)
        row.addLayout(title_box)
        row.addStretch()

        status = QLabel("DISCONNECTED")
        status.setObjectName("statusPillIdle")
        status.setFixedWidth(220)  # fits "ESP32 DISCONNECTED"
        self._status_pills.append(status)
        self.logging_chip = QLabel("CSV off")
        self.logging_chip.setObjectName("chipNeutral")
        self.logging_chip.setFixedWidth(170)
        row.addWidget(status)
        row.addWidget(self.logging_chip)
        row.addStretch()

        self.clock_label = QLabel("--:--")
        self.clock_label.setObjectName("clockLabel")
        row.addWidget(self.clock_label)
        self.stop_button = self._button("STOP", "stopButtonCompact", 150, 52)
        self.stop_button.clicked.connect(self._stop)
        row.addWidget(self.stop_button)
        return bar

    def _alarm_bar(self) -> QFrame:
        """Permanent alarm line: grey when quiet, orange for a consequence, red for an alarm."""
        bar = QFrame()
        bar.setObjectName("alarmBarNone")
        bar.setFixedHeight(52)
        row = QHBoxLayout(bar)
        row.setContentsMargins(16, 4, 16, 4)
        row.setSpacing(12)
        self.alarm_icon = QLabel()
        self.alarm_icon.setFixedSize(ALARM_ICON_SIZE_PX, ALARM_ICON_SIZE_PX)
        self.alarm_icon.setPixmap(line_pixmap(*ALARM_ICONS["None"], ALARM_ICON_SIZE_PX))
        row.addWidget(self.alarm_icon)
        text = QVBoxLayout()
        text.setSpacing(0)
        self.alarm_title = QLabel("No active alarm")
        self.alarm_title.setObjectName("alarmTitle")
        self.alarm_detail = QLabel()
        self.alarm_detail.setObjectName("alarmDetail")
        for label in (self.alarm_title, self.alarm_detail):
            label.setTextFormat(Qt.TextFormat.PlainText)
            # Long alarm texts are clipped instead of widening the fixed-size window.
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            text.addWidget(label)
        row.addLayout(text, 1)
        self.reconnect_button = self._button("RECONNECT", "bannerButton", 170, 40)
        self.reconnect_button.clicked.connect(self._reconnect)
        self._reconnect_buttons.append(self.reconnect_button)
        self.clear_button = self._button("CLEAR ERROR", "bannerButton", 170, 40)
        self.clear_button.clicked.connect(self._clear_error)
        row.addWidget(self.reconnect_button)
        row.addWidget(self.clear_button)
        self.alarm_bar = bar
        return bar

    def _nav_bar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("navBar")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        bar.setFixedHeight(72)
        row = QHBoxLayout(bar)
        row.setContentsMargins(16, 6, 16, 10)
        row.setSpacing(8)
        self._nav_buttons: list[tuple[QPushButton, tuple[int, ...]]] = []
        self._nav_icons: dict[QPushButton, tuple[QIcon, QIcon]] = {}
        for label, pages in self.NAV_ITEMS:
            button = QPushButton(label)
            button.setObjectName("navButton")
            # Dark icon on the white button, white icon on the active dark button.
            self._nav_icons[button] = (nav_icon(label, "#1f2a37"), nav_icon(label, "#ffffff"))
            button.setIcon(self._nav_icons[button][0])
            button.setIconSize(QSize(ICON_SIZE_PX, ICON_SIZE_PX))
            button.setFixedHeight(56)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            button.clicked.connect(lambda _checked=False, page=pages[0]: self.pages.setCurrentIndex(page))
            self._nav_buttons.append((button, pages))
            row.addWidget(button)
        self.recipes_button = self._nav_buttons[-1][0]
        return bar

    def _page_changed(self, index: int) -> None:
        self.page_name_label.setText(self.PAGE_NAMES.get(index, ""))
        for button, pages in self._nav_buttons:
            active = index in pages
            self._set_object_name(button, "navButtonActive" if active else "navButton")
            button.setIcon(self._nav_icons[button][1 if active else 0])
        self._trend_drawn_at = None

    def _build_home_page(self) -> QWidget:
        root, layout = self._page_root()
        body = QHBoxLayout()
        body.setSpacing(12)
        body.addWidget(self._home_temperature_card())

        side = QVBoxLayout()
        side.setSpacing(12)
        side.addWidget(self._home_camera_card())
        cards = QHBoxLayout()
        cards.setSpacing(12)
        cards.addWidget(self._home_pump_card())
        cards.addWidget(self._home_timelapse_card())
        cards.addWidget(self._home_logging_card())
        side.addLayout(cards)
        body.addLayout(side)
        layout.addLayout(body)
        layout.addStretch()

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("logBox")
        self.log_view.setReadOnly(True)
        self.log_view.setFixedHeight(54)
        self.log_view.setVisible(self._logs_visible)
        layout.addWidget(self.log_view)
        return root

    def _home_temperature_card(self) -> ClickableCard:
        card = self._clickable_card("temperatureCard", 680, 516)
        card.clicked.connect(self.show_temperature_page)
        box = QVBoxLayout(card)
        box.setContentsMargins(20, 14, 20, 14)
        box.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        heading = QVBoxLayout()
        heading.setSpacing(6)
        heading.addWidget(self._caption("THERMAL CONTROL"))
        chips = QHBoxLayout()
        chips.setSpacing(8)
        self.home_pid_chip = QLabel("PID off")
        self.home_pid_chip.setObjectName("chipNeutral")
        self.home_thermo_label = QLabel("Thermocouple --")
        self.home_thermo_label.setObjectName("chipNeutral")
        chips.addWidget(self.home_pid_chip)
        chips.addWidget(self.home_thermo_label)
        chips.addStretch()
        heading.addLayout(chips)
        top.addLayout(heading, 1)
        self.start_button = self._button("START", "primaryButton", 200, 48)
        self.start_button.clicked.connect(self._toggle_pid)
        top.addWidget(self.start_button)
        box.addLayout(top)

        values = QHBoxLayout()
        values.setSpacing(24)
        measured = QVBoxLayout()
        measured.setSpacing(0)
        measured.addWidget(self._caption("MEASURED"))
        self.home_temp_value = QLabel("--.- °C")
        self.home_temp_value.setObjectName("temperatureValue")
        self.home_temp_value.setMinimumWidth(340)
        measured.addWidget(self.home_temp_value)
        # Shown only while the reading is stale, so the operator keeps the last known value.
        self.home_last_temp = self._small_text("")
        self.home_last_temp.setVisible(False)
        measured.addWidget(self.home_last_temp)
        measured.addStretch()
        values.addLayout(measured)

        controls = QVBoxLayout()
        controls.setSpacing(4)
        controls.addWidget(self._caption("SETPOINT"))
        setpoint = QHBoxLayout()
        setpoint.setSpacing(8)
        self.home_setpoint = QLabel("--.-- °C")
        self.home_setpoint.setObjectName("mediumValue")
        self.home_setpoint.setMinimumWidth(140)
        self.home_setpoint.setFixedHeight(44)
        self.home_target_minus_button = self._setpoint_button("-", lambda: self._nudge_target(-0.1))
        self.home_target_plus_button = self._setpoint_button("+", lambda: self._nudge_target(0.1))
        setpoint.addWidget(self.home_setpoint)
        setpoint.addWidget(self.home_target_minus_button)
        setpoint.addWidget(self.home_target_plus_button)
        controls.addLayout(setpoint)
        controls.addSpacing(4)
        controls.addWidget(self._caption("HEATER OUTPUT"))
        heater = QHBoxLayout()
        heater.setSpacing(12)
        self.home_heater = QLabel("--.- %")
        self.home_heater.setObjectName("metricValue")
        self.home_heater.setFixedHeight(30)
        self.home_heater_bar = self._progress()
        self.home_heater_bar.setFixedWidth(140)
        heater.addWidget(self.home_heater)
        heater.addWidget(self.home_heater_bar)
        heater.addStretch()
        controls.addLayout(heater)
        values.addLayout(controls)
        values.addStretch()
        box.addLayout(values)

        trend = QLabel("TEMPERATURE · LAST 5 MIN")
        trend.setObjectName("trendLabel")
        box.addWidget(trend)
        self.home_temp_plot, _, _ = self._plot(mini=True)
        box.addWidget(self.home_temp_plot, 1)
        return card

    def _home_side_card(self, object_name: str, caption: str, width: int) -> tuple[ClickableCard, QVBoxLayout]:
        card = self._clickable_card(object_name, width, 192)
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(6)
        box.addWidget(self._caption(caption))
        return card, box

    def _home_pump_card(self) -> ClickableCard:
        card, box = self._home_side_card("pumpCard", "PUMP", 166)
        card.clicked.connect(self.show_pump_page)
        self.home_pump_status = QLabel("Stopped")
        self.home_pump_status.setObjectName("chipNeutral")
        box.addWidget(self.home_pump_status, 0, Qt.AlignmentFlag.AlignLeft)
        box.addStretch()
        self.home_pump_rpm = QLabel("0 RPM")
        self.home_pump_rpm.setObjectName("metricValue")
        box.addWidget(self.home_pump_rpm)
        return card

    def _home_timelapse_card(self) -> ClickableCard:
        card, box = self._home_side_card("timelapseCard", "TIMELAPSE", 166)
        card.clicked.connect(self.show_timelapse_page)
        self.home_timelapse_status = QLabel("Stopped")
        self.home_timelapse_status.setObjectName("chipNeutral")
        box.addWidget(self.home_timelapse_status, 0, Qt.AlignmentFlag.AlignLeft)
        box.addStretch()
        self.home_timelapse_count = QLabel("0")
        self.home_timelapse_count.setObjectName("metricValue")
        box.addWidget(self.home_timelapse_count)
        box.addWidget(self._small_text("images"))
        return card

    def _home_logging_card(self) -> QFrame:
        card = self._plain_card("loggingCard", 200, 192)
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(6)
        box.addWidget(self._caption("DATA LOGGING"))
        self.bottom_status = QLabel()
        self.bottom_status.setObjectName("bottomStatus")
        self.bottom_status.setTextFormat(Qt.TextFormat.PlainText)
        self.bottom_status.setWordWrap(True)
        self.bottom_status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        # A long CSV path is clipped instead of widening the card.
        self.bottom_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        box.addWidget(self.bottom_status, 1)
        self.logs_button = self._button("START LOGGING", "secondaryButton", 172, 46)
        self.logs_button.clicked.connect(self._toggle_logging)
        box.addWidget(self.logs_button)
        return card

    def _home_camera_card(self) -> ClickableCard:
        card = self._clickable_card("cameraCard", 556, 312)
        card.clicked.connect(self.show_camera_page)
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 12, 16, 12)
        box.setSpacing(6)
        row = QHBoxLayout()
        row.addWidget(self._caption("CAMERA"))
        row.addStretch()
        self.home_camera_badge = QLabel("No image")
        self.home_camera_badge.setObjectName("previewBadge")
        row.addWidget(self.home_camera_badge)
        box.addLayout(row)
        self.home_camera_preview = self._camera_view("USB camera not connected", "cameraPreview")
        self.home_camera_preview.setFixedSize(*self.CAMERA_HOME_PREVIEW_SIZE)
        box.addWidget(self.home_camera_preview, 1, Qt.AlignCenter)
        return card

    def _build_temperature_page(self) -> QWidget:
        root, layout = self._page_root()

        row = QHBoxLayout()
        row.setSpacing(16)
        self.temperature_temp_value = QLabel("--.- °C")
        self.temperature_temp_value.setObjectName("detailTempValue")
        self.temperature_thermo_dot = self._status_dot()
        self.temperature_thermo_label = self._small_text("Thermocouple --")
        row.addWidget(
            self._card(
                "card",
                [self._caption("Current temperature"), self.temperature_thermo_dot, self.temperature_thermo_label],
                [self.temperature_temp_value],
                width=430,
                height=142,
            )
        )
        self.temperature_target_value = QLabel("--.-- °C")
        self.temperature_target_value.setObjectName("mediumValue")
        target_card = self._plain_card("card", width=340, height=142)
        target_box = QVBoxLayout(target_card)
        target_box.setContentsMargins(18, 14, 18, 14)
        target_box.setSpacing(8)
        target_box.addWidget(self._caption("Target"))
        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        target_row.addWidget(self.temperature_target_value)
        self.temperature_target_minus_button = self._setpoint_compact_button("-", lambda: self._nudge_target(-0.1))
        self.temperature_target_plus_button = self._setpoint_compact_button("+", lambda: self._nudge_target(0.1))
        target_row.addWidget(self.temperature_target_minus_button)
        target_row.addWidget(self.temperature_target_plus_button)
        target_box.addLayout(target_row)
        row.addWidget(target_card)

        self.temperature_heater_value = QLabel("--.- %")
        self.temperature_heater_value.setObjectName("mediumValue")
        control_card = self._plain_card("card", width=330, height=142)
        control_box = QVBoxLayout(control_card)
        control_box.setContentsMargins(18, 14, 18, 14)
        control_box.setSpacing(8)
        control_box.addWidget(self._caption("PID control"))
        control_row = QHBoxLayout()
        self.temperature_start_button = self._button("START", "primaryButton", 176, 54)
        self.temperature_start_button.clicked.connect(self._toggle_pid)
        control_row.addWidget(self.temperature_start_button)
        heater_box = QVBoxLayout()
        heater_box.setSpacing(2)
        heater_box.addWidget(self._small_text("Heater output"))
        heater_box.addWidget(self.temperature_heater_value)
        control_row.addLayout(heater_box)
        control_row.addStretch()
        control_box.addLayout(control_row)
        row.addWidget(control_card)
        row.addStretch()
        layout.addLayout(row)

        graph_card = self._plain_card("card")
        graph_box = QVBoxLayout(graph_card)
        graph_box.setContentsMargins(22, 16, 22, 16)
        graph_box.addWidget(self._title_small("Live temperature · last 5 minutes"))
        self.temperature_plot, _, _ = self._plot(mini=False)
        self.temperature_plot.setFixedHeight(300)
        graph_box.addWidget(self.temperature_plot)
        layout.addWidget(graph_card, 1)
        layout.addStretch()
        return root

    def _build_recipes_page(self) -> QWidget:
        root = QWidget()
        form = Ui_RecipesPage()
        form.setupUi(root)
        self._recipes_form = form

        self.recipe_combo = form.recipe_combo
        self.recipe_name_label = form.recipe_name_label
        self.recipe_step_label = form.recipe_step_label
        self.recipe_progress_label = form.recipe_progress_label
        self.recipe_state_label = form.recipe_state_label
        self.recipe_error_label = form.recipe_error_label
        self.recipe_start_button = form.recipe_start_button
        self.recipe_stop_button = form.recipe_stop_button
        self.recipe_preview = form.recipe_preview
        self.recipe_name_label.setWordWrap(True)
        QScroller.grabGesture(
            self.recipe_preview.viewport(), QScroller.ScrollerGestureType.TouchGesture
        )

        # The shell top bar already holds STOP, the ESP32 state and navigation.
        form.recipes_header.setVisible(False)
        form.recipes_back_button.clicked.connect(self.show_home_page)
        form.recipes_reconnect_button.clicked.connect(self._reconnect)
        form.recipes_global_stop_button.clicked.connect(self._stop)
        self.recipe_start_button.clicked.connect(self._start_recipe)
        self.recipe_stop_button.clicked.connect(self._stop_recipe)

        self._port_labels.append(form.recipes_port_label)
        self._status_pills.append(form.recipes_status_label)
        self._reconnect_buttons.append(form.recipes_reconnect_button)

        for path in self._recipe_store.list_files():
            self.recipe_combo.addItem(path.name, path)
        self.recipe_combo.currentIndexChanged.connect(self._select_recipe)
        self._select_recipe(self.recipe_combo.currentIndex())
        return root

    def _select_recipe(self, index: int) -> None:
        self._selected_recipe = None
        self._show_recipe_progress = False
        self._highlighted_recipe_step = -1
        self.recipe_preview.clear()
        self.recipe_step_label.setText("-")
        self.recipe_progress_label.setText("step 0 / 0")
        if index < 0:
            self.recipe_name_label.setText("-")
            self.recipe_state_label.setText("Stopped")
            self.recipe_error_label.clear()
            return
        path = self.recipe_combo.itemData(index)
        try:
            recipe = self._recipe_store.load(Path(path))
        except (OSError, RecipeValidationError) as exc:
            self.recipe_name_label.setText("-")
            self.recipe_state_label.setText("Error")
            self.recipe_error_label.setText(str(exc))
            self.recipe_start_button.setEnabled(False)
            return
        self._selected_recipe = recipe
        self.recipe_name_label.setText(recipe.name)
        self.recipe_state_label.setText("Stopped")
        self.recipe_error_label.clear()
        self.recipe_preview.setPlainText(
            "\n".join(
                f"{number}. {_describe_recipe_step(step)}"
                for number, step in enumerate(recipe.steps, start=1)
            )
        )

    def _build_thermal_page(self) -> QWidget:
        root, layout = self._page_root()
        body = QHBoxLayout()
        body.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(12)
        self.thermal_graph_card = self._plain_card("card", width=780, height=404)
        graph_box = QVBoxLayout(self.thermal_graph_card)
        graph_box.setContentsMargins(20, 14, 20, 12)
        graph_box.setSpacing(6)
        graph_header = QHBoxLayout()
        graph_header.setSpacing(8)
        self.thermal_trend_caption = self._caption("")
        graph_header.addWidget(self.thermal_trend_caption, 1)
        self.thermal_range_buttons: dict[int, QPushButton] = {}
        for text, span_s, _, _ in TREND_RANGES:
            button = self._button(text, "tabButton", 76, 40)
            button.clicked.connect(lambda _checked=False, span=span_s: self._set_trend_range(span))
            self.thermal_range_buttons[span_s] = button
            graph_header.addWidget(button)
        graph_box.addLayout(graph_header)
        legend = self._small_text(
            '<span style="color:#1f5fbf">━━</span> Measured&nbsp;&nbsp;&nbsp; '
            '<span style="color:#4a5563">╌╌</span> Setpoint&nbsp;&nbsp;&nbsp; '
            '<span style="color:#cfd6de">██</span> Heater output'
        )
        legend_row = QHBoxLayout()
        legend_row.addWidget(legend)
        legend_row.addStretch()
        self.thermal_trend_since = self._small_text("")
        legend_row.addWidget(self.thermal_trend_since)
        graph_box.addLayout(legend_row)
        self.thermal_plot, self.thermal_curve, _ = self._plot(mini=False)
        # Fed by the 24 h trend history, not by the 5 min history of the other graphs.
        self._plot_curves.remove(self.thermal_curve)
        thermal_item = self.thermal_plot.getPlotItem()
        thermal_item.getAxis("left").showLabel(False)
        thermal_item.getAxis("bottom").showLabel(False)
        thermal_item.getAxis("bottom").setStyle(showValues=False)
        self.thermal_heater_plot, self.thermal_heater_curve = self._heater_plot()
        self.thermal_heater_plot.setXLink(self.thermal_plot)
        for plot in (self.thermal_plot, self.thermal_heater_plot):
            plot.getPlotItem().getAxis("left").setWidth(TREND_AXIS_WIDTH_PX)
            plot.getPlotItem().setContentsMargins(0, 0, 16, 0)
        # Let the "−60 min" and "now" labels at both ends overflow the axis by up to 40 px.
        self.thermal_heater_plot.getPlotItem().getAxis("bottom").setStyle(hideOverlappingLabels=40)
        graph_box.addWidget(self.thermal_plot, 1)
        graph_box.addWidget(self.thermal_heater_plot)
        left.addWidget(self.thermal_graph_card)
        self._trend_drawn_at: float | None = None
        self._set_trend_range(TREND_RANGES[0][1])

        diagnostics = QHBoxLayout()
        diagnostics.setSpacing(12)
        self.thermal_sensor = QLabel("--")
        self.thermal_fault = QLabel("--")
        self.thermal_gpio = QLabel("--")
        self.thermal_error = QLabel("--")
        for caption, widget, detail in (
            ("THERMOCOUPLE", self.thermal_sensor, "MAX31856, type K"),
            ("FAULT FLAG", self.thermal_fault, "MAX31856 fault register"),
            ("HEATER GPIO14", self.thermal_gpio, "MOSFET gate"),
            ("LAST ERROR", self.thermal_error, "Reported by the ESP32"),
        ):
            widget.setObjectName("footerValue")
            widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            card = self._plain_card("card", 186, 100)
            box = QVBoxLayout(card)
            box.setContentsMargins(14, 10, 14, 10)
            box.setSpacing(2)
            box.addWidget(self._caption(caption))
            box.addWidget(widget)
            box.addWidget(self._tiny_text(detail))
            diagnostics.addWidget(card)
        left.addLayout(diagnostics)
        body.addLayout(left)

        right = QVBoxLayout()
        right.setSpacing(12)
        self.thermal_hero_card = self._plain_card("card", width=456, height=324)
        hero_box = QVBoxLayout(self.thermal_hero_card)
        hero_box.setContentsMargins(20, 14, 20, 14)
        hero_box.setSpacing(6)
        line = QHBoxLayout()
        line.addWidget(self._caption("PID CONTROL"))
        line.addStretch()
        self.thermal_mode_small = QLabel("IDLE")
        self.thermal_mode_small.setObjectName("chipNeutral")
        line.addWidget(self.thermal_mode_small)
        hero_box.addLayout(line)

        measured = QHBoxLayout()
        measured.setSpacing(12)
        self.thermal_temp_value = QLabel("--.- °C")
        self.thermal_temp_value.setObjectName("detailTempValue")
        measured.addWidget(self.thermal_temp_value)
        measured.addStretch()
        self.thermal_thermo_dot = self._status_dot()
        self.thermal_thermo_label = self._small_text("Thermocouple --")
        measured.addWidget(self.thermal_thermo_dot)
        measured.addWidget(self.thermal_thermo_label)
        hero_box.addLayout(measured)

        heater = QHBoxLayout()
        heater.setSpacing(10)
        heater.addWidget(self._small_text("Heater"))
        self.thermal_heater_value = QLabel("--.- %")
        self.thermal_heater_value.setObjectName("metricValue")
        self.thermal_heater_bar = self._progress()
        heater.addWidget(self.thermal_heater_value)
        heater.addWidget(self.thermal_heater_bar, 1)
        hero_box.addLayout(heater)

        hero_box.addWidget(self._caption("SETPOINT"))
        setpoint = QHBoxLayout()
        setpoint.setSpacing(8)
        self.thermal_target_minus_button = self._setpoint_compact_button("-", lambda: self._nudge_target(-0.1))
        self.thermal_target_plus_button = self._setpoint_compact_button("+", lambda: self._nudge_target(0.1))
        self.thermal_setpoint_value = QLabel("--.-- °C")
        self.thermal_setpoint_value.setObjectName("mediumValue")
        self.thermal_setpoint_value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        setpoint.addWidget(self.thermal_target_minus_button)
        setpoint.addWidget(self.thermal_setpoint_value, 1)
        setpoint.addWidget(self.thermal_target_plus_button)
        hero_box.addLayout(setpoint)
        self.thermal_limits_label = self._tiny_text("Step 0.1 °C")
        hero_box.addWidget(self.thermal_limits_label)
        hero_box.addStretch()
        self.thermal_start_button = self._button("START", "primaryButton", 416, 52)
        self.thermal_start_button.clicked.connect(self._toggle_pid)
        hero_box.addWidget(self.thermal_start_button)
        right.addWidget(self.thermal_hero_card)

        self.pid_card = self._plain_card("card", width=456, height=180)
        pid_box = QVBoxLayout(self.pid_card)
        pid_box.setContentsMargins(20, 12, 20, 12)
        pid_box.setSpacing(2)
        pid_box.addWidget(self._caption("PID PARAMETERS (FROM ESP32)"))
        pid_grid = QGridLayout()
        pid_grid.setHorizontalSpacing(16)
        pid_grid.setVerticalSpacing(0)
        self.pid_value_labels: dict[str, QLabel] = {}
        for index, (key, label) in enumerate(
            (
                ("kp", "Kp"),
                ("ki", "Ki"),
                ("kd", "Kd"),
                ("integral", "PID integral"),
                ("pid_limit", "PID limit"),
                ("power_limit", "Power limit"),
                ("safety_limit", "Safety limit"),
            )
        ):
            name = QLabel(label)
            name.setObjectName("pidName")
            value = QLabel("--")
            value.setObjectName("pidValue")
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.pid_value_labels[key] = value
            row, column = index % 4, (index // 4) * 2
            pid_grid.addWidget(name, row, column)
            pid_grid.addWidget(value, row, column + 1)
        pid_grid.setColumnStretch(1, 1)
        pid_grid.setColumnStretch(3, 1)
        pid_box.addLayout(pid_grid)
        pid_box.addStretch()
        self.pid_values = QLabel()
        right.addWidget(self.pid_card)
        body.addLayout(right)
        layout.addLayout(body)
        layout.addStretch()
        return root

    def _build_pump_page(self) -> QWidget:
        root, layout = self._page_root()
        body = QHBoxLayout()
        body.setSpacing(12)

        self.pump_control_card = self._plain_card("card", width=740, height=516)
        box = QVBoxLayout(self.pump_control_card)
        box.setContentsMargins(24, 16, 24, 16)
        box.setSpacing(10)
        header = QHBoxLayout()
        header.addWidget(self._caption("SPEED SETPOINT"))
        header.addStretch()
        header.addWidget(self._small_text("Longer T100 / WX10 · RS485"))
        box.addLayout(header)
        box.addWidget(self._small_text("Signed RPM: + clockwise, − counter-clockwise"))
        self.pump_target_rpm = QLabel("+50.0 RPM")
        self.pump_target_rpm.setObjectName("hugeValue")
        box.addWidget(self.pump_target_rpm)

        self.pump_slider = QSlider(Qt.Horizontal)
        self.pump_slider.setObjectName("rpmSlider")
        self.pump_slider.setRange(-100, 100)
        self.pump_slider.setValue(50)
        self.pump_slider.setMinimumHeight(52)
        self.pump_slider.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.pump_slider.sliderPressed.connect(self._begin_pump_slider_gesture)
        self.pump_slider.valueChanged.connect(self._pump_slider_value_changed)
        self.pump_slider.sliderReleased.connect(self._end_pump_slider_gesture)
        box.addWidget(self.pump_slider)
        scale = QHBoxLayout()
        scale.addWidget(self._tiny_text("−100 RPM"))
        scale.addStretch()
        scale.addWidget(self._tiny_text("0"))
        scale.addStretch()
        scale.addWidget(self._tiny_text("+100 RPM"))
        box.addLayout(scale)

        steps = QHBoxLayout()
        steps.setSpacing(12)
        self.pump_minus_button = self._button("-", "rpmStepButton", 104, 72)
        self.pump_plus_button = self._button("+", "rpmStepButton", 104, 72)
        self.pump_spin = QDoubleSpinBox()
        self.pump_spin.setObjectName("rpmSpinBox")
        self.pump_spin.setFixedSize(230, 72)
        self.pump_spin.setRange(-100.0, 100.0)
        self.pump_spin.setDecimals(1)
        self.pump_spin.setSingleStep(0.1)
        self.pump_spin.setSuffix(" RPM")
        self.pump_spin.setValue(50.0)
        self.pump_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.pump_spin.editingFinished.connect(self._commit_pump_spin)
        self.pump_minus_button.clicked.connect(lambda: self._nudge_pump_target(-1))
        self.pump_plus_button.clicked.connect(lambda: self._nudge_pump_target(1))
        steps.addWidget(self.pump_minus_button)
        steps.addWidget(self.pump_spin)
        steps.addWidget(self.pump_plus_button)
        steps.addStretch()
        box.addLayout(steps)
        box.addStretch()

        actions = QHBoxLayout()
        actions.setSpacing(12)
        for attribute, text, name, handler in (
            ("pump_start_button", "START PUMP", "primaryButton", self._start_pump),
            ("pump_stop_button", "STOP PUMP", "stopButtonSmall", self._stop_pump),
            ("pump_prime_button", "PRIME", "secondaryButton", self._prime_pump),
        ):
            width = 220 if attribute != "pump_prime_button" else 180
            button = self._button(text, name, width, 72)
            button.clicked.connect(handler)
            setattr(self, attribute, button)
            actions.addWidget(button)
        actions.addStretch()
        box.addLayout(actions)
        body.addWidget(self.pump_control_card)

        self.pump_status_card = self._plain_card("card", width=496, height=516)
        status_box = QVBoxLayout(self.pump_status_card)
        status_box.setContentsMargins(20, 16, 20, 16)
        status_box.setSpacing(8)
        status = QHBoxLayout()
        status.addWidget(self._caption("PUMP STATUS"))
        status.addStretch()
        self.pump_dot = self._status_dot()
        self.pump_status = self._small_text("Stopped")
        status.addWidget(self.pump_dot)
        status.addWidget(self.pump_status)
        status_box.addLayout(status)
        status_box.addWidget(self._caption("REPORTED SPEED"))
        self.pump_actual_rpm = QLabel("0 RPM")
        self.pump_actual_rpm.setObjectName("mediumValue")
        status_box.addWidget(self.pump_actual_rpm)
        self.pump_info = QLabel()
        self.pump_info.setObjectName("infoText")
        self.pump_info.setWordWrap(True)
        self.pump_info.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        status_box.addWidget(self.pump_info, 1)
        body.addWidget(self.pump_status_card)
        layout.addLayout(body)
        layout.addStretch()
        return root

    def _build_timelapse_page(self) -> QWidget:
        root, layout = self._page_root()

        tab_row = QHBoxLayout()
        tab_row.setSpacing(10)
        self.timelapse_acquisition_tab = self._button("ACQUISITION", "tabButtonActive", 168, 46)
        self.timelapse_test_tab = self._button("TEST PHOTO", "tabButton", 168, 46)
        self.timelapse_acquisition_tab.clicked.connect(lambda: self._show_timelapse_tab(0))
        self.timelapse_test_tab.clicked.connect(lambda: self._show_timelapse_tab(1))
        self.start_timelapse_button = self._button("START TIMELAPSE", "primaryButton", 206, 46)
        self.start_timelapse_button.clicked.connect(self._start_timelapse)
        self.stop_timelapse_button = self._button("STOP TIMELAPSE", "stopButtonSmall", 206, 46)
        self.stop_timelapse_button.clicked.connect(self._stop_timelapse)
        tab_row.addWidget(self.timelapse_acquisition_tab)
        tab_row.addWidget(self.timelapse_test_tab)
        tab_row.addWidget(self.start_timelapse_button)
        tab_row.addWidget(self.stop_timelapse_button)
        self.timelapse_error = QLabel("")
        self.timelapse_error.setObjectName("infoText")
        self.timelapse_error.setWordWrap(True)
        self.timelapse_error.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tab_row.addWidget(self.timelapse_error, 1)
        layout.addLayout(tab_row)

        self.timelapse_stack = QStackedWidget()
        self.timelapse_stack.addWidget(self._build_timelapse_acquisition_tab())
        self.timelapse_stack.addWidget(self._build_timelapse_test_tab())
        layout.addWidget(self.timelapse_stack, 1)
        return root

    def _build_timelapse_acquisition_tab(self) -> QWidget:
        root = QWidget()
        body = QHBoxLayout(root)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)

        self.timelapse_acquisition_card = self._plain_card("card", width=618, height=458)
        box = QVBoxLayout(self.timelapse_acquisition_card)
        box.setContentsMargins(20, 14, 20, 14)
        box.setSpacing(8)
        settings_header = QHBoxLayout()
        settings_header.addWidget(self._caption("SETTINGS"))
        settings_header.addStretch()
        settings_header.addWidget(self._small_text("Locked while the timelapse runs"))
        box.addLayout(settings_header)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        self.storage_combo = QComboBox()
        self.storage_combo.addItem("Internal Raspberry Pi", "internal")
        self.storage_combo.addItem("External disk", "external")
        self.storage_combo.currentIndexChanged.connect(self._refresh_timelapse_storage)
        grid.addWidget(self._small_text("Storage"), 0, 0)
        grid.addWidget(self.storage_combo, 0, 1, 1, 2)

        self.interval_spin = QSpinBox()
        self.interval_spin.setObjectName("touchSpinBox")
        self.interval_spin.setRange(1, 86400)
        self.interval_spin.setValue(10)
        self.interval_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.interval_unit = QComboBox()
        self.interval_unit.addItem("seconds", 1)
        self.interval_unit.addItem("minutes", 60)
        self.interval_spin.valueChanged.connect(self._timelapse_form_changed)
        self.interval_unit.currentIndexChanged.connect(self._timelapse_form_changed)
        interval_control = QHBoxLayout()
        interval_control.setSpacing(8)
        self.interval_minus_button = self._button("-", "fieldStepButton", 56, 44)
        self.interval_plus_button = self._button("+", "fieldStepButton", 56, 44)
        self.interval_minus_button.clicked.connect(lambda: self._nudge_numeric_field(self.interval_spin, -1))
        self.interval_plus_button.clicked.connect(lambda: self._nudge_numeric_field(self.interval_spin, 1))
        interval_control.addWidget(self.interval_minus_button)
        interval_control.addWidget(self.interval_spin)
        interval_control.addWidget(self.interval_plus_button)
        interval_control.addWidget(self.interval_unit)
        grid.addWidget(self._small_text("Interval"), 1, 0)
        grid.addLayout(interval_control, 1, 1, 1, 2)

        self.timelapse_brightness_spin = QSpinBox()
        self.timelapse_brightness_spin.setObjectName("touchSpinBox")
        self.timelapse_brightness_spin.setRange(0, 100)
        self.timelapse_brightness_spin.setSuffix(" %")
        self.timelapse_brightness_spin.setValue(80)
        self.timelapse_brightness_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.timelapse_brightness_spin.valueChanged.connect(
            lambda value: self._set_timelapse_brightness_value(value, send_to_esp32=False)
        )
        brightness_control = QHBoxLayout()
        brightness_control.setSpacing(8)
        self.timelapse_brightness_minus_button = self._button("-", "fieldStepButton", 56, 44)
        self.timelapse_brightness_plus_button = self._button("+", "fieldStepButton", 56, 44)
        self.timelapse_brightness_minus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.timelapse_brightness_spin, -1)
        )
        self.timelapse_brightness_plus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.timelapse_brightness_spin, 1)
        )
        brightness_control.addWidget(self.timelapse_brightness_minus_button)
        brightness_control.addWidget(self.timelapse_brightness_spin)
        brightness_control.addWidget(self.timelapse_brightness_plus_button)
        grid.addWidget(self._small_text("NeoPixel power"), 2, 0)
        grid.addLayout(brightness_control, 2, 1, 1, 2)

        self.light_stabilization_spin = QSpinBox()
        self.light_stabilization_spin.setObjectName("touchSpinBox")
        self.light_stabilization_spin.setRange(0, 60000)
        self.light_stabilization_spin.setSingleStep(100)
        self.light_stabilization_spin.setSuffix(" ms")
        self.light_stabilization_spin.setValue(2500)
        self.light_stabilization_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.light_stabilization_spin.valueChanged.connect(self._timelapse_form_changed)
        light_stabilization_control = QHBoxLayout()
        light_stabilization_control.setSpacing(8)
        self.light_stabilization_minus_button = self._button("-", "fieldStepButton", 56, 44)
        self.light_stabilization_plus_button = self._button("+", "fieldStepButton", 56, 44)
        self.light_stabilization_minus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.light_stabilization_spin, -100)
        )
        self.light_stabilization_plus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.light_stabilization_spin, 100)
        )
        light_stabilization_control.addWidget(self.light_stabilization_minus_button)
        light_stabilization_control.addWidget(self.light_stabilization_spin)
        light_stabilization_control.addWidget(self.light_stabilization_plus_button)
        grid.addWidget(self._small_text("LED warm-up (ms)"), 3, 0)
        grid.addLayout(light_stabilization_control, 3, 1, 1, 2)

        self.total_duration_spin = QSpinBox()
        self.total_duration_spin.setObjectName("touchSpinBox")
        self.total_duration_spin.setRange(1, 10080)
        self.total_duration_spin.setSuffix(" min")
        self.total_duration_spin.setValue(60)
        self.total_duration_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.total_duration_spin.valueChanged.connect(self._timelapse_form_changed)
        self.infinite_check = QCheckBox("Infinite")
        self.infinite_check.toggled.connect(self._toggle_infinite)
        total_duration_control = QHBoxLayout()
        total_duration_control.setSpacing(8)
        self.total_duration_minus_button = self._button("-", "fieldStepButton", 56, 44)
        self.total_duration_plus_button = self._button("+", "fieldStepButton", 56, 44)
        self.total_duration_minus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.total_duration_spin, -1)
        )
        self.total_duration_plus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.total_duration_spin, 1)
        )
        total_duration_control.addWidget(self.total_duration_minus_button)
        total_duration_control.addWidget(self.total_duration_spin)
        total_duration_control.addWidget(self.total_duration_plus_button)
        grid.addWidget(self._small_text("Total duration"), 4, 0)
        grid.addLayout(total_duration_control, 4, 1)
        grid.addWidget(self.infinite_check, 4, 2)
        grid.setColumnStretch(1, 1)
        box.addLayout(grid)

        self.timelapse_path = QLabel("")
        self.timelapse_path.setObjectName("infoText")
        self.timelapse_path.setWordWrap(True)
        self.timelapse_path.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        box.addStretch()
        box.addWidget(self.timelapse_path)

        body.addWidget(self.timelapse_acquisition_card)

        self.timelapse_status_card = self._plain_card("card", width=618, height=458)
        status_box = QVBoxLayout(self.timelapse_status_card)
        status_box.setContentsMargins(20, 14, 20, 14)
        status_box.setSpacing(8)
        status_box.addWidget(self._caption("ACQUISITION"))
        metrics = QGridLayout()
        metrics.setHorizontalSpacing(24)
        metrics.setVerticalSpacing(2)
        self.timelapse_status = QLabel("Stopped")
        self.timelapse_status.setObjectName("mediumValue")
        self.timelapse_frames = QLabel("0")
        self.timelapse_frames.setObjectName("mediumValue")
        self.timelapse_free = QLabel("--")
        self.timelapse_free.setObjectName("footerValue")
        self.timelapse_estimate = QLabel("--")
        self.timelapse_estimate.setObjectName("footerValue")
        for index, (label, widget) in enumerate(
            (
                ("STATUS", self.timelapse_status),
                ("IMAGES", self.timelapse_frames),
                ("DISK FREE", self.timelapse_free),
                ("ESTIMATE", self.timelapse_estimate),
            )
        ):
            row, column = (index // 2) * 2, index % 2
            metrics.addWidget(self._caption(label), row, column)
            metrics.addWidget(widget, row + 1, column)
        metrics.setColumnStretch(0, 1)
        metrics.setColumnStretch(1, 1)
        status_box.addLayout(metrics)
        status_box.addSpacing(6)

        last = QHBoxLayout()
        last.setSpacing(16)
        self.timelapse_last_preview = self._camera_view("No image", "cameraPreview")
        self.timelapse_last_preview.setFixedSize(*self.CAMERA_LAST_IMAGE_SIZE)
        last.addWidget(self.timelapse_last_preview, 0, Qt.AlignmentFlag.AlignTop)
        last_text = QVBoxLayout()
        last_text.setSpacing(4)
        last_text.addWidget(self._caption("LATEST IMAGE"))
        self.timelapse_last_file = QLabel("Last file: -")
        self.timelapse_last_file.setObjectName("smallText")
        self.timelapse_last_file.setWordWrap(True)
        self.timelapse_last_file.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        last_text.addWidget(self.timelapse_last_file)
        last_text.addStretch()
        last.addLayout(last_text, 1)
        status_box.addLayout(last)
        status_box.addStretch()
        body.addWidget(self.timelapse_status_card)
        return root

    def _build_timelapse_test_tab(self) -> QWidget:
        root = QWidget()
        body = QHBoxLayout(root)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(16)

        self.test_photo_controls_card = self._plain_card("card", width=440, height=460)
        controls = QVBoxLayout(self.test_photo_controls_card)
        controls.setContentsMargins(20, 12, 20, 12)
        controls.setSpacing(5)
        controls.addWidget(self._caption_large("Test photo"))

        live_controls = QHBoxLayout()
        self.start_live_button = self._button("START LIVE", "okButton", 190, 46)
        self.stop_live_button = self._button("STOP LIVE", "secondaryButton", 190, 46)
        self.start_live_button.clicked.connect(self._start_live_video)
        self.stop_live_button.clicked.connect(self._stop_live_video)
        live_controls.addWidget(self.start_live_button)
        live_controls.addWidget(self.stop_live_button)
        controls.addLayout(live_controls)

        self.test_record_video_check = QCheckBox("Record video")
        self.test_record_video_check.toggled.connect(self._set_record_video_enabled)
        self.test_video_storage_combo = self._video_storage_combo()
        self.test_video_storage_combo.currentIndexChanged.connect(self._set_video_storage_from_test)
        video_controls = QHBoxLayout()
        video_controls.setSpacing(8)
        video_controls.addWidget(self.test_record_video_check)
        video_controls.addWidget(self.test_video_storage_combo, 1)
        controls.addLayout(video_controls)
        self.test_video_status = QLabel("Video: display only")
        self.test_video_status.setObjectName("tinyText")
        self.test_video_status.setWordWrap(True)
        controls.addWidget(self.test_video_status)

        controls.addWidget(self._small_text("NeoPixel"))
        self.test_neopixel_status = QLabel("NeoPixel ON")
        self.test_neopixel_status.setObjectName("footerValue")
        controls.addWidget(self.test_neopixel_status)
        neo_buttons = QHBoxLayout()
        self.test_neopixel_on_button = self._button("ON", "okButton", 190, 44)
        self.test_neopixel_off_button = self._button("OFF", "secondaryButton", 190, 44)
        self.test_neopixel_on_button.clicked.connect(lambda: self._set_neopixel_enabled(True))
        self.test_neopixel_off_button.clicked.connect(lambda: self._set_neopixel_enabled(False))
        neo_buttons.addWidget(self.test_neopixel_on_button)
        neo_buttons.addWidget(self.test_neopixel_off_button)
        controls.addLayout(neo_buttons)
        self.test_keep_neopixel_on_check = QCheckBox("Keep NeoPixel On")
        self.test_keep_neopixel_on_check.toggled.connect(self._set_neopixel_keep_on)
        controls.addWidget(self.test_keep_neopixel_on_check)

        self.test_brightness_spin = QSpinBox()
        self.test_brightness_spin.setObjectName("touchSpinBox")
        self.test_brightness_spin.setRange(0, 100)
        self.test_brightness_spin.setSuffix(" %")
        self.test_brightness_spin.setValue(80)
        self.test_brightness_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.test_brightness_spin.valueChanged.connect(
            lambda value: self._set_timelapse_brightness_value(value, send_to_esp32=True)
        )
        test_brightness_control = QHBoxLayout()
        test_brightness_control.setSpacing(8)
        self.test_brightness_minus_button = self._button("-", "fieldStepButton", 78, 44)
        self.test_brightness_plus_button = self._button("+", "fieldStepButton", 78, 44)
        self.test_brightness_minus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.test_brightness_spin, -1)
        )
        self.test_brightness_plus_button.clicked.connect(
            lambda: self._nudge_numeric_field(self.test_brightness_spin, 1)
        )
        test_brightness_control.addWidget(self.test_brightness_minus_button)
        test_brightness_control.addWidget(self.test_brightness_spin, 1)
        test_brightness_control.addWidget(self.test_brightness_plus_button)
        controls.addWidget(self._small_text("Intensity"))
        controls.addLayout(test_brightness_control)

        self.test_capture_button = self._button("TEST CAPTURE", "primaryButton", 400, 48)
        self.test_capture_button.clicked.connect(self._test_capture)
        controls.addWidget(self.test_capture_button)
        body.addWidget(self.test_photo_controls_card)

        self.test_photo_preview_card = self._plain_card("card", width=540, height=440)
        preview_box = QVBoxLayout(self.test_photo_preview_card)
        preview_box.setContentsMargins(18, 18, 18, 18)
        preview_box.setSpacing(8)
        preview_header = QHBoxLayout()
        preview_header.addWidget(self._caption_large("Camera preview"))
        preview_header.addStretch()
        self.timelapse_camera_badge = QLabel("No image")
        self.timelapse_camera_badge.setObjectName("previewBadge")
        preview_header.addWidget(self.timelapse_camera_badge)
        preview_box.addLayout(preview_header)
        self.timelapse_live_preview = self._camera_view("Live video stopped", "cameraPreview")
        self.timelapse_live_preview.setFixedSize(*self.CAMERA_TEST_PREVIEW_SIZE)
        preview_box.addWidget(self.timelapse_live_preview, 1, Qt.AlignCenter)
        body.addWidget(self.test_photo_preview_card)
        body.addStretch()
        return root

    def _show_timelapse_tab(self, index: int) -> None:
        self.timelapse_stack.setCurrentIndex(index)
        self._set_object_name(
            self.timelapse_acquisition_tab,
            "tabButtonActive" if index == 0 else "tabButton",
        )
        self._set_object_name(
            self.timelapse_test_tab,
            "tabButtonActive" if index == 1 else "tabButton",
        )

    def _build_camera_page(self) -> QWidget:
        root, layout = self._page_root()
        body = QHBoxLayout()
        body.setSpacing(12)

        self.camera_preview = self._camera_view("USB camera not connected", "cameraFullPreview", zoomable=True)
        self.camera_preview.setFixedSize(*self.CAMERA_FULL_PREVIEW_SIZE)
        body.addWidget(self.camera_preview, 0, Qt.AlignTop)

        column = QVBoxLayout()
        column.setSpacing(12)

        live_card, live_box = self._camera_card("LIVE VIDEO")
        self.camera_preview_badge = QLabel("No image")
        self.camera_preview_badge.setObjectName("previewBadge")
        live_box.itemAt(0).layout().addWidget(self.camera_preview_badge)
        live = QHBoxLayout()
        live.setSpacing(8)
        self.camera_start_live_button = self._button("START LIVE", "okButton", 180, 56)
        self.camera_stop_live_button = self._button("STOP LIVE", "secondaryButton", 180, 56)
        self.camera_start_live_button.clicked.connect(self._start_live_video)
        self.camera_stop_live_button.clicked.connect(self._stop_live_video)
        live.addWidget(self.camera_start_live_button)
        live.addWidget(self.camera_stop_live_button)
        live.addStretch()
        live_box.addLayout(live)
        zoom = QHBoxLayout()
        zoom.setSpacing(8)
        zoom.addWidget(self._small_text("Zoom"))
        zoom.addStretch()
        self.camera_zoom_out_button = self._button("-", "smallDarkButton", 56, 48)
        self.camera_zoom_in_button = self._button("+", "smallDarkButton", 56, 48)
        self.camera_zoom_label = QLabel("100%")
        self.camera_zoom_label.setObjectName("previewBadge")
        self.camera_zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.camera_zoom_label.setFixedWidth(72)
        self.camera_zoom_out_button.clicked.connect(self._zoom_camera_out)
        self.camera_zoom_in_button.clicked.connect(self._zoom_camera_in)
        zoom.addWidget(self.camera_zoom_out_button)
        zoom.addWidget(self.camera_zoom_label)
        zoom.addWidget(self.camera_zoom_in_button)
        live_box.addLayout(zoom)
        column.addWidget(live_card)

        video_card, video_box = self._camera_card("VIDEO RECORDING")
        self.camera_record_video_check = QCheckBox("Record video")
        self.camera_record_video_check.toggled.connect(self._set_record_video_enabled)
        self.camera_video_storage_combo = self._video_storage_combo()
        self.camera_video_storage_combo.currentIndexChanged.connect(self._set_video_storage_from_camera)
        self.camera_video_status = QLabel("Video: display only")
        self.camera_video_status.setObjectName("tinyText")
        self.camera_video_status.setWordWrap(True)
        self.camera_video_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        record = QHBoxLayout()
        record.setSpacing(12)
        record.addWidget(self.camera_record_video_check)
        record.addWidget(self.camera_video_storage_combo, 1)
        video_box.addLayout(record)
        video_box.addWidget(self.camera_video_status)
        column.addWidget(video_card)

        light_card, light_box = self._camera_card("LIGHTING (NEOPIXEL)")
        light = QHBoxLayout()
        light.setSpacing(8)
        self.camera_neopixel_on_button = self._button("LED ON", "okButton", 180, 56)
        self.camera_neopixel_off_button = self._button("LED OFF", "secondaryButton", 180, 56)
        self.camera_neopixel_on_button.clicked.connect(
            lambda: self._set_neopixel_enabled(True)
        )
        self.camera_neopixel_off_button.clicked.connect(
            lambda: self._set_neopixel_enabled(False)
        )
        light.addWidget(self.camera_neopixel_on_button)
        light.addWidget(self.camera_neopixel_off_button)
        light.addStretch()
        light_box.addLayout(light)
        self.camera_keep_neopixel_on_check = QCheckBox("Keep NeoPixel On")
        self.camera_keep_neopixel_on_check.toggled.connect(
            self._set_neopixel_keep_on
        )
        light_box.addWidget(self.camera_keep_neopixel_on_check)
        column.addWidget(light_card)
        column.addStretch()
        body.addLayout(column, 1)
        layout.addLayout(body)
        return root

    def _camera_card(self, caption: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(20, 14, 20, 14)
        box.setSpacing(10)
        header = QHBoxLayout()
        header.addWidget(self._caption(caption))
        header.addStretch()
        box.addLayout(header)
        return card, box

    def _page_root(self) -> tuple[QWidget, QVBoxLayout]:
        root = QWidget()
        root.setObjectName("appRoot")
        layout = QVBoxLayout(root)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(8)
        return root, layout

    def _show_maintenance_dialog(self) -> None:
        if self._maintenance_dialog is not None:
            self._maintenance_dialog.raise_()
            self._maintenance_dialog.activateWindow()
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Maintenance")
        dialog.setModal(True)
        dialog.setFixedSize(500, 330)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(42, 30, 42, 30)
        layout.setSpacing(16)

        title = QLabel("MAINTENANCE")
        title.setObjectName("pageTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        display_text = "EXIT FULLSCREEN" if self.isFullScreen() else "ENTER FULLSCREEN"
        self.maintenance_display_button = self._button(
            display_text,
            "secondaryButton",
            360,
            60,
        )
        self.maintenance_quit_button = self._button(
            "QUIT APPLICATION",
            "stopButtonSmall",
            360,
            60,
        )
        self.maintenance_cancel_button = self._button(
            "CANCEL",
            "secondaryButton",
            360,
            60,
        )
        self.maintenance_display_button.clicked.connect(self._toggle_window_mode)
        self.maintenance_quit_button.clicked.connect(self._quit_application)
        self.maintenance_cancel_button.clicked.connect(dialog.reject)

        layout.addWidget(self.maintenance_display_button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.maintenance_quit_button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.maintenance_cancel_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self._maintenance_dialog = dialog
        dialog.finished.connect(
            lambda _result, current=dialog: self._maintenance_dialog_finished(current)
        )
        dialog.open()

    def _maintenance_dialog_finished(self, dialog: QDialog) -> None:
        if self._maintenance_dialog is dialog:
            self._maintenance_dialog = None

    def _toggle_window_mode(self) -> None:
        dialog = self._maintenance_dialog
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()
        if dialog is not None:
            dialog.accept()

    def _quit_application(self) -> None:
        dialog = self._maintenance_dialog
        if dialog is not None:
            dialog.accept()
        self.setEnabled(False)
        self.timer.stop()
        self._run_close_action(
            "Recipe cancellation",
            lambda: self.controller.cancel_recipe("Application closing"),
        )
        requires_session = bool(
            getattr(self.controller.client, "requires_active_session", False)
        )
        session_ready = self.controller.state.session_state == "READY"
        if self.controller.state.connected and (not requires_session or session_ready):
            self._run_close_action("Global STOP", self.controller.stop)
        self.close()

    def _run_close_action(self, label: str, action) -> None:
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - closing must always continue
            LOGGER.exception("%s failed during close", label)
            self.controller.logs.append(f"{label} failed during close: {exc}")

    def _clickable_card(self, object_name: str, width: int, height: int) -> ClickableCard:
        card = ClickableCard()
        card.setObjectName(object_name)
        card.setCursor(Qt.PointingHandCursor)
        card.setFixedSize(width, height)
        return card

    def _plain_card(self, object_name: str, width: int | None = None, height: int | None = None) -> QFrame:
        card = QFrame()
        card.setObjectName(object_name)
        if width is not None:
            card.setFixedWidth(width)
        if height is not None:
            card.setFixedHeight(height)
        return card

    def _card(
        self,
        object_name: str,
        top_widgets: list[QWidget],
        body_widgets: list[QWidget],
        width: int,
        height: int,
    ) -> QFrame:
        card = self._plain_card(object_name, width, height)
        box = QVBoxLayout(card)
        box.setContentsMargins(18, 14, 18, 14)
        top = QHBoxLayout()
        for widget in top_widgets:
            top.addWidget(widget)
        top.addStretch()
        box.addLayout(top)
        for widget in body_widgets:
            box.addWidget(widget)
        return card

    def _metric_card(self, caption: str, widget: QLabel, width: int, height: int) -> QFrame:
        card = self._plain_card("card", width, height)
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 10, 14, 10)
        box.setSpacing(2)
        box.addWidget(self._caption(caption))
        box.addWidget(widget)
        return card

    def _button(self, text: str, object_name: str, width: int, height: int) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(object_name)
        button.setFixedSize(width, height)
        return button

    def _small_button(self, text: str, handler) -> QPushButton:
        button = self._button(text, "smallDarkButton", 58, 46)
        button.clicked.connect(handler)
        return button

    def _setpoint_button(self, text: str, handler) -> QPushButton:
        button = self._button(text, "setpointButton", 78, 58)
        button.clicked.connect(handler)
        return button

    def _setpoint_compact_button(self, text: str, handler) -> QPushButton:
        button = self._button(text, "setpointButtonCompact", 58, 52)
        button.clicked.connect(handler)
        return button

    def _caption(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("caption")
        return label

    def _caption_large(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("captionLarge")
        return label

    def _small_text(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("smallText")
        return label

    def _tiny_text(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("tinyText")
        return label

    def _title_small(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("sectionTitle")
        return label

    def _status_dot(self) -> QFrame:
        dot = QFrame()
        dot.setObjectName("statusDotOff")
        dot.setFixedSize(12, 12)
        return dot

    def _progress(self) -> QProgressBar:
        progress = QProgressBar()
        progress.setRange(0, 100)
        progress.setTextVisible(False)
        progress.setFixedHeight(14)
        return progress

    def _plot(self, mini: bool) -> tuple[pg.PlotWidget, pg.PlotDataItem, pg.InfiniteLine]:
        plot = pg.PlotWidget()
        plot.setBackground("#ffffff")
        plot.setMouseEnabled(x=False, y=False)
        plot.setMenuEnabled(False)
        plot.hideButtons()
        plot.showGrid(x=True, y=True, alpha=0.12 if mini else 0.18)
        if mini:
            plot.getPlotItem().hideAxis("bottom")
        else:
            plot.setLabel("left", "Temperature", units="°C")
            plot.setLabel("bottom", "Time", units="s")
        plot.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        curve = plot.plot([], [], pen=pg.mkPen("#1f5fbf", width=3))
        target = pg.InfiniteLine(
            pos=self._manual_target_c,
            angle=0,
            movable=False,
            pen=pg.mkPen("#4a5563", width=1.5, style=Qt.PenStyle.DashLine),
        )
        plot.addItem(target)
        self._plot_curves.append(curve)
        self._target_lines.append(target)
        return plot, curve, target

    def _heater_plot(self) -> tuple[pg.PlotWidget, pg.PlotDataItem]:
        plot = pg.PlotWidget()
        plot.setBackground("#ffffff")
        plot.setMouseEnabled(x=False, y=False)
        plot.setMenuEnabled(False)
        plot.hideButtons()
        # No grid here: pyqtgraph ignores hideOverlappingLabels on an axis that draws a grid.
        plot.setFixedHeight(88)
        plot.setYRange(-3, 106, padding=0)
        plot.getPlotItem().getAxis("left").setTicks([[(0, "0 %"), (100, "100 %")]])
        curve = plot.plot([], [], pen=pg.mkPen("#9aa5b1", width=1), fillLevel=0, brush=pg.mkBrush("#cfd6de"))
        return plot, curve

    def _set_trend_range(self, span_s: int) -> None:
        self._trend_span_s = span_s
        for button_span, button in self.thermal_range_buttons.items():
            self._set_object_name(button, "tabButtonActive" if button_span == span_s else "tabButton")
        _, _, step_s, caption = next(item for item in TREND_RANGES if item[1] == span_s)
        self.thermal_trend_caption.setText(f"TEMPERATURE AND HEATER OUTPUT · {caption}")
        ticks = [(-ago_s / 60, _ago_text(ago_s)) for ago_s in range(span_s, -1, -step_s)]
        for plot in (self.thermal_plot, self.thermal_heater_plot):
            plot.getPlotItem().getAxis("bottom").setTicks([ticks])
        # A 1 % margin keeps the end ticks inside the view, so their labels are drawn.
        self.thermal_plot.setXRange(-span_s / 60, 0, padding=0.01)
        self._trend_drawn_at = None

    def _render_trend(self, state: AppState) -> None:
        """Redraw at most once per trend sample, and only while the Thermal page shows."""
        now = time.monotonic()
        if self.pages.currentIndex() != self.PAGE_THERMAL:
            return
        if self._trend_drawn_at is not None and now - self._trend_drawn_at < TREND_PERIOD_S:
            return
        self._trend_drawn_at = now
        xs, temps, heater = _trend_series(state.trend_history, now, self._trend_span_s)
        self.thermal_curve.setData(xs, temps, connect="finite")
        self.thermal_heater_curve.setData(xs, heater)
        trend = state.trend_history
        # The trend starts with the app; say so when it does not fill the selected range.
        if trend and now - trend[0][0] < self._trend_span_s:
            started = datetime.now().timestamp() - (now - trend[0][0])
            self.thermal_trend_since.setText(f"Data since {datetime.fromtimestamp(started):%H:%M}")
        else:
            self.thermal_trend_since.setText("" if trend else "No data yet")
        values = [temp for temp in temps if not math.isnan(temp)] + [self._display_target_c()]
        low, high = min(values), max(values)
        if high - low < 1.0:
            middle = (low + high) / 2
            low, high = middle - 0.5, middle + 0.5
        else:
            low, high = low - 0.25, high + 0.25
        self.thermal_plot.setYRange(low, high, padding=0)

    def _camera_view(self, text: str, object_name: str, zoomable: bool = False) -> QLabel:
        label = ZoomableCameraView(text) if zoomable else QLabel(text)
        label.setObjectName(object_name)
        label.setAlignment(Qt.AlignCenter)
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        if isinstance(label, ZoomableCameraView):
            label.pan_requested.connect(self._pan_camera_preview)
        return label

    def _video_storage_combo(self) -> QComboBox:
        combo = QComboBox()
        combo.addItem("Internal Raspberry Pi", "internal")
        combo.addItem("External disk", "external")
        return combo

    def _start_usb_camera(self, mode: str, video: Path | None = None) -> bool:
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen" or self._camera_active():
            return False
        self._camera_mode = mode
        if not self._camera_process.start(mode, video):
            self._camera_mode = "idle"
            return False
        return True

    def _stop_camera(self, text: str, log_message: str | None = None) -> None:
        self._camera_mode = "idle"
        self._pending_timelapse = None
        self._camera_notice = text
        self._camera_process.stop()
        with self._camera_image_lock:
            self._camera_image = QImage()
        if log_message:
            self.controller.logs.append(log_message)
        self._refresh_camera_previews()

    def _receive_camera_preview(self, image: QImage) -> None:
        if self._camera_mode == "live":
            with self._camera_image_lock:
                self._camera_image = image
                self._camera_image_at = f"{datetime.now():%H:%M:%S}"
            self._refresh_camera_previews()

    def _camera_status_changed(self, state: str, detail: str) -> None:
        if state == "idle" and self._close_cleanup_done:
            QTimer.singleShot(0, self.close)
            return
        if self._camera_mode == "idle":
            return
        if state in {"opening", "retry", "error"}:
            notices = {"opening": "Starting camera…", "retry": "Reconnecting camera…",
                       "error": "Camera unavailable"}
            self._camera_notice = notices[state] + (f" {detail}" if detail else "")
            if detail:
                self.controller.logs.append(self._camera_notice)
            with self._camera_image_lock:
                self._camera_image = QImage()
            if state == "error" and self._camera_mode == "test_capture":
                self._set_timelapse_notice(self._camera_notice)
                self._camera_mode = "idle"
        elif state in {"ready", "recording"}:
            self._camera_notice = ""
            if self._camera_mode == "live" and not self._live_light_started:
                self._live_light_started = True
                self._live_neopixel_on()
            elif self._camera_mode == "timelapse" and self._pending_timelapse is not None:
                settings = self._pending_timelapse
                self._pending_timelapse = None
                if not self.timelapse_service.start(settings):
                    self._stop_camera("Timelapse camera stopped")
            elif self._camera_mode == "test_capture" and self._photo_thread is None:
                self._begin_test_capture()
        if state != "opening":
            self._render()

    def _video_saved(self, path: str) -> None:
        self._last_video_path = path
        self.controller.logs.append(f"Video saved: {path}")
        self._render_video_status()

    def _video_stopped(self, detail: str) -> None:
        # Recording ended (disk space); the live preview keeps running.
        self._video_notice = detail
        self.controller.logs.append(detail)
        self._render_video_status()

    def _paint_camera_image(self) -> None:
        badge, message, dashboard, tooltip = self._dashboard_camera_content()
        image = self._preview_image()
        with self._camera_image_lock:
            last_picture = QImage(self._last_picture_image)
        previews = (self.camera_preview, self.timelapse_live_preview)
        key = (dashboard.cacheKey(), image.cacheKey(), last_picture.cacheKey(), badge, message, tooltip, self._camera_notice,
               self._camera_zoom, self._camera_pan_x, self._camera_pan_y,
               self.home_camera_preview.size(), self.timelapse_last_preview.size(),
               *(preview.size() for preview in previews))
        if key == self._camera_preview_key:
            return
        self._camera_preview_key = key
        self.home_camera_badge.setText(badge)
        self.home_camera_badge.setToolTip(tooltip)
        self._paint_preview(self.home_camera_preview, dashboard, message)
        self._paint_preview(self.timelapse_last_preview, last_picture, "No image")
        for preview in previews:
            self._paint_preview(preview, image, self._camera_notice or "No image")

    def _paint_preview(self, preview: QLabel, image: QImage, message: str) -> None:
        if image.isNull():
            preview.setText(message)
        elif not preview.size().isEmpty():
            preview.setPixmap(self._camera_preview_pixmap(image, preview))

    def _dashboard_camera_content(self) -> tuple[str, str, QImage, str]:
        snap = self.timelapse_service.snapshot()
        with self._camera_image_lock:
            if (
                self._camera_mode == "live"
                and snap.live_running
                and not self._camera_image.isNull()
            ):
                return "Live", "", QImage(self._camera_image), ""
            if self._camera_mode == "live" and snap.live_running:
                return "Camera", self._camera_notice or "Waiting for camera image…", QImage(), ""
            if self._camera_mode == "timelapse" and snap.running:
                if not snap.last_file:
                    return (
                        "Time-lapse",
                        "Waiting for first time-lapse image...",
                        QImage(),
                        "",
                    )
                if (
                    self._last_picture_path == snap.last_file
                    and not self._last_picture_image.isNull()
                ):
                    image = QImage(self._last_picture_image)
                else:
                    image = _read_picture_preview(snap.last_file)
                    if not image.isNull():
                        self._last_picture_path = snap.last_file
                        self._last_picture_image = image
                if not image.isNull():
                    return "Time-lapse", "", image, snap.last_file
        return (
            "No active preview",
            "No active preview\nStart Live Preview or a Time-lapse to view images.",
            QImage(),
            "",
        )

    def _camera_preview_pixmap(self, image: QImage, preview: QLabel) -> QPixmap:
        if preview is self.camera_preview and self._camera_zoom > self.CAMERA_ZOOM_MIN:
            image = self._zoomed_camera_image(image)
        return QPixmap.fromImage(image).scaled(preview.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def _zoomed_camera_image(self, image: QImage) -> QImage:
        self._clamp_camera_pan(image)
        zoom = max(self.CAMERA_ZOOM_MIN, self._camera_zoom)
        crop_width = max(1, int(round(image.width() / zoom)))
        crop_height = max(1, int(round(image.height() / zoom)))
        center_x = image.width() / 2 + self._camera_pan_x
        center_y = image.height() / 2 + self._camera_pan_y
        left = _clamp_int(int(round(center_x - crop_width / 2)), 0, image.width() - crop_width)
        top = _clamp_int(int(round(center_y - crop_height / 2)), 0, image.height() - crop_height)
        return image.copy(left, top, crop_width, crop_height)

    def _clamp_camera_pan(self, image: QImage) -> None:
        if image.isNull() or self._camera_zoom <= self.CAMERA_ZOOM_MIN:
            self._camera_pan_x = 0.0
            self._camera_pan_y = 0.0
            return
        crop_width = image.width() / self._camera_zoom
        crop_height = image.height() / self._camera_zoom
        max_x = max(0.0, (image.width() - crop_width) / 2)
        max_y = max(0.0, (image.height() - crop_height) / 2)
        self._camera_pan_x = _clamp_float(self._camera_pan_x, -max_x, max_x)
        self._camera_pan_y = _clamp_float(self._camera_pan_y, -max_y, max_y)

    def _zoom_camera_in(self) -> None:
        self._set_camera_zoom(self._camera_zoom + self.CAMERA_ZOOM_STEP)

    def _zoom_camera_out(self) -> None:
        self._set_camera_zoom(self._camera_zoom - self.CAMERA_ZOOM_STEP)

    def _set_camera_zoom(self, zoom: float) -> None:
        self._camera_zoom = _clamp_float(zoom, self.CAMERA_ZOOM_MIN, self.CAMERA_ZOOM_MAX)
        if self._camera_zoom <= self.CAMERA_ZOOM_MIN:
            self._camera_pan_x = 0.0
            self._camera_pan_y = 0.0
        else:
            self._clamp_camera_pan(self._preview_image())
        self._render_camera_zoom()
        self._paint_camera_image()

    def _pan_camera_preview(self, delta_x: int, delta_y: int) -> None:
        if self._camera_zoom <= self.CAMERA_ZOOM_MIN:
            return
        image = self._preview_image()
        if image.isNull():
            return
        pixmap = self.camera_preview.pixmap()
        if pixmap is None or pixmap.isNull():
            return
        crop_width = image.width() / self._camera_zoom
        crop_height = image.height() / self._camera_zoom
        self._camera_pan_x -= delta_x * (crop_width / max(1, pixmap.width()))
        self._camera_pan_y -= delta_y * (crop_height / max(1, pixmap.height()))
        self._clamp_camera_pan(image)
        self._paint_camera_image()

    def _render_camera_zoom(self) -> None:
        if not hasattr(self, "camera_zoom_label"):
            return
        percent = int(round(self._camera_zoom * 100))
        self.camera_zoom_label.setText(f"{percent}%")
        self.camera_zoom_out_button.setEnabled(self._camera_zoom > self.CAMERA_ZOOM_MIN)
        self.camera_zoom_in_button.setEnabled(self._camera_zoom < self.CAMERA_ZOOM_MAX)

    def _preview_image(self) -> QImage:
        with self._camera_image_lock:
            if self._camera_mode in {"live", "test_capture"} and not self._camera_image.isNull():
                return QImage(self._camera_image)
            if self._camera_mode == "live":
                return QImage()
            return QImage(self._last_picture_image)

    def web_image(self) -> tuple[str, QImage]:
        """Live frame, else the last photo. Called from the web view threads."""
        with self._camera_image_lock:
            if self._camera_mode == "live":
                return f"Live - {self._camera_image_at}", QImage(self._camera_image)
            image, path = QImage(self._last_picture_image), self._last_picture_path
        try:
            taken = f"{datetime.fromtimestamp(Path(path).stat().st_mtime):%Y-%m-%d %H:%M:%S}"
        except OSError:
            taken = "time unknown"
        return f"Last photo - {taken}", image

    def _save_camera_image(self, destination: Path) -> Path:
        image = self._camera_process.capture(destination)
        with self._camera_image_lock:
            self._last_picture_image = image
            self._last_picture_path = str(destination)
        self.preview_refresh_requested.emit()
        return destination

    def _camera_active(self) -> bool:
        return self._camera_process.busy or (self._photo_thread is not None and self._photo_thread.is_alive())

    def _video_recording_enabled(self) -> bool:
        return bool(getattr(self, "test_record_video_check", None) and self.test_record_video_check.isChecked())

    def _video_storage_mode(self) -> str:
        combo = getattr(self, "test_video_storage_combo", None)
        if combo is None:
            return "internal"
        return str(combo.currentData())

    def _prepare_video_recording_path(self) -> Path:
        base = resolve_storage_path("video", self._video_storage_mode())
        ensure_writable(base)
        return unique_path(base, f"video_{stamp()}", ".mp4")

    def _load_latest_picture_preview(self) -> None:
        files: list[Path] = []
        for mode in ("internal", "external"):
            base = self.timelapse_service.resolve_storage_path(mode)
            if not base.exists():
                continue
            try:
                files.extend(base.glob("test_capture_*.jpg"))
                files.extend(base.glob("timelapse_*/img_*.jpg"))
                files.extend(base.glob("timelapse_*/*h/img_*.jpg"))
            except OSError:
                continue
        if not files:
            return
        try:
            latest = max(files, key=lambda path: path.stat().st_mtime)
        except OSError:
            return
        image = _read_picture_preview(str(latest))
        if image.isNull():
            return
        with self._camera_image_lock:
            self._last_picture_image = image
            self._last_picture_path = str(latest)

    def _begin_test_capture(self) -> None:
        settings = self._timelapse_settings()

        def capture() -> None:
            try:
                self.timelapse_service.test_capture(settings, clear_stop=False)
            finally:
                self.photo_finished.emit()

        self.timelapse_service.prepare_test_capture()
        self._photo_thread = threading.Thread(target=capture, name="MicroplaiteTestCapture", daemon=True)
        self._photo_thread.start()

    def _finish_test_capture(self) -> None:
        self._photo_thread = None
        if self._camera_mode == "test_capture":
            self._stop_camera("Test capture camera stopped", "test capture camera stopped")
        self._render()

    def _refresh_camera_previews(self) -> None:
        self._render_preview_badges()
        self._paint_camera_image()

    def _live_neopixel_on(self) -> None:
        brightness_widget = getattr(self, "test_brightness_spin", None)
        brightness = (
            int(brightness_widget.value())
            if brightness_widget is not None
            else self.controller.state.neopixel.brightness_percent
        )
        self.controller.start_live_neopixel(brightness)

    def _live_neopixel_off(self) -> None:
        self.controller.set_neopixel_enabled(False)

    def show_home_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_HOME)

    def show_temperature_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_TEMPERATURE)

    def show_thermal_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_THERMAL)

    def show_pump_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_PUMP)

    def show_timelapse_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_TIMELAPSE)

    def show_neopixel_page(self) -> None:
        self.show_timelapse_page()

    def show_camera_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_CAMERA)

    def show_recipes_page(self) -> None:
        self.pages.setCurrentIndex(self.PAGE_RECIPES)

    def _start_pid(self) -> None:
        self.controller.start_pid(target_c=self._display_target_c())
        if self.controller.state.connected:
            self.controller.start_live_updates()
        self._render()

    def _toggle_pid(self) -> None:
        if self.controller.state.mode == "PID":
            self.controller.stop_pid()
        else:
            self._start_pid()
            return
        self._render()

    def _stop(self) -> None:
        self.controller.cancel_pump_updates()
        self.controller.cancel_recipe()
        self.controller.stop()
        self._stop_camera("Camera stopped")
        self.timelapse_service.set_live_running(False)
        self.timelapse_service.stop(wait=False)
        self._render()

    def _clear_error(self) -> None:
        self.controller.clear_error()
        self._render()

    def _refresh(self) -> None:
        self.controller.refresh_status()
        self._render()

    def _reconnect(self) -> None:
        self.controller.request_reconnect()
        self._render()

    def _poll_serial(self) -> None:
        now = time.monotonic()
        if self._last_tick_at is not None and now - self._last_tick_at > GUI_STALL_WARNING_S:
            LOGGER.warning("GUI thread was blocked for %.1f s", now - self._last_tick_at)
        self._last_tick_at = now
        self.controller.poll_serial()
        self._render()

    def _toggle_logging(self) -> None:
        if self.controller.logging_active:
            self.controller.stop_logging()
        else:
            self.controller.start_logging()
        self._render()

    def _start_recipe(self) -> None:
        if self._selected_recipe is None:
            return
        try:
            self.controller.start_recipe(self._selected_recipe)
        except RecipeExecutionError as exc:
            self._show_recipe_progress = False
            self.recipe_state_label.setText("Error")
            self.recipe_error_label.setText(str(exc))
        else:
            self._show_recipe_progress = True
        self._render()

    def _stop_recipe(self) -> None:
        self.controller.stop_recipe()
        self._render()

    def _nudge_target(self, delta: float) -> None:
        target = self._display_target_c() + delta
        self._manual_target_c = round(max(MIN_TARGET_C, min(self.controller.max_target_c, target)), 2)
        self.controller.set_target_from_ui(self._manual_target_c)
        self._save_preferences()
        self._render()

    def _display_target_c(self) -> float:
        state = self.controller.state
        if state.mode != "IDLE" or self.controller.recipe_progress.state is RecipeRunState.RUNNING:
            return state.target_c
        return self._manual_target_c

    def _unsupported_action(self, action) -> None:
        action()
        self._render()

    def _apply_preferences(self, preferences: UserPreferences) -> None:
        self._loading_preferences = True
        try:
            # No HEATER_SET_TARGET at startup: START PID sends the target itself.
            self.controller.state.target_c = preferences.target_c
            self.controller.state.pump.target_rpm = preferences.pump_target_rpm
            if not getattr(self.controller.client, "requires_active_session", False):
                self.controller.state.neopixel.enabled = preferences.neopixel_enabled
                self.controller.state.neopixel.brightness_percent = (
                    preferences.neopixel_brightness_percent
                )
            self._set_combo_data(self.storage_combo, preferences.timelapse_storage_mode)
            self._set_combo_data(self.interval_unit, 60 if preferences.timelapse_interval_unit == "minutes" else 1)
            self._set_widget_value(self.interval_spin, preferences.timelapse_interval_value)
            self._set_widget_value(self.timelapse_brightness_spin, preferences.timelapse_brightness_percent)
            self._set_widget_value(self.test_brightness_spin, preferences.timelapse_brightness_percent)
            self._set_widget_value(
                self.light_stabilization_spin,
                preferences.timelapse_led_stabilization_ms,
            )
            self._set_widget_value(self.total_duration_spin, preferences.timelapse_total_duration_min)
            blocked = self.infinite_check.blockSignals(True)
            self.infinite_check.setChecked(preferences.timelapse_infinite)
            self.infinite_check.blockSignals(blocked)
            self._set_record_video_checked(preferences.live_record_video)
            self._set_video_storage_mode(preferences.video_storage_mode)
        finally:
            self._loading_preferences = False
        self._render()

    def _collect_preferences(self) -> UserPreferences:
        interval_unit = "minutes" if int(self.interval_unit.currentData()) == 60 else "seconds"
        return UserPreferences(
            target_c=self._manual_target_c,
            pump_target_rpm=round(float(self.controller.state.pump.target_rpm), 1),
            neopixel_enabled=bool(self.controller.state.neopixel.enabled),
            neopixel_brightness_percent=int(self.controller.state.neopixel.brightness_percent),
            timelapse_storage_mode=str(self.storage_combo.currentData()),
            timelapse_interval_value=int(self.interval_spin.value()),
            timelapse_interval_unit=interval_unit,
            timelapse_brightness_percent=int(self.timelapse_brightness_spin.value()),
            timelapse_led_stabilization_ms=int(self.light_stabilization_spin.value()),
            timelapse_total_duration_min=int(self.total_duration_spin.value()),
            timelapse_infinite=self.infinite_check.isChecked(),
            live_record_video=self._video_recording_enabled(),
            video_storage_mode=self._video_storage_mode(),
        )

    def _save_preferences(self) -> None:
        if self._loading_preferences:
            return
        try:
            self._preferences_store.save(self._collect_preferences())
        except OSError as exc:
            self.controller.logs.append(f"preferences save failed: {exc}")

    def _set_combo_data(self, combo: QComboBox, value: object) -> None:
        index = combo.findData(value)
        if index < 0:
            return
        blocked = combo.blockSignals(True)
        combo.setCurrentIndex(index)
        combo.blockSignals(blocked)

    def _set_widget_value(self, widget: QSpinBox | QDoubleSpinBox, value: int | float) -> None:
        blocked = widget.blockSignals(True)
        widget.setValue(value)
        widget.blockSignals(blocked)

    def _set_record_video_checked(self, checked: bool) -> None:
        for checkbox in (
            getattr(self, "test_record_video_check", None),
            getattr(self, "camera_record_video_check", None),
        ):
            if checkbox is None:
                continue
            blocked = checkbox.blockSignals(True)
            checkbox.setChecked(checked)
            checkbox.blockSignals(blocked)

    def _set_record_video_enabled(self, checked: bool) -> None:
        self._set_record_video_checked(checked)
        self._save_preferences()
        self._render()

    def _set_video_storage_mode(self, mode: str) -> None:
        for combo in (
            getattr(self, "test_video_storage_combo", None),
            getattr(self, "camera_video_storage_combo", None),
        ):
            if combo is None:
                continue
            self._set_combo_data(combo, mode)

    def _set_video_storage_from_test(self) -> None:
        self._set_video_storage_mode(str(self.test_video_storage_combo.currentData()))
        self._save_preferences()
        self._render()

    def _set_video_storage_from_camera(self) -> None:
        self._set_video_storage_mode(str(self.camera_video_storage_combo.currentData()))
        self._save_preferences()
        self._render()

    def _timelapse_form_changed(self) -> None:
        self._save_preferences()
        self._render()

    def _set_neopixel_enabled(self, enabled: bool) -> None:
        self.controller.set_neopixel_enabled(enabled)
        self._save_preferences()
        self._render()

    def _set_neopixel_keep_on(self, keep_on: bool) -> None:
        self.controller.set_neopixel_keep_on(bool(keep_on))
        self._render()

    def _set_neopixel_brightness(self, percent: int) -> None:
        self.controller.set_neopixel_brightness(percent)
        self._save_preferences()
        self._render()

    def _set_timelapse_brightness_value(self, percent: int, send_to_esp32: bool) -> None:
        percent = max(0, min(100, int(percent)))
        for widget in (
            getattr(self, "timelapse_brightness_spin", None),
            getattr(self, "test_brightness_spin", None),
        ):
            if widget is None or widget.value() == percent:
                continue
            blocked = widget.blockSignals(True)
            widget.setValue(percent)
            widget.blockSignals(blocked)
        if send_to_esp32:
            self.controller.set_neopixel_brightness(percent)
        self._save_preferences()
        self._render()

    def _nudge_numeric_field(self, spinbox: QSpinBox | QDoubleSpinBox, delta: float) -> None:
        value = spinbox.value() + delta
        if isinstance(spinbox, QDoubleSpinBox):
            value = round(value, spinbox.decimals())
        spinbox.setValue(value)

    def _timelapse_settings(self) -> TimelapseSettings:
        interval_multiplier = int(self.interval_unit.currentData())
        return TimelapseSettings(
            storage_mode=str(self.storage_combo.currentData()),
            interval_s=float(self.interval_spin.value() * interval_multiplier),
            brightness_percent=int(self.timelapse_brightness_spin.value()),
            light_duration_s=float(self.light_stabilization_spin.value()) / 1000.0,
            total_duration_s=float(self.total_duration_spin.value() * 60),
            infinite=self.infinite_check.isChecked(),
        )

    def _toggle_infinite(self, checked: bool) -> None:
        self.total_duration_spin.setEnabled(not checked)
        self._save_preferences()
        self._render()

    def _refresh_timelapse_storage(self) -> None:
        self._save_preferences()
        self._render()

    def _set_timelapse_notice(self, message: str) -> None:
        self._timelapse_notice = message
        if message:
            self.controller.logs.append(message)

    def _log_timelapse(self, message: str) -> None:
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        self.controller.logs.append(f"{timestamp} [Timelapse] {message}")

    def _start_timelapse(self) -> None:
        if self._camera_mode != "idle" or self._camera_active():
            self._set_timelapse_notice("Stop the current camera operation before starting timelapse")
        else:
            self._timelapse_notice = ""
            self._pending_timelapse = self._timelapse_settings()
            if not self._start_usb_camera("timelapse"):
                self._pending_timelapse = None
                self._set_timelapse_notice("Camera unavailable; timelapse not started")
        self._render()

    def _stop_timelapse(self) -> None:
        if self._camera_mode == "timelapse":
            self._stop_camera("Timelapse camera stopped", "timelapse camera stopped")
        self.timelapse_service.stop(wait=False)
        self._timelapse_notice = ""
        self._render()

    def _test_capture(self) -> None:
        snap = self.timelapse_service.snapshot()
        if snap.running or self._camera_mode == "timelapse":
            self._set_timelapse_notice("Stop timelapse before test capture")
            self._render()
            return
        if snap.live_running or self._camera_mode == "live":
            self._set_timelapse_notice("Stop live video before test capture")
            self._render()
            return
        if self._camera_active() or self._camera_mode != "idle":
            self._set_timelapse_notice("Camera already active")
            self._render()
            return
        self._timelapse_notice = ""
        if not self._start_usb_camera("test_capture"):
            self._set_timelapse_notice("Camera unavailable; test capture not started")
            self._render()
            return
        self._render()

    def _start_live_video(self) -> None:
        snap = self.timelapse_service.snapshot()
        if snap.running or self._camera_mode in {"timelapse", "test_capture"}:
            if snap.running:
                self.timelapse_service.set_live_running(True)
            if self._camera_mode == "test_capture":
                self._set_timelapse_notice("Wait for test capture before starting live video")
            else:
                self._set_timelapse_notice("Stop timelapse before starting live video")
            self._render()
            return
        if self._camera_mode != "idle" or self._camera_active():
            return
        video_destination: Path | None = None
        if self._video_recording_enabled():
            try:
                video_destination = self._prepare_video_recording_path()
            except Exception as exc:
                self._set_timelapse_notice(str(exc))
                self._render()
                return
        self._timelapse_notice = ""
        self._video_notice = ""
        self._live_light_started = False
        if self._start_usb_camera("live", video_destination):
            self.timelapse_service.set_live_running(True)
        else:
            self._set_timelapse_notice("Camera unavailable; live video not started")
        self._render()

    def _stop_live_video(self) -> None:
        if self.timelapse_service.snapshot().running:
            self._set_timelapse_notice("Live video cannot be stopped while timelapse is running")
            self._render()
            return
        if self._camera_mode == "timelapse":
            self._stop_camera("Timelapse camera stopped", "timelapse camera stopped")
        elif self._camera_mode == "live":
            self._stop_camera("Live video stopped", "live video stopped")
        elif self._camera_active():
            self._stop_camera("Live video stopped")
        self.timelapse_service.set_live_running(False)
        self._live_neopixel_off()
        self._timelapse_notice = ""
        self._render()

    def _set_pump_target_rpm(self, rpm: float) -> None:
        try:
            self.controller.set_pump_target_rpm(rpm)
        except ValueError as exc:
            message = f"Pump target rejected: {exc}"
            self.controller.state.last_message = message
            self.controller.logs.append(message)
        self._save_preferences()
        self._render()

    def _queue_pump_target_rpm(
        self,
        rpm: float,
        *,
        allow_restart: bool,
        activation_generation: int | None = None,
    ) -> None:
        try:
            self.controller.request_pump_target_rpm(
                rpm,
                allow_restart=allow_restart,
                activation_generation=activation_generation,
            )
        except ValueError as exc:
            message = f"Pump target rejected: {exc}"
            self.controller.state.last_message = message
            self.controller.logs.append(message)
        self._save_preferences()
        self._render()

    def _begin_pump_slider_gesture(self) -> None:
        self._pump_slider_active = True
        self._pump_slider_base_position = self.pump_slider.value()
        self._pump_slider_base_target = float(self.controller.state.pump.target_rpm)
        self._pump_slider_started_running = bool(self.controller.state.pump.running)
        self._pump_slider_generation = self.controller.pump_activation_generation

    def _pump_slider_value_changed(self, position: int) -> None:
        if self._pump_slider_active:
            rpm = self._pump_slider_base_target + (
                position - self._pump_slider_base_position
            )
            generation = self._pump_slider_generation
            allow_restart = self._pump_slider_started_running
        else:
            rpm = float(position)
            generation = self.controller.pump_activation_generation
            allow_restart = bool(self.controller.state.pump.running)
        rpm = max(-100.0, min(100.0, rpm))
        self._queue_pump_target_rpm(
            rpm,
            allow_restart=allow_restart,
            activation_generation=generation,
        )

    def _end_pump_slider_gesture(self) -> None:
        if not self._pump_slider_active:
            return
        self._pump_slider_value_changed(self.pump_slider.value())
        self._pump_slider_active = False

    def _commit_pump_spin(self) -> None:
        self._queue_pump_target_rpm(
            float(self.pump_spin.value()),
            allow_restart=bool(self.controller.state.pump.running),
            activation_generation=self.controller.pump_activation_generation,
        )

    def _nudge_pump_target(self, direction: int) -> None:
        current = float(self.controller.state.pump.target_rpm)
        fine_step = abs(current) < 10.0 or (
            abs(current) <= 10.0 and current * direction < 0.0
        )
        step = 0.1 if fine_step else 1.0
        self._queue_pump_target_rpm(
            current + (step * direction),
            allow_restart=bool(self.controller.state.pump.running),
            activation_generation=self.controller.pump_activation_generation,
        )

    def _start_pump(self) -> None:
        self.controller.start_pump()
        self._render()

    def _stop_pump(self) -> None:
        self._pump_slider_started_running = False
        self.controller.stop_pump()
        self._render()

    def _prime_pump(self) -> None:
        self.controller.prime_pump()
        self._render()

    def _render(self) -> None:
        state = self.controller.state
        status = derive_system_status(state)
        self._render_header(state, status)
        self._render_home(state)
        self._render_temperature(state)
        self._render_thermal(state)
        self._render_pump(state)
        self._render_timelapse()
        self._render_camera(state)
        self._render_plots(state)
        self._render_trend(state)
        self._render_recipe()
        activation_allowed = self.controller.activation_allowed
        recipe_running = self.controller.recipe_progress.state is RecipeRunState.RUNNING
        manual_activation_allowed = activation_allowed and not recipe_running
        for button in (self.start_button, self.temperature_start_button, self.thermal_start_button):
            button.setEnabled(manual_activation_allowed)
            button.setText("STOP PID" if state.mode == "PID" else "START")
        for widget in (
            self.home_target_minus_button,
            self.home_target_plus_button,
            self.temperature_target_minus_button,
            self.temperature_target_plus_button,
            self.thermal_target_minus_button,
            self.thermal_target_plus_button,
            self.pump_start_button,
            self.pump_prime_button,
            self.pump_slider,
            self.pump_spin,
            self.pump_minus_button,
            self.pump_plus_button,
        ):
            widget.setEnabled(manual_activation_allowed)
        self.stop_button.setEnabled(True)
        self.pump_stop_button.setEnabled(True)
        self.test_neopixel_on_button.setEnabled(manual_activation_allowed)
        for widget in (
            self.test_brightness_spin,
            self.test_brightness_minus_button,
            self.test_brightness_plus_button,
        ):
            widget.setEnabled(manual_activation_allowed)
        self._render_neopixel_controls(manual_activation_allowed)
        is_v2 = bool(getattr(self.controller.client, "requires_active_session", False))
        reconnect_enabled = status in {"LOST", "DISCONNECTED"}
        for button in self._reconnect_buttons:
            button.setVisible(is_v2 and reconnect_enabled)
            button.setEnabled(is_v2 and reconnect_enabled)
        self._render_alarm(state, status)
        self.log_view.setPlainText("\n".join(self.controller.logs))
        self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())

    def _render_neopixel_controls(self, manual_activation_allowed: bool) -> None:
        state = self.controller.state.neopixel
        timelapse_running = self.timelapse_service.snapshot().running
        for button in (
            self.test_neopixel_on_button,
            self.camera_neopixel_on_button,
        ):
            button.setEnabled(manual_activation_allowed and not timelapse_running)
        for button in (
            self.test_neopixel_off_button,
            self.camera_neopixel_off_button,
        ):
            button.setEnabled(not timelapse_running)

        keep_on_available = state.auto_off_supported is True
        keep_on_enabled = (
            keep_on_available
            and not timelapse_running
            and (not state.enabled or manual_activation_allowed)
        )
        tooltip = (
            "Keep the NeoPixel on beyond the firmware 120-second limit."
            if keep_on_available
            else "Requires ESP32 NeoPixel auto-off capability."
        )
        for checkbox in (
            self.test_keep_neopixel_on_check,
            self.camera_keep_neopixel_on_check,
        ):
            blocked = checkbox.blockSignals(True)
            checkbox.setChecked(state.keep_on_requested)
            checkbox.blockSignals(blocked)
            checkbox.setEnabled(keep_on_enabled)
            checkbox.setToolTip(tooltip)

        status = "NeoPixel ON" if state.enabled else "NeoPixel OFF"
        if state.enabled and state.brightness_percent == 0:
            status += " · 0% (no visible light)"
        elif state.enabled and state.keep_on_reported is True:
            status += " · Keep On"
        self.test_neopixel_status.setText(status)

    def _render_recipe(self) -> None:
        progress = self.controller.recipe_progress
        if self._show_recipe_progress:
            self.recipe_step_label.setText(progress.current_step or "-")
            self.recipe_progress_label.setText(
                f"step {progress.step_number} / {progress.total_steps}"
            )
            self.recipe_state_label.setText(progress.state.value)
            self.recipe_error_label.setText(progress.error)
        running = progress.state is RecipeRunState.RUNNING
        self._highlight_recipe_step(progress.step_number if self._show_recipe_progress and running else 0)
        self.recipe_combo.setEnabled(not running)
        self.recipe_start_button.setEnabled(
            self._selected_recipe is not None
            and self.controller.activation_allowed
            and not running
        )
        self.recipe_stop_button.setEnabled(running)

    def _highlight_recipe_step(self, step_number: int) -> None:
        if step_number == self._highlighted_recipe_step:
            return
        self._highlighted_recipe_step = step_number
        selections = []
        block = self.recipe_preview.document().findBlockByNumber(step_number - 1)
        if step_number > 0 and block.isValid():
            selection = QTextEdit.ExtraSelection()
            selection.format.setBackground(QColor("#eef3fa"))
            selection.format.setFontWeight(QFont.Weight.Bold)
            selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            selection.cursor = QTextCursor(block)
            selections.append(selection)
        self.recipe_preview.setExtraSelections(selections)

    def _render_header(self, state: AppState, status: str) -> None:
        port_status = state.comm_state or ("connected" if state.connected else "disconnected")
        for label in self._port_labels:
            label.setText(f"{state.port or '-'} {port_status}")
        self.clock_label.setText(datetime.now().strftime("%H:%M"))
        if self.controller.logging_active:
            chip_text, chip_name = "CSV recording", "chipOk"
        elif self.controller.logging_error:
            chip_text, chip_name = "CSV error", "chipWarning"
        else:
            chip_text, chip_name = "CSV off", "chipNeutral"
        self.logging_chip.setText(chip_text)
        self._set_object_name(self.logging_chip, chip_name)
        for pill in self._status_pills:
            pill.setText(f"ESP32 {status}")
            object_name = {
                "RUNNING": "statusPillRunning",
                "READY": "statusPillIdle",
                "IDLE": "statusPillIdle",
                "ERROR": "statusPillError",
                "FAULT": "statusPillError",
                "LOST": "statusPillDisconnected",
                "DISCONNECTED": "statusPillDisconnected",
            }[status]
            self._set_object_name(pill, object_name)

    def _render_alarm(self, state: AppState, status: str) -> None:
        """Red for a live alarm, orange for an event the operator must acknowledge."""
        alarms = self.controller.alarms
        clear_visible = True
        if status == "LOST":
            level, title = "Alarm", "ESP32 link lost"
            detail = self.controller.link_alarm or "No status received from the ESP32."
            clear_visible = False
        elif status == "DISCONNECTED":
            level, title = "Alarm", "ESP32 not connected"
            detail = f"Serial port {state.port or '-'}. Check the USB cable to the ESP32."
            clear_visible = False
        elif status in {"ERROR", "FAULT"}:
            level = "Alarm"
            title = f"ESP32 {status.lower()}: {_error_text(state.last_error)}"
            detail = "Check the bench, then press CLEAR ERROR."
            if state.session_refused and not state.error_latched:
                # Not latched: the sensor failed at ESP32 boot, only a restart retries it.
                detail = "Check the temperature sensor, then restart the ESP32."
            elif state.last_error == "SENSOR_INVALID":
                # A MAX31856 that reset is only configured again when the ESP32 boots.
                detail += " If the error stays, restart the ESP32."
        elif alarms:
            level = "Warning"
            title, _, detail = alarms[0].partition(": ")
            if len(alarms) > 1:
                detail = f"{detail} (+{len(alarms) - 1} more)".lstrip()
        elif self.controller.logging_error:
            level, title, detail = "Warning", "CSV logging stopped", self.controller.logging_error
        else:
            level, title, detail = "None", "No active alarm", ""
            clear_visible = False
        hidden = [alarm for alarm in alarms if alarm != self.controller.link_alarm]
        if level == "Alarm" and hidden:
            detail = f"{detail} (+{len(hidden)} more)"
        if self.alarm_bar.objectName() != f"alarmBar{level}":
            self._set_object_name(self.alarm_bar, f"alarmBar{level}")
            # The label colours come from the bar name: restyle them too.
            for label in (self.alarm_title, self.alarm_detail):
                label.style().unpolish(label)
                label.style().polish(label)
            self.alarm_icon.setPixmap(line_pixmap(*ALARM_ICONS[level], ALARM_ICON_SIZE_PX))
        self.alarm_title.setText(title)
        self.alarm_detail.setText(detail)
        self.alarm_detail.setVisible(bool(detail))
        self.alarm_bar.setToolTip("\n".join(alarms))
        self.clear_button.setVisible(clear_visible)
        self.clear_button.setEnabled(not self.controller.reconnecting)
        self._alarm_changed(level, title, detail)

    def _alarm_changed(self, level: str, title: str, detail: str) -> None:
        """Wake the screen and alert the phone once per new alarm bar title."""
        if self._screen_sleep is not None:
            self._screen_sleep.keep_awake = level == "Alarm"
        if (level, title) == self._alerted_alarm:
            return
        self._alerted_alarm = (level, title)
        if level == "None":
            return
        if self._screen_sleep is not None:
            self._screen_sleep.wake(title)
        if self._phone_alerts is not None:
            self._phone_alerts.send(level, title, detail)

    def _link_up(self, state: AppState) -> bool:
        requires_session = bool(
            getattr(self.controller.client, "requires_active_session", False)
        )
        return state.connected and (not requires_session or state.session_state == "READY")

    def _live_sensor(self, state: AppState) -> tuple[float | None, bool | None]:
        """Last temperature only while the ESP32 link is up; otherwise it is stale."""
        if self._link_up(state):
            return state.temp_c, state.sensor_valid
        return None, None

    def _render_home(self, state: AppState) -> None:
        temp_c, sensor_valid = self._live_sensor(state)
        self.home_temp_value.setText(_temp(temp_c))
        self.home_setpoint.setText(_temp(self._display_target_c()))
        self.home_heater.setText(_percent(state.heater_output_percent))
        self.home_heater_bar.setValue(round(state.heater_output_percent))
        self._set_object_name(
            self.home_temp_value, "temperatureValue" if temp_c is not None else "temperatureValueStale"
        )
        history = state.temp_history
        self.home_last_temp.setVisible(temp_c is None and bool(history))
        if history:
            self.home_last_temp.setText(f"Last value {_temp(history[-1][1])}")
        pid_running = state.mode == "PID"
        if not self._link_up(state):
            pid_text = "PID unknown"
        else:
            pid_text = "PID running" if pid_running else "PID off"
        self.home_pid_chip.setText(pid_text)
        self._set_object_name(self.home_pid_chip, "chipOk" if pid_text == "PID running" else "chipNeutral")
        self.home_thermo_label.setText(f"Thermocouple {_flag(sensor_valid, 'OK', 'Invalid')}")
        self._set_object_name(self.home_thermo_label, "chipAlarm" if sensor_valid is False else "chipNeutral")
        pump_status = _pump_status(state)
        self.home_pump_status.setText(pump_status)
        if state.pump.readback is True and state.pump.running:
            pump_chip = "chipOk"
        elif pump_status == "Unconfirmed":
            pump_chip = "chipWarning"
        else:
            pump_chip = "chipNeutral"
        self._set_object_name(self.home_pump_status, pump_chip)
        self.home_pump_rpm.setText(
            _reported_rpm(state) if state.pump.readback is True else "-- RPM"
        )
        if self.controller.logging_active:
            path = self.controller.logging_path
            logging_status = (
                f"Recording to {path.name}\nin {path.parent}" if path is not None else "Recording"
            )
            self.logs_button.setText("STOP LOGGING")
        elif self.controller.logging_error:
            logging_status = self.controller.logging_error
            self.logs_button.setText("START LOGGING")
        else:
            logging_status = "Logging OFF"
            self.logs_button.setText("START LOGGING")
        self.bottom_status.setText(logging_status)
        self.logs_button.setToolTip(self.controller.logging_error or str(self.controller.logging_path or ""))

    def _render_temperature(self, state: AppState) -> None:
        temp_c, sensor_valid = self._live_sensor(state)
        self.temperature_temp_value.setText(_temp(temp_c))
        self.temperature_target_value.setText(_temp(self._display_target_c()))
        self.temperature_heater_value.setText(_percent(state.heater_output_percent))
        self._set_dot(self.temperature_thermo_dot, bool(sensor_valid), alarm=sensor_valid is False)
        self.temperature_thermo_label.setText(f"Thermocouple {_flag(sensor_valid, 'OK', 'Invalid')}")

    def _render_thermal(self, state: AppState) -> None:
        temp_c, sensor_valid = self._live_sensor(state)
        self.thermal_temp_value.setText(_temp(temp_c))
        self.thermal_setpoint_value.setText(_temp(self._display_target_c()))
        self.thermal_heater_value.setText(_percent(state.heater_output_percent))
        self.thermal_heater_bar.setValue(round(state.heater_output_percent))
        self.thermal_mode_small.setText("PID running" if state.mode == "PID" else state.mode)
        self._set_object_name(self.thermal_mode_small, "chipOk" if state.mode == "PID" else "chipNeutral")
        limits = "Step 0.1 °C"
        if state.max_target_c is not None:
            limits += f" · max {state.max_target_c:g} °C"
        self.thermal_limits_label.setText(limits)
        self.thermal_sensor.setText(_flag(sensor_valid, "OK", "Invalid"))
        self.thermal_fault.setText(_flag(not state.fault if state.fault is not None else None, "OK", "Fault"))
        self.thermal_gpio.setText(_gpio(state.gpio14))
        self.thermal_error.setText(_error_text(state.last_error))
        self.thermal_error.setToolTip(_error_text(state.last_error))
        self._set_dot(self.thermal_thermo_dot, bool(sensor_valid), alarm=sensor_valid is False)
        self.thermal_thermo_label.setText(f"Thermocouple {_flag(sensor_valid, 'OK', 'Invalid')}")
        self.pid_values.setText(
            "Kp      {kp}\n"
            "Ki      {ki}\n"
            "Kd      {kd}\n"
            "PID limit      {pid_limit}\n"
            "Power limit   {power_limit}\n"
            "Safety limit  {safety_limit}\n"
            "PID integral  {integral}\n"
            "Last error    {error}".format(
                kp=_number(state.kp if state.kp is not None else state.pid_kp, 2),
                ki=_number(state.ki if state.ki is not None else state.pid_ki, 3),
                kd=_number(state.kd if state.kd is not None else state.pid_kd, 2),
                pid_limit=_number(state.pid_limit, 1, " %"),
                power_limit=_number(state.power_limit, 1, " %"),
                safety_limit=_number(state.safety_limit, 2, " °C"),
                integral=_number(state.pid_integral, 3),
                error=_error_text(state.last_error),
            )
        )
        self.pid_value_labels["kp"].setText(_number(state.kp if state.kp is not None else state.pid_kp, 2))
        self.pid_value_labels["ki"].setText(_number(state.ki if state.ki is not None else state.pid_ki, 3))
        self.pid_value_labels["kd"].setText(_number(state.kd if state.kd is not None else state.pid_kd, 2))
        self.pid_value_labels["pid_limit"].setText(_number(state.pid_limit, 1, " %"))
        self.pid_value_labels["power_limit"].setText(_number(state.power_limit, 1, " %"))
        self.pid_value_labels["safety_limit"].setText(_number(state.safety_limit, 2, " °C"))
        self.pid_value_labels["integral"].setText(_number(state.pid_integral, 3))

    def _render_pump(self, state: AppState) -> None:
        pump_status = _pump_status(state)
        self._set_dot(self.pump_dot, state.pump.readback is True and state.pump.running)
        self.pump_status.setText(pump_status)
        self.pump_actual_rpm.setText(
            _reported_rpm(state) if state.pump.readback is True else "Unconfirmed"
        )
        self.pump_target_rpm.setText(_signed_rpm(state.pump.target_rpm))
        self.pump_slider.blockSignals(True)
        self.pump_spin.blockSignals(True)
        if not self._pump_slider_active:
            self.pump_slider.setValue(round(state.pump.target_rpm))
        self.pump_spin.setValue(state.pump.target_rpm)
        self.pump_slider.blockSignals(False)
        self.pump_spin.blockSignals(False)
        self.pump_info.setText(
            "Status: {status}\n"
            "Sent: {sent}\n"
            "Last valid speed: {actual}\n"
            "Target: {target}\n"
            "Requested direction: {requested_direction}\n"
            "Reported direction: {reported_direction}\n"
            "Readback: {readback}\n"
            "Transition: {transition}\n"
            "Full speed: {full_speed}\n"
            "Error: {error}".format(
                status=pump_status.lower(),
                actual=_number(state.pump.last_confirmed_rpm, 1, " RPM"),
                sent=_number(state.pump.sent_target_rpm, 1, " RPM"),
                target=_signed_rpm(state.pump.target_rpm),
                requested_direction=_requested_pump_direction(state.pump.target_rpm),
                reported_direction=_reported_pump_direction(state),
                full_speed="yes" if state.pump.full_speed else "no",
                readback=_flag(state.pump.readback, "OK", "No response"),
                transition=(
                    "reversing" if state.pump.direction_change_pending
                    else "confirming" if state.pump.confirmation_pending
                    else "suspended" if state.pump.confirmation_error else "ready"
                ),
                error=_error_text(state.last_error or state.pump.confirmation_error),
            )
        )

    def _render_timelapse(self) -> None:
        settings = self._timelapse_settings()
        snap = self.timelapse_service.snapshot(settings)
        if (self._camera_mode == "timelapse" and self._pending_timelapse is None
                and not snap.running and not snap.capture_in_progress):
            self._stop_camera(snap.error or "Timelapse camera stopped")
            if snap.error and self._phone_alerts is not None:
                self._phone_alerts.send("Warning", "Timelapse stopped", snap.error)
            snap = self.timelapse_service.snapshot(settings)
        live_active = snap.live_running and self._camera_mode == "live"
        status = "storage error" if snap.storage_error else snap.status
        if snap.capture_in_progress:
            status = "capture in progress"
        elif live_active and not snap.running:
            status = "live video active"
        home_status = "Running" if snap.running else ("Live" if live_active else "Stopped")
        self.home_timelapse_status.setText("Storage error" if snap.storage_error else home_status)
        if snap.storage_error:
            timelapse_chip = "chipWarning"
        else:
            timelapse_chip = "chipOk" if snap.running or live_active else "chipNeutral"
        self._set_object_name(self.home_timelapse_status, timelapse_chip)
        self.home_timelapse_count.setText(str(snap.frames_captured))
        self.timelapse_path.setText(f"Path: {snap.storage_path}")
        self.timelapse_status.setText(status.title())
        self.timelapse_frames.setText(str(snap.frames_captured))
        self.timelapse_free.setText(_bytes(snap.disk_free_bytes))
        if settings.infinite:
            estimate = "Infinite"
        else:
            estimate = f"{snap.estimated_frames} images, ~{_bytes(snap.estimated_bytes)}"
        self.timelapse_estimate.setText(estimate)
        self.timelapse_last_file.setText(snap.last_file or self._last_picture_path or "-")
        message = snap.error if snap.storage_error else self._timelapse_notice or snap.error
        if not message and settings.storage_mode == "external" and not snap.external_available:
            message = "External disk absent or not writable"
        if not message and self._camera_mode != "idle":
            message = self._camera_notice
        self.timelapse_error.setText(message)

        controls_enabled = not snap.running
        for widget in (
            self.storage_combo,
            self.interval_spin,
            self.interval_unit,
            self.interval_minus_button,
            self.interval_plus_button,
            self.timelapse_brightness_spin,
            self.timelapse_brightness_minus_button,
            self.timelapse_brightness_plus_button,
            self.light_stabilization_spin,
            self.light_stabilization_minus_button,
            self.light_stabilization_plus_button,
            self.total_duration_spin,
            self.infinite_check,
        ):
            widget.setEnabled(controls_enabled)
        for widget in (
            self.total_duration_spin,
            self.total_duration_minus_button,
            self.total_duration_plus_button,
        ):
            widget.setEnabled(controls_enabled and not settings.infinite)

        self.start_timelapse_button.setEnabled(controls_enabled and self._camera_mode == "idle" and not self._camera_active())
        self.stop_timelapse_button.setEnabled(snap.running or self._camera_mode == "timelapse")
        self.start_live_button.setEnabled(not live_active and not snap.running and self._camera_mode == "idle")
        self.stop_live_button.setEnabled(live_active)
        self.test_capture_button.setEnabled(
            not live_active and not snap.running and not snap.capture_in_progress and self._camera_mode == "idle"
        )
        activation_allowed = self.controller.activation_allowed
        self.test_neopixel_on_button.setEnabled(not snap.running and activation_allowed)
        self.test_neopixel_off_button.setEnabled(not snap.running)
        for widget in (
            self.test_brightness_spin,
            self.test_brightness_minus_button,
            self.test_brightness_plus_button,
        ):
            widget.setEnabled(not snap.running and activation_allowed)
        for widget in (
            self.test_record_video_check,
            self.test_video_storage_combo,
        ):
            widget.setEnabled(not live_active and not snap.running and self._camera_mode == "idle")
        self._render_video_status()
        self.test_neopixel_status.setText(
            "NeoPixel ON" if self.controller.state.neopixel.enabled else "NeoPixel OFF"
        )

    def _render_camera(self, state: AppState) -> None:
        snap = self.timelapse_service.snapshot()
        live_active = snap.live_running and self._camera_mode == "live"
        self.camera_start_live_button.setEnabled(not live_active and not snap.running and self._camera_mode == "idle")
        self.camera_stop_live_button.setEnabled(live_active)
        self.camera_record_video_check.setEnabled(not live_active and not snap.running and self._camera_mode == "idle")
        self.camera_video_storage_combo.setEnabled(not live_active and not snap.running and self._camera_mode == "idle")
        self._render_video_status()
        self._render_camera_zoom()
        self._refresh_camera_previews()

    def _render_video_status(self) -> None:
        if self._camera_mode == "live" and self._camera_notice:
            text = self._camera_notice
        elif self._video_notice:
            text = self._video_notice
        elif self._camera_process.state == "recording" and self._camera_mode == "live":
            text = "Video: recording"
        elif self._last_video_path:
            text = f"Last video: {self._last_video_path}"
        elif self._video_recording_enabled():
            text = f"Video: {_storage_label(self._video_storage_mode())}"
        else:
            text = "Video: display only"
        for label in (
            getattr(self, "test_video_status", None),
            getattr(self, "camera_video_status", None),
        ):
            if label is not None:
                label.setText(text)
                label.setToolTip(self._last_video_path)

    def _render_preview_badges(self) -> None:
        text = self._preview_badge_text()
        with self._camera_image_lock:
            path = self._last_picture_path
        tooltip = path if text == "Last picture" and path else ""
        for label in (self.timelapse_camera_badge, self.camera_preview_badge):
            label.setText(text)
            label.setToolTip(tooltip)

    def _preview_badge_text(self) -> str:
        if self._camera_process.state == "recording" and self._camera_mode == "live":
            return "Recording"
        if self._camera_mode in {"live", "test_capture"}:
            return {"opening": "Starting", "retry": "Reconnecting"}.get(self._camera_process.state, "Live")
        with self._camera_image_lock:
            if not self._last_picture_image.isNull():
                return "Last picture"
        return "No image"

    def _render_plots(self, state: AppState) -> None:
        target_c = self._display_target_c()
        history = list(state.temp_history)
        if not history and state.temp_c is not None:
            history = [(state.time_ms or 0, state.temp_c)]
        if history:
            first = history[0][0]
            xs = [(time_ms - first) / 1000 for time_ms, _ in history]
            ys = [temp for _, temp in history]
            y_values = ys + [target_c]
            low = min(y_values) - 1.0
            high = max(y_values) + 1.0
        else:
            xs, ys = [], []
            low, high = target_c - 5, target_c + 5
        for curve in self._plot_curves:
            curve.setData(xs, ys)
        for target in self._target_lines:
            target.setValue(target_c)
        for plot in (self.home_temp_plot, self.temperature_plot):
            plot.setYRange(low, high, padding=0)
            if xs:
                plot.setXRange(max(0, xs[-1] - 300), max(10, xs[-1]), padding=0)
        if ys:
            # The setpoint line stays in view, also while heating up from room temperature.
            home_low = min(ys + [target_c])
            home_high = max(ys + [target_c])
            if home_high - home_low < 1.0:
                middle = (home_low + home_high) / 2
                home_low, home_high = middle - 0.5, middle + 0.5
            else:
                home_low -= 0.25
                home_high += 0.25
            self.home_temp_plot.setYRange(home_low, home_high, padding=0)

    def _set_dot(self, dot: QFrame, ok: bool, alarm: bool = False) -> None:
        """Green when running or OK, red only for an alarm, grey otherwise."""
        name = "statusDotOk" if ok else "statusDotError" if alarm else "statusDotOff"
        self._set_object_name(dot, name)

    def _set_object_name(self, widget: QWidget, object_name: str) -> None:
        if widget.objectName() == object_name:
            return
        widget.setObjectName(object_name)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def closeEvent(self, event) -> None:
        if not self._close_cleanup_done:
            self._close_cleanup_done = True
            self.controller.cancel_pump_updates()
            self.timer.stop()
            for label, action in (
                ("Preferences save", self._save_preferences),
                ("Camera stop", lambda: self._stop_camera("Camera stopped")),
                ("Timelapse stop", self.timelapse_service.stop),
                ("NeoPixel stop", self.controller.timelapse_neopixel_off),
                ("Controller shutdown", self.controller.shutdown),
            ):
                self._run_close_action(label, action)
        if self._camera_process.busy:
            event.ignore()
            return
        super().closeEvent(event)


def _trend_series(
    samples: Iterable[tuple[float, float, float]], now: float, span_s: float
) -> tuple[list[float], list[float], list[float]]:
    """Minutes before now, temperatures and heater outputs over the last span_s seconds.

    Samples are averaged in groups to keep at most TREND_MAX_POINTS points. A missing
    stretch (link lost, invalid thermocouple) breaks the temperature line with NaN and
    leaves the heater band empty, instead of drawing across it.
    """
    recent = [sample for sample in samples if sample[0] >= now - span_s]
    group = max(1, math.ceil(len(recent) / TREND_MAX_POINTS))
    # Split at missing stretches before averaging, so a group never spans one.
    segments: list[list[tuple[float, float, float]]] = []
    for sample in recent:
        if segments and sample[0] - segments[-1][-1][0] <= TREND_GAP_S:
            segments[-1].append(sample)
        else:
            segments.append([sample])
    xs: list[float] = []
    temps: list[float] = []
    heater: list[float] = []
    for number, segment in enumerate(segments):
        if number > 0:
            for edge_s in (segments[number - 1][-1][0] + TREND_PERIOD_S, segment[0][0] - TREND_PERIOD_S):
                xs.append((edge_s - now) / 60)
                temps.append(math.nan)
                heater.append(0.0)
        for index in range(0, len(segment), group):
            chunk = segment[index:index + group]
            xs.append((chunk[-1][0] - now) / 60)
            temps.append(sum(sample[1] for sample in chunk) / len(chunk))
            heater.append(sum(sample[2] for sample in chunk) / len(chunk))
    return xs, temps, heater


def _ago_text(ago_s: int) -> str:
    if ago_s == 0:
        return "now"
    if ago_s < 3600:
        return f"−{ago_s // 60} min"
    return f"−{ago_s // 3600} h"


def _temp(value: float | None) -> str:
    return "--.- °C" if value is None else f"{value:.2f} °C"


def _rpm_value(value: float) -> str:
    return f"{round(float(value), 1):g}"


def _rpm(value: float) -> str:
    return f"{_rpm_value(value)} RPM"


def _reported_rpm(state: AppState) -> str:
    # The Longer status frame carries the drive's stored speed setting even when
    # the pump is stopped (0.1 RPM after a stop): only a running pump turns.
    return _rpm(state.pump.actual_rpm) if state.pump.running else "0 RPM"


def _signed_rpm(value: float) -> str:
    number = round(float(value), 1)
    if number == 0.0:
        return "0.0 RPM"
    return f"{number:+.1f} RPM"


def _requested_pump_direction(target_rpm: float) -> str:
    if target_rpm > 0.0:
        return "CW"
    if target_rpm < 0.0:
        return "CCW"
    return "STOP"


def _reported_pump_direction(state: AppState) -> str:
    if state.pump.readback is True and state.pump.direction in {"CW", "CCW"}:
        return state.pump.direction
    return "Unconfirmed"


def _pump_status(state: AppState) -> str:
    if state.pump.confirmation_pending:
        return "Confirming"
    if state.pump.confirmation_error:
        return "Unconfirmed"
    if state.pump.readback is not True:
        return "Unconfirmed"
    return "Running" if state.pump.running else "Stopped"


def _percent(value: float | None) -> str:
    return "--.- %" if value is None else f"{value:.1f} %"


def _number(value: float | None, decimals: int, suffix: str = "") -> str:
    if value is None:
        return f"--{suffix}"
    return f"{value:.{decimals}f}{suffix}"


def _flag(value: bool | None, true_text: str, false_text: str) -> str:
    if value is None:
        return "Unknown"
    return true_text if value else false_text


def _error_text(value: str) -> str:
    if not value or value.upper() == "NONE":
        return "None"
    return value


def _gpio(value: str | bool | None) -> str:
    if value is None:
        return "Unknown"
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    return value


def _bytes(value: int) -> str:
    if value <= 0:
        return "--"
    units = ("B", "KB", "MB", "GB", "TB")
    amount = float(value)
    index = 0
    while amount >= 1024 and index < len(units) - 1:
        amount /= 1024
        index += 1
    return f"{amount:.1f} {units[index]}"


def _describe_recipe_step(step: RecipeStep) -> str:
    def number(value: float | None) -> str:
        return str(value).removesuffix(".0")

    match step.action:
        case RecipeAction.SET_TEMPERATURE:
            return f"Set temperature to {number(step.target_c)} °C"
        case RecipeAction.HEATER_PID_ON:
            return "Start PID heating"
        case RecipeAction.HEATER_OFF:
            return "Stop heating"
        case RecipeAction.WAIT_TEMPERATURE:
            return (
                f"Wait for {number(step.target_c)} °C "
                f"(±{number(step.tolerance_c)} °C, max {number(step.timeout_s)} s)"
            )
        case RecipeAction.WAIT:
            return f"Wait {number(step.seconds)} s"
        case RecipeAction.PUMP_START | RecipeAction.PUMP_SET_RPM:
            assert step.rpm is not None
            if step.rpm == 0:
                return "Stop pump (0 rpm)"
            direction = "CCW" if step.rpm < 0 else "CW"
            action = "Start pump at" if step.action is RecipeAction.PUMP_START else "Set pump speed to"
            return f"{action} {number(abs(step.rpm))} rpm ({direction})"
        case RecipeAction.PUMP_STOP:
            return "Stop pump"
        case RecipeAction.PUMP_PRIME:
            return "Prime pump"
        case RecipeAction.NEOPIXEL:
            state = "on" if step.enabled else "off"
            return f"NeoPixel {state} · brightness {step.brightness}%"


def _storage_label(mode: str) -> str:
    return "External disk" if mode == "external" else "Internal Raspberry Pi"


def _read_picture_preview(path: str) -> QImage:
    reader = QImageReader(path)
    size = reader.size()
    if size.isValid():
        reader.setScaledSize(size.scaled(QSize(640, 480), Qt.AspectRatioMode.KeepAspectRatio))
    return reader.read()


def _clamp_float(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _clamp_int(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, value))
