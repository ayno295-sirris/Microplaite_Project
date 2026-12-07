"""CSV logging for ESP32 V2 status snapshots."""

from __future__ import annotations

import csv
import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import TextIO

from microplaite_ui.core.state import AppState
from microplaite_ui.services.storage import INTERNAL_CSV_STORAGE, unique_path, usb_storage_path

LOGGER = logging.getLogger(__name__)
USB_LOG_DIRECTORY = Path("Microplaite") / "logs"
# Rows are written and flushed by a writer thread: a slow or stalled USB key must
# never block the GUI thread, which keeps the ESP32 session supervised. About 3
# STATUS rows per second, so the queue covers a stall of a few minutes.
WRITE_QUEUE_ROWS = 600
# stop() runs on the GUI thread: wait less than the 2 s supervision window.
STOP_JOIN_TIMEOUT_S = 1.0
USB_MISSING_MESSAGE = "Pas de clé USB détectée."
CSV_COLUMNS = (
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
)


class StatusCsvLogger:
    """Own one CSV file and append one row per received V2 STATUS.

    write_status() only queues the row; a writer thread writes and flushes it.
    A write error ends the writer, and the next write_status() raises it.

    Without log_dir the CSV goes to the USB key; when the key is missing or not
    writable, start() falls back to fallback_dir on the SD card and records why
    in fallback_reason.
    """

    def __init__(
        self,
        log_dir: Path | None = None,
        *,
        fallback_dir: Path | None = INTERNAL_CSV_STORAGE,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.log_dir = log_dir
        self.fallback_dir = fallback_dir if log_dir is None else None
        self.fallback_reason = ""
        self._now = now or (lambda: datetime.now().astimezone())
        self._monotonic = monotonic or time.monotonic
        self._rows: queue.Queue[dict | None] | None = None
        self._thread: threading.Thread | None = None
        self._write_error: OSError | None = None
        self.path: Path | None = None

    @property
    def active(self) -> bool:
        return self._thread is not None

    @property
    def on_usb(self) -> bool:
        return self.active and self.log_dir is None and not self.fallback_reason

    def start(self) -> Path:
        if self.active:
            assert self.path is not None
            return self.path

        self.fallback_reason = ""
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            return self._start_in(self.log_dir, self.log_dir)
        try:
            return self._start_on_usb()
        except OSError as exc:
            if self.fallback_dir is None:
                raise
            return self.start_fallback(str(exc))

    def start_fallback(self, reason: str) -> Path:
        """Start a CSV on the SD card because the USB key cannot be used."""
        if self.fallback_dir is None:
            raise OSError(reason)
        LOGGER.warning("CSV logging falls back to the SD card: %s", reason)
        self.fallback_dir.mkdir(parents=True, exist_ok=True)
        path = self._start_in(self.fallback_dir, self.fallback_dir)
        self.fallback_reason = reason
        return path

    def _start_on_usb(self) -> Path:
        mount = usb_storage_path()
        if mount is None:
            raise OSError(USB_MISSING_MESSAGE)

        try:
            mount_fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError as exc:
            raise OSError(USB_MISSING_MESSAGE) from exc
        try:
            # Hold the mounted directory open while creating the file so an
            # unmount cannot redirect writes to the directory beneath it.
            mounted_root = Path(f"/proc/self/fd/{mount_fd}")
            if not mount.is_mount() or not mounted_root.samefile(mount):
                raise OSError(USB_MISSING_MESSAGE)
            log_dir = mounted_root / USB_LOG_DIRECTORY
            for directory in (log_dir.parent, log_dir):
                if directory.is_symlink():
                    raise OSError("Le dossier des logs USB est un lien symbolique.")
                directory.mkdir(exist_ok=True)
                if directory.stat().st_dev != os.fstat(mount_fd).st_dev:
                    raise OSError("Le dossier des logs est sur un autre support.")
            return self._start_in(log_dir, mount / USB_LOG_DIRECTORY)
        finally:
            os.close(mount_fd)

    def _start_in(self, log_dir: Path, reported_dir: Path) -> Path:
        stamp = self._now().strftime("%Y-%m-%d_%H%M%S")
        path = unique_path(log_dir, f"microplaite_{stamp}", ".csv")
        csv_file = path.open("x", newline="", encoding="utf-8", buffering=1)
        writer = csv.DictWriter(csv_file, fieldnames=CSV_COLUMNS)
        try:
            writer.writeheader()
            csv_file.flush()
        except OSError:
            with suppress(OSError):
                csv_file.close()
            raise
        self.path = reported_dir / path.name
        self._write_error = None
        self._rows = queue.Queue(maxsize=WRITE_QUEUE_ROWS)
        self._thread = threading.Thread(
            target=self._write_rows,
            args=(csv_file, writer, self._rows),
            name="MicroplaiteCsvWriter",
            daemon=True,
        )
        self._thread.start()
        return self.path

    def _write_rows(self, csv_file: TextIO, writer: csv.DictWriter, rows: queue.Queue) -> None:
        try:
            while (row := rows.get()) is not None:
                writer.writerow(row)
                csv_file.flush()
        except OSError as exc:
            LOGGER.error("CSV write failed: %s", exc)
            self._write_error = exc
        finally:
            try:
                csv_file.close()
            except OSError as exc:
                LOGGER.error("CSV close failed: %s", exc)
                self._write_error = self._write_error or exc

    def write_status(self, state: AppState) -> None:
        if self._rows is None or self._thread is None:
            return
        if not self._thread.is_alive():
            error, self._write_error = self._write_error, None
            raise error or OSError("CSV writer stopped")
        row = {
            "timestamp_iso": self._now().isoformat(timespec="seconds"),
            "rpi_monotonic_ms": int(self._monotonic() * 1000),
            "esp32_uptime_ms": state.uptime_ms,
            "temp_c": state.temp_c,
            "temperature_valid": state.temperature_valid,
            "temperature_fault": state.temperature_fault,
            "heater_target_c": state.heater_target_c,
            "heater_mode": state.heater_mode,
            "heater_output_percent": state.heater_output_percent,
            "heater_gpio_on": state.heater_gpio_on,
            "safety": state.safety,
            "last_error": state.last_error,
            "error_latched": state.error_latched,
            "pump_running": state.pump_running,
            "pump_rpm": state.pump_rpm,
            "pump_full_speed": state.pump_full_speed,
            "pump_readback_valid": state.pump_readback_valid,
            "system_state": state.system_state,
            "comm_state": state.comm_state,
            "session_active": state.session_active,
            "heartbeat_age_ms": state.heartbeat_age_ms,
            "neopixel_enabled": state.neopixel_enabled,
            "neopixel_brightness": state.neopixel_brightness,
        }
        try:
            self._rows.put_nowait(row)
        except queue.Full as exc:
            raise OSError("CSV writes stalled: the storage is not responding") from exc

    def stop(self) -> None:
        thread, rows = self._thread, self._rows
        self._thread = None
        self._rows = None
        if thread is None or rows is None:
            return
        try:
            rows.put_nowait(None)
        except queue.Full:
            LOGGER.warning("CSV writer stalled; %s left unfinished", self.path)
            return
        thread.join(STOP_JOIN_TIMEOUT_S)
        if thread.is_alive():
            LOGGER.warning("CSV writer still busy after %.1f s; %s may be incomplete",
                           STOP_JOIN_TIMEOUT_S, self.path)
            return
        if self._write_error is not None:
            error, self._write_error = self._write_error, None
            raise error
