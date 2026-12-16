"""Threaded timelapse service with guarded captures and session metadata."""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from microplaite_ui.services.storage import (
    INTERNAL_TIMELAPSE_STORAGE,
    StorageError,
    StorageMount,
    ensure_writable,
    format_bytes,
    free_bytes,
    min_free_bytes,
    mounted_external_storage,
    unique_path,
)

INTERNAL_STORAGE = INTERNAL_TIMELAPSE_STORAGE
STORAGE_CHECK_INTERVAL_S = 1.0
# A camera failure (USB dropout, worker restart in 8-12 s) skips one image and the
# timelapse continues. It ends only after this many failures in a row: 5 min at 10 s.
MAX_CONSECUTIVE_CAPTURE_FAILURES = 30
# Float rounding can place the last photo a hair after the end: it is still due.
END_TOLERANCE_S = 0.001
# The GUI renders at 5 Hz. Mount detection and free space touch the USB key and
# can block for seconds if it stalls, so they run in a background thread and the
# GUI shows the last result, refreshed at most this often.
STORAGE_INFO_REFRESH_S = 5.0
LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class TimelapseSettings:
    storage_mode: str = "internal"
    interval_s: float = 10.0
    brightness_percent: int = 80
    light_duration_s: float = 2.5
    total_duration_s: float = 60.0
    infinite: bool = False


@dataclass(slots=True)
class TimelapseSnapshot:
    status: str = "stopped"
    running: bool = False
    live_running: bool = False
    capture_in_progress: bool = False
    frames_captured: int = 0
    last_file: str = ""
    session_dir: str = ""
    storage_path: str = str(INTERNAL_STORAGE)
    disk_free_bytes: int = 0
    error: str = ""
    storage_error: bool = False
    estimated_frames: int = 0
    estimated_bytes: int = 0
    external_available: bool = False


@dataclass(slots=True)
class _Metadata:
    start: str
    end: str | None
    interval_s: float
    total_duration_s: float | None
    infinite: bool
    brightness_percent: int
    light_duration_s: float
    frames_captured: int
    storage_dir: str
    disk_free_bytes_start: int
    frames_skipped: int = 0
    errors: list[str] = field(default_factory=list)


class TimelapseService:
    def __init__(
        self,
        capture_image: Callable[[Path], Path],
        neopixel_on: Callable[[], None],
        neopixel_off: Callable[[], None],
        set_neopixel_brightness: Callable[[int], None],
        log: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capture_image = capture_image
        self._neopixel_on = neopixel_on
        self._neopixel_off = neopixel_off
        self._set_neopixel_brightness = set_neopixel_brightness
        self._log = log or (lambda message: None)
        self._clock = clock
        self._lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshot = TimelapseSnapshot()
        self._metadata: _Metadata | None = None
        self._settings = TimelapseSettings()
        self._storage_info: dict[str, tuple[Path, bool, int]] = {}
        self._storage_info_at = 0.0
        self._storage_info_thread: threading.Thread | None = None

    def snapshot(self, settings: TimelapseSettings | None = None) -> TimelapseSnapshot:
        with self._lock:
            snap = TimelapseSnapshot(**asdict(self._snapshot))
        if settings is not None:
            if settings.storage_mode == "external" and snap.running:
                # The worker owns storage checks during capture, including disconnects.
                snap.external_available = True
            else:
                info = self._cached_storage_info(settings.storage_mode)
                if info is None:
                    # Not measured yet: do not report a missing disk for one render.
                    snap.external_available = True
                else:
                    path, snap.external_available, snap.disk_free_bytes = info
                    snap.storage_path = str(path)
            snap.estimated_frames = self.estimate_frames(settings)
            snap.estimated_bytes = snap.estimated_frames * 2_000_000
        return snap

    def _cached_storage_info(self, mode: str) -> tuple[Path, bool, int] | None:
        with self._lock:
            info = self._storage_info.get(mode)
            due = info is None or time.monotonic() - self._storage_info_at >= STORAGE_INFO_REFRESH_S
            if not due or self._storage_info_thread is not None:
                return info
            thread = threading.Thread(
                target=self._refresh_storage_info,
                args=(mode,),
                name="MicroplaiteStorageInfo",
                daemon=True,
            )
            self._storage_info_thread = thread
        thread.start()
        return info

    def _refresh_storage_info(self, mode: str) -> None:
        info = None
        try:
            path = self.resolve_storage_path(mode)
            absent = path == Path("/media")
            info = (path, mode == "external" and not absent, 0 if absent else self.free_bytes(path))
        except Exception as exc:  # noqa: BLE001 - reported, the GUI keeps the last value
            self._append_log(f"storage check failed: {exc!r}", logging.WARNING)
        finally:
            with self._lock:
                if info is not None:
                    self._storage_info[mode] = info
                self._storage_info_at = time.monotonic()
                self._storage_info_thread = None

    def set_live_running(self, running: bool) -> bool:
        with self._lock:
            timelapse_running = self._snapshot.running
        if running and timelapse_running:
            message = "Stop timelapse before starting live video"
            self._append_log(message)
            self._set_snapshot(status="timelapse running", live_running=False)
            return False
        if timelapse_running:
            status = "timelapse running"
        else:
            status = "live video active" if running else "stopped"
        updates: dict[str, object] = {"live_running": running, "status": status}
        if running:
            updates["error"] = ""
            updates["storage_error"] = False
        self._set_snapshot(**updates)
        return True

    def start(self, settings: TimelapseSettings) -> bool:
        settings = self._validated(settings)
        if settings.light_duration_s >= settings.interval_s:
            self._set_error(
                "LED stabilization must be shorter than the capture interval"
            )
            return False
        with self._lock:
            already_running = self._snapshot.running
            live_running = self._snapshot.live_running
        if already_running or (self._thread is not None and self._thread.is_alive()):
            self._append_log("timelapse already running")
            return False
        if live_running:
            message = "Stop live video before starting timelapse"
            self._append_log(message)
            self._set_snapshot(status="live video active", error=message)
            return False
        self._metadata = None
        try:
            base, mount = self._prepare_storage(settings)
            session_dir = self._create_session(settings, base, mount)
        except Exception as exc:
            self._report_error(exc, f"starting timelapse, storage={settings.storage_mode}")
            return False
        self._settings = settings
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_timelapse,
            args=(settings, session_dir, mount),
            name="MicroplaiteTimelapse",
            daemon=True,
        )
        self._set_snapshot(
            status="timelapse running",
            running=True,
            error="",
            storage_error=False,
            frames_captured=0,
            last_file="",
            session_dir=str(session_dir),
            storage_path=str(session_dir.parent),
            disk_free_bytes=self._metadata.disk_free_bytes_start,
        )
        device = f", mount={mount.path}, device={mount.device}, mount_id={mount.mount_id}" if mount else ""
        self._append_log(
            f"timelapse started: storage={settings.storage_mode}{device}, session={session_dir}, "
            f"free={self._metadata.disk_free_bytes_start} bytes, interval={settings.interval_s:g}s, "
            f"first photo due in {settings.interval_s:g}s"
        )
        self._thread.start()
        return True

    def stop(self, *, wait: bool = True) -> None:
        """Stop the timelapse; wait=False returns at once for the GUI thread.

        The worker turns the NeoPixel off and marks the snapshot stopped when it
        ends, so the GUI never waits for a capture in progress.
        """
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive():
            if not wait:
                self._set_snapshot(status="stopping")
                self._append_log("timelapse stop requested")
                return
            thread.join(timeout=2.0)
        self._safe_neopixel_off()
        self._set_snapshot(running=False, capture_in_progress=False, status="stopped")
        self._append_log("timelapse stopped")

    def prepare_test_capture(self) -> None:
        self._stop_event.clear()

    def test_capture(self, settings: TimelapseSettings, *, clear_stop: bool = True) -> bool:
        settings = self._validated(settings)
        with self._lock:
            if self._snapshot.running:
                self._append_log("test capture refused because timelapse is running")
                return False
            if self._snapshot.live_running:
                self._append_log("test capture refused because live video is running")
                return False
        try:
            path, mount = self._prepare_storage(settings)
            if clear_stop:
                self.prepare_test_capture()
            destination = unique_path(path, f"test_capture_{_stamp()}", ".jpg")
            return self._capture_once(settings, destination, for_test=True, mount=mount) is not None
        except Exception as exc:
            self._report_error(exc, f"test photo, storage={settings.storage_mode}")
            return False

    def estimate_frames(self, settings: TimelapseSettings) -> int:
        if settings.infinite:
            return 0
        interval = max(1.0, float(settings.interval_s))
        return max(1, int(float(settings.total_duration_s) // interval))

    def resolve_storage_path(self, mode: str) -> Path:
        if mode == "external":
            external = self.external_storage_path()
            if external is None:
                return Path("/media")
            return external / "Microplaite" / "timelapse"
        return INTERNAL_STORAGE

    def external_storage_path(self) -> Path | None:
        try:
            mount = mounted_external_storage()
        except OSError:
            return None
        return mount.path if mount is not None else None

    def free_bytes(self, path: Path) -> int:
        return free_bytes(path)

    def _run_timelapse(
        self, settings: TimelapseSettings, session_dir: Path, mount: StorageMount | None = None,
    ) -> None:
        started = self._clock()
        next_capture = started + settings.interval_s
        image_index = 1
        consecutive_failures = 0
        failed = False
        phase = "waiting for"
        check_mount = mount.check if mount is not None else None
        try:
            while not self._stop_event.is_set():
                if (
                    not settings.infinite
                    and next_capture - started > settings.total_duration_s + END_TOLERANCE_S
                ):
                    break
                phase = "waiting for"
                prelight_start = next_capture - settings.light_duration_s
                if not self._wait_until(prelight_start, check_mount):
                    break
                phase = "preparing or capturing"
                self._set_snapshot(disk_free_bytes=self._check_free_space(session_dir))
                stamp = _stamp()
                destination = self._hour_dir(session_dir, stamp) / f"img_{image_index:06d}_{stamp}.jpg"
                try:
                    saved = self._capture_once(
                        settings,
                        destination,
                        for_test=False,
                        capture_deadline=next_capture,
                        mount=mount,
                    )
                except StorageError:
                    raise
                except Exception as exc:
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_CAPTURE_FAILURES:
                        raise RuntimeError(
                            f"{consecutive_failures} consecutive capture failures, last: {exc}"
                        ) from exc
                    self._skip_failed_capture(exc, image_index)
                else:
                    if saved is None:
                        break
                    consecutive_failures = 0
                image_index += 1
                next_capture += settings.interval_s
                while next_capture - settings.light_duration_s <= self._clock():
                    self._append_log(
                        "capture skipped because previous capture is still running"
                    )
                    next_capture += settings.interval_s
        except Exception as exc:
            failed = True
            self._report_error(exc, f"{phase} photo {image_index}, session={session_dir}")
        finally:
            self._safe_neopixel_off()
            self._finish_metadata(mount)
            snap = self.snapshot()
            status = "error" if failed or snap.status == "error" else "stopped"
            self._append_log(
                f"timelapse ended: status={status}, photos={snap.frames_captured}, session={session_dir}"
            )
            self._set_snapshot(running=False, capture_in_progress=False, status=status)

    def _capture_once(
        self,
        settings: TimelapseSettings,
        destination: Path,
        for_test: bool,
        capture_deadline: float | None = None,
        mount: StorageMount | None = None,
    ) -> Path | None:
        if not self._capture_lock.acquire(blocking=False):
            self._append_log("capture skipped because previous capture is still running")
            return destination
        self._set_snapshot(capture_in_progress=True, status="capture in progress")
        if for_test:
            self._set_snapshot(error="", storage_error=False)
        try:
            if self._stop_event.is_set():
                return None
            self._set_neopixel_brightness(settings.brightness_percent)
            self._neopixel_on()
            if capture_deadline is None:
                capture_deadline = self._clock() + settings.light_duration_s
            check_mount = mount.check if mount is not None else None
            if not self._wait_until(capture_deadline, check_mount):
                return None
            self._append_log(f"capture requested: {destination}")
            try:
                saved = self._capture_image(destination)
            except Exception as exc:
                detail = exc.detail if isinstance(exc, StorageError) else repr(exc)
                self._append_log(f"capture failed: path={destination}; {detail}", logging.WARNING)
                if check_mount is not None:
                    check_mount()
                raise
            frames = self._snapshot.frames_captured + (0 if for_test else 1)
            self._set_snapshot(
                frames_captured=frames,
                last_file=str(saved),
                status="timelapse running" if not for_test else "stopped",
            )
            self._append_log(f"capture saved: {saved}")
            if check_mount is not None:
                check_mount()
            self._update_metadata(frames)
            return saved
        finally:
            self._safe_neopixel_off()
            self._set_snapshot(capture_in_progress=False)
            self._capture_lock.release()

    def _hour_dir(self, session_dir: Path, stamp: str) -> Path:
        # A FAT32 folder holds 65,536 entries and each long file name uses 4, so one
        # folder overflows after ~16,000 images (45 h at 10 s). One folder per hour
        # keeps it under 3,600 images even at the 1 s minimum interval.
        path = session_dir / f"{stamp[:11]}h"
        try:
            path.mkdir(exist_ok=True)
        except OSError as exc:
            raise StorageError("Timelapse storage folder could not be created", f"path={path}; {exc}") from exc
        return path

    def _skip_failed_capture(self, exc: Exception, image_index: int) -> None:
        skipped = 1
        if self._metadata is not None:
            self._metadata.frames_skipped += 1
            skipped = self._metadata.frames_skipped
        message = f"{skipped} image(s) skipped after capture failures; last: {exc}"
        self._append_log(f"photo {image_index} skipped, timelapse continues: {exc!r}", logging.WARNING)
        self._set_snapshot(status="timelapse running", error=message)
        self._update_metadata(self._snapshot.frames_captured)

    def _sleep_light(self, seconds: float) -> None:
        self._wait_until(self._clock() + max(0.0, seconds))

    def _wait_until(self, deadline: float, check_mount: Callable[[], None] | None = None) -> bool:
        while not self._stop_event.is_set():
            if check_mount is not None:
                check_mount()
            remaining = deadline - self._clock()
            if remaining <= 0:
                return not self._stop_event.is_set()
            self._stop_event.wait(min(STORAGE_CHECK_INTERVAL_S, remaining) if check_mount else remaining)
        return False

    def _prepare_storage(self, settings: TimelapseSettings) -> tuple[Path, StorageMount | None]:
        mount = None
        base = INTERNAL_STORAGE
        if settings.storage_mode == "external":
            try:
                mount = mounted_external_storage()
            except OSError as exc:
                raise StorageError("USB storage could not be checked", str(exc)) from exc
            if mount is None:
                raise StorageError("USB storage absent or read-only", "no writable external disk is mounted")
            mount.check()
            base = mount.path / "Microplaite" / "timelapse"
        try:
            self._ensure_writable(base)
        except (OSError, RuntimeError) as exc:
            raise StorageError("Timelapse storage is not writable", f"path={base}; {exc}") from exc
        return base, mount

    def _check_free_space(self, path: Path) -> int:
        try:
            available = shutil.disk_usage(path).free
        except OSError as exc:
            raise StorageError("Timelapse storage folder unavailable", f"path={path}; {exc}") from exc
        reserve = min_free_bytes(path)
        if available < reserve:
            raise StorageError(
                f"Timelapse storage has less than {format_bytes(reserve)} free",
                f"path={path}; free={available} bytes",
            )
        return available

    def _create_session(
        self, settings: TimelapseSettings, base: Path, mount: StorageMount | None,
    ) -> Path:
        session_dir = _unique_dir(base, f"timelapse_{_stamp()}")
        try:
            session_dir.mkdir(exist_ok=False)
        except OSError as exc:
            raise StorageError("Timelapse storage folder could not be created", f"path={session_dir}; {exc}") from exc
        free = self._check_free_space(session_dir)
        self._metadata = _Metadata(
            start=datetime.now().isoformat(timespec="seconds"),
            end=None,
            interval_s=settings.interval_s,
            total_duration_s=None if settings.infinite else settings.total_duration_s,
            infinite=settings.infinite,
            brightness_percent=settings.brightness_percent,
            light_duration_s=settings.light_duration_s,
            frames_captured=0,
            storage_dir=str(session_dir),
            disk_free_bytes_start=free,
        )
        if mount is not None:
            mount.check()
        self._write_metadata(session_dir)
        return session_dir

    def _ensure_writable(self, path: Path) -> None:
        ensure_writable(path)

    def _validated(self, settings: TimelapseSettings) -> TimelapseSettings:
        return TimelapseSettings(
            storage_mode=settings.storage_mode if settings.storage_mode in {"internal", "external"} else "internal",
            interval_s=max(1.0, float(settings.interval_s)),
            brightness_percent=max(0, min(100, int(settings.brightness_percent))),
            light_duration_s=max(0.0, float(settings.light_duration_s)),
            total_duration_s=max(1.0, float(settings.total_duration_s)),
            infinite=bool(settings.infinite),
        )

    def _safe_neopixel_off(self) -> None:
        try:
            self._neopixel_off()
        except Exception as exc:
            self._record_error(f"NeoPixel OFF failed: {exc}")

    def _report_error(self, exc: Exception, context: str) -> None:
        if isinstance(exc, StorageError):
            self._set_error(f"{exc}. Timelapse stopped.", f"{context}; {exc.detail}", storage=True)
        else:
            self._set_error(str(exc), f"{context}; {type(exc).__name__}")

    def _set_error(self, message: str, detail: str = "", *, storage: bool = False) -> None:
        self._record_error(message)
        context = f" ({detail})" if detail else ""
        self._append_log(f"timelapse error: {message}{context}", logging.ERROR)
        self._set_snapshot(
            status="error", running=False, capture_in_progress=False, error=message, storage_error=storage,
        )

    def _record_error(self, message: str) -> None:
        if self._metadata is not None:
            self._metadata.errors.append(message)

    def _update_metadata(self, frames: int) -> None:
        if self._metadata is None:
            return
        self._metadata.frames_captured = frames
        self._write_metadata(Path(self._metadata.storage_dir))

    def _finish_metadata(self, mount: StorageMount | None = None) -> None:
        if self._metadata is None:
            return
        self._metadata.end = datetime.now().isoformat(timespec="seconds")
        try:
            if mount is not None:
                mount.check()
        except StorageError as exc:
            context = f"finalizing metadata, session={self._metadata.storage_dir}"
            if self.snapshot().status == "error":
                self._append_log(f"metadata not finalized: {context}; {exc.detail}", logging.WARNING)
            else:
                self._report_error(exc, context)
        else:
            self._write_metadata(Path(self._metadata.storage_dir))

    def _write_metadata(self, session_dir: Path) -> None:
        if self._metadata is None:
            return
        try:
            (session_dir / "metadata.json").write_text(
                json.dumps(asdict(self._metadata), indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            self._append_log(f"metadata write failed: session={session_dir}; {exc}", logging.WARNING)

    def _set_snapshot(self, **updates: object) -> None:
        with self._lock:
            for key, value in updates.items():
                setattr(self._snapshot, key, value)

    def _append_log(self, message: str, level: int = logging.INFO) -> None:
        LOGGER.log(level, message)
        self._log(message)


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _unique_dir(base: Path, name: str) -> Path:
    candidate = base / name
    index = 2
    while candidate.exists():
        candidate = base / f"{name}_{index}"
        index += 1
    return candidate
