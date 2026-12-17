"""GUI entry points."""

from __future__ import annotations

import logging
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QLockFile, QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication

from microplaite_ui.config import DEFAULT_BAUDRATE, app_log_dir, default_serial_port
from microplaite_ui.core.controller import AppController
from microplaite_ui.esp32.client import Esp32Client
from microplaite_ui.esp32.v2_client import V2Client
from microplaite_ui.esp32.v2_serial_transport import SerialV2Transport
from microplaite_ui.esp32.v2_session import V2Session
from microplaite_ui.esp32.v2_ui_client import V2UiClient
from microplaite_ui.services.heartbeat import PING_PERIOD_S, Heartbeat
from microplaite_ui.services.phone_alerts import PhoneAlerts
from microplaite_ui.services.run_marker import RunMarker
from microplaite_ui.services.web_view import WebView
from microplaite_ui.ui.main_window import MainWindow
from microplaite_ui.ui.screen_sleep import ScreenSleep

LOGGER = logging.getLogger(__name__)
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s"
LOG_FILE_NAME = "microplaite.log"
LOG_FILE_MAX_BYTES = 5 * 1024 * 1024
LOG_FILE_BACKUPS = 10
RUN_MARKER_FILE_NAME = "microplaite-running.json"


def create_v2_ui_client(
    port: str | None = None,
    baudrate: int = DEFAULT_BAUDRATE,
) -> V2UiClient:
    transport = SerialV2Transport(port or default_serial_port(), baudrate)
    LOGGER.info("ESP32 serial port: %s at %d baud", transport.port, baudrate)
    client = V2Client(transport)
    return V2UiClient(V2Session(client))


def configure_logging(log_dir: Path | None = None) -> Path | None:
    """Log to stderr and to a bounded rotating file that survives restarts."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in [item for item in root.handlers if getattr(item, "microplaite", False)]:
        root.removeHandler(handler)
        handler.close()
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    path = (log_dir or app_log_dir()) / LOG_FILE_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                path,
                maxBytes=LOG_FILE_MAX_BYTES,
                backupCount=LOG_FILE_BACKUPS,
                encoding="utf-8",
            )
        )
    except OSError as exc:
        print(f"Application log file unavailable ({path}): {exc}", file=sys.stderr)
        path = None
    formatter = logging.Formatter(LOG_FORMAT)
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.microplaite = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    # A dying worker thread must leave a trace instead of failing silently.
    sys.excepthook = _log_uncaught_exception
    threading.excepthook = _log_thread_exception
    return path


def _log_uncaught_exception(exc_type, exc, traceback) -> None:
    LOGGER.critical("Uncaught exception", exc_info=(exc_type, exc, traceback))


def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
    name = args.thread.name if args.thread is not None else "unknown"
    LOGGER.critical(
        "Uncaught exception in thread %s",
        name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def _close_on_sigterm(window: MainWindow) -> None:
    """systemd stops the app with SIGTERM: close it like the window close button.

    Python runs the handler when Qt next calls back into Python (200 ms UI timer).
    """

    def handler(signum, frame) -> None:
        LOGGER.info("SIGTERM received, closing Microplaite Control")
        window.close()

    signal.signal(signal.SIGTERM, handler)


def _acquire_instance_lock() -> QLockFile | None:
    runtime_location = QStandardPaths.writableLocation(QStandardPaths.RuntimeLocation)
    lock_directory = (
        Path(runtime_location)
        if runtime_location
        else Path.home() / ".cache" / "microplaite"
    )
    lock_directory.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(lock_directory / "microplaite-control.lock"))
    if not lock.tryLock(0):
        return None
    return lock


def run_gui(
    client: Esp32Client | None = None,
    port: str | None = None,
    *,
    fullscreen: bool = False,
) -> int:
    app = QApplication(sys.argv)
    instance_lock = _acquire_instance_lock()
    if instance_lock is None:
        print("Microplaite Control is already running.", file=sys.stderr)
        return 2
    log_path = configure_logging()
    LOGGER.info("Starting Microplaite Control, application log: %s", log_path)
    selected_client = client or create_v2_ui_client(port)
    controller = AppController(
        selected_client, run_marker=RunMarker(app_log_dir() / RUN_MARKER_FILE_NAME)
    )
    controller.recover_previous_run()
    if getattr(selected_client, "requires_active_session", False):
        controller.open_connection()
    # Screen sleep only on the bench touchscreen (fullscreen), never on a desktop.
    screen_sleep = ScreenSleep() if fullscreen else None
    if screen_sleep is not None:
        app.installEventFilter(screen_sleep)
    window = MainWindow(
        controller, phone_alerts=PhoneAlerts.from_file(), screen_sleep=screen_sleep
    )
    _close_on_sigterm(window)
    heartbeat = Heartbeat.from_file()
    if heartbeat is not None:
        heartbeat.ping()
        heartbeat_timer = QTimer(window)
        heartbeat_timer.timeout.connect(heartbeat.ping)
        heartbeat_timer.start(PING_PERIOD_S * 1000)
    if fullscreen:
        window.showFullScreen()
    else:
        window.show()
    web_view = WebView.start(window.web_image)
    exit_code = app.exec()
    if web_view is not None:
        web_view.shutdown()
    return exit_code


def main() -> None:
    raise SystemExit(run_gui())


if __name__ == "__main__":
    main()
