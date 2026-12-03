"""CSV logging for ESP32 V2 status snapshots."""

from __future__ import annotations

import csv
import os
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import TextIO

from microplaite_ui.core.state import AppState
from microplaite_ui.services.storage import unique_path, usb_storage_path

USB_LOG_DIRECTORY = Path("Microplaite") / "logs"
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
    """Own one CSV file and append one row per received V2 STATUS."""

    def __init__(
        self,
        log_dir: Path | None = None,
        *,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.log_dir = log_dir
        self._now = now or (lambda: datetime.now().astimezone())
        self._monotonic = monotonic or time.monotonic
        self._file: TextIO | None = None
        self._writer: csv.DictWriter | None = None
        self.path: Path | None = None

    @property
    def active(self) -> bool:
        return self._file is not None

    def start(self) -> Path:
        if self.active:
            assert self.path is not None
            return self.path

        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            return self._start_in(self.log_dir, self.log_dir)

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
        self._file = csv_file
        self._writer = writer
        return self.path

    def write_status(self, state: AppState) -> None:
        if self._writer is None or self._file is None:
            return
        self._writer.writerow(
            {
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
        )
        self._file.flush()

    def stop(self) -> None:
        csv_file = self._file
        self._file = None
        self._writer = None
        if csv_file is not None:
            csv_file.close()
