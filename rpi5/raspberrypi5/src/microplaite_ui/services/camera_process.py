"""Supervise the camera process without waiting on it from Qt."""

import json
import logging
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QIODevice, QObject, QProcess, QProcessEnvironment, QTimer, Signal
from PySide6.QtGui import QImage

from microplaite_ui.config import app_log_dir
from microplaite_ui.services.storage import StorageError

LOGGER = logging.getLogger(__name__)
WORKER_LOG_MAX_BYTES = 2 * 1024 * 1024


def publish(path, data):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(data), encoding="utf-8")
    pending.replace(path)


def read_message(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class CameraProcess(QObject):
    frame_ready = Signal(QImage)
    status_changed = Signal(str, str)
    video_saved = Signal(str)
    video_stopped = Signal(str)

    START_TIMEOUT = 6.0
    FRAME_TIMEOUT = 2.5
    STOP_TIMEOUT = 4.0
    RETRY_DELAY = 2.0
    CAPTURE_TIMEOUT = 5.0
    RSS_LIMIT_KIB = 384 * 1024
    # A recording is cut into parts: a FAT32 file stops at 4 GiB (~4.5 h at
    # 2 Mbit/s) and an MP4 is unreadable if its worker is killed before it is
    # finalized. 30 min is ~450 MB; the next part starts within a few seconds.
    VIDEO_SEGMENT_S = 30 * 60

    def __init__(self, parent=None):
        super().__init__(parent)
        self._process = QProcess(self)
        self._process.setStandardOutputFile(QProcess.nullDevice())
        self._process.setStandardErrorFile(QProcess.nullDevice())
        env = QProcessEnvironment.systemEnvironment()
        src = str(Path(__file__).resolve().parents[2])
        python_path = env.value("PYTHONPATH")
        env.insert("PYTHONPATH", os.pathsep.join(filter(None, (src, python_path))))
        self._process.setProcessEnvironment(env)
        self._process.finished.connect(self._exited)
        self._process.errorOccurred.connect(self._process_error)
        self._timer = QTimer(self)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self._poll)
        self._folder = None
        self._capture_slot = None
        self._mode = None
        self._video = None
        self._device = ""
        self._attempt = 0
        self._retry_at = 0.0
        self._stop_at = None
        self._segment_end = None
        self._rollover = False
        self._status = ("idle", "")

    @property
    def busy(self):
        return self._mode is not None or self._folder is not None

    @property
    def state(self):
        return self._status[0]

    def start(self, mode, video=None):
        if self.busy:
            return False
        self._mode = mode
        self._video = video
        self._attempt = 0
        self._device = ""
        self._launch()
        self._timer.start()
        return True

    def stop(self):
        self._mode = None
        if self._folder is not None:
            self._request_stop()
        else:
            self._idle()

    def capture(self, destination):
        """Request one fresh frame from a timelapse or photo thread."""
        slot = self._capture_slot
        if slot is None:
            raise RuntimeError("Camera unavailable")
        folder, cancelled = slot
        token = uuid.uuid4().hex
        deadline = time.monotonic() + self.CAPTURE_TIMEOUT
        publish(folder / "photo.json", {
            "token": token, "path": str(destination.resolve()), "deadline": deadline,
        })
        while time.monotonic() < deadline and not cancelled.wait(0.05):
            reply = read_message(folder / "photo-result.json")
            if reply.get("token") == token:
                if reply.get("storage_error"):
                    raise StorageError("Could not write photo to storage", reply["error"])
                if reply.get("error"):
                    raise RuntimeError(reply["error"])
                return QImage(str(folder / "photo-preview.jpg"))
        raise RuntimeError("Camera capture interrupted" if cancelled.is_set() else "Camera capture timed out")

    def _set_status(self, state, detail=""):
        if self._status != (state, detail):
            level = logging.WARNING if state in {"retry", "error"} else logging.INFO
            LOGGER.log(level, "Camera %s%s", state, f": {detail}" if detail else "")
            self._status = (state, detail)
            self.status_changed.emit(state, detail)

    def _worker_args(self, folder):
        video = self._video
        if video and self._attempt > 1:
            video = video.with_name(f"{video.stem}_part{self._attempt:02d}{video.suffix}")
        return ["-B", "-m", "microplaite_ui.services.camera_worker",
                str(folder), self._mode, str(video or ""), self._device]

    def _launch(self):
        self._attempt += 1
        self._folder = tempfile.TemporaryDirectory(prefix="microplaite-camera-")
        folder = Path(self._folder.name)
        self._capture_slot = folder, threading.Event()
        self._status_stamp = self._preview_stamp = None
        self._deadline = time.monotonic() + self.START_TIMEOUT
        self._stop_at = None
        self._rollover = False
        self._segment_end = time.monotonic() + self.VIDEO_SEGMENT_S if self._video else None
        self._set_status("opening")
        self._redirect_worker_stderr()
        self._process.start(sys.executable, self._worker_args(folder))

    def _redirect_worker_stderr(self):
        # Keep native camera and encoder messages, bounded to one previous copy.
        path = app_log_dir() / "camera-worker.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > WORKER_LOG_MAX_BYTES:
                path.replace(path.with_name(path.name + ".1"))
        except OSError as exc:
            LOGGER.warning("Camera worker log unavailable (%s): %s", path, exc)
            self._process.setStandardErrorFile(QProcess.nullDevice())
            return
        self._process.setStandardErrorFile(str(path), QIODevice.OpenModeFlag.Append)

    def _poll(self):
        now = time.monotonic()
        if self._folder is None:
            if self._mode is not None and now >= self._retry_at:
                self._launch()
            return
        if self._stop_at is not None:
            if now >= self._stop_at:
                self._process.kill()
            return
        folder = Path(self._folder.name)
        try:
            stamp = (folder / "status.json").stat().st_mtime_ns
        except OSError:
            stamp = None
        if stamp is not None and stamp != self._status_stamp:
            self._status_stamp = stamp
            status = read_message(folder / "status.json")
            self._device = status.get("device") or self._device
            if status.get("state") == "error":
                self._fail(status.get("detail", "Camera error"))
                return
            if status.get("state") == "low_space":
                self._end_video(status.get("detail", "Video stopped: disk space low"))
                self._request_stop()
                return
            if status.get("state") == "ready":
                self._deadline = now + self.FRAME_TIMEOUT
                self._set_status("ready")
            if status.get("state") == "recording":
                self._deadline = now + self.FRAME_TIMEOUT
                self._set_status("recording")
        if now >= self._deadline:
            self._fail("No frames received from camera")
            return
        if self._rss_kib() >= self.RSS_LIMIT_KIB:
            self._fail("Camera memory limit exceeded")
            self._process.kill()
            return
        if self._segment_end is not None and now >= self._segment_end and self.state == "recording":
            LOGGER.info("Video part %d complete, starting the next one", self._attempt)
            self._rollover = True
            self._request_stop()
            return
        if self.state in {"ready", "recording"}:
            preview = folder / "preview.jpg"
            try:
                stamp = preview.stat().st_mtime_ns
            except OSError:
                return
            if stamp != self._preview_stamp:
                self._preview_stamp = stamp
                image = QImage(str(preview))
                if not image.isNull():
                    self.frame_ready.emit(image)

    def _rss_kib(self):
        if sys.platform.startswith("linux") and self._process.processId():
            try:
                with open(f"/proc/{self._process.processId()}/status", encoding="ascii") as status:
                    for line in status:
                        if line.startswith("VmRSS:"):
                            return int(line.split()[1])
            except OSError:
                pass
        return 0

    def _end_video(self, detail):
        if self._video is None:
            return
        LOGGER.error("%s", detail)
        self._video = None
        self._rollover = True
        self.video_stopped.emit(detail)

    def _fail(self, detail):
        if self._mode == "test_capture":
            self._mode = None
            self._set_status("error", detail)
        else:
            self._set_status("retry", detail)
        self._request_stop()

    def _request_stop(self):
        if self._stop_at is None:
            self._stop_at = time.monotonic() + self.STOP_TIMEOUT
            self._capture_slot[1].set()
            try:
                (Path(self._folder.name) / "stop").touch()
            except OSError:
                self._process.kill()

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._exited()

    def _exited(self, *_):
        if self._folder is None:
            return
        folder = Path(self._folder.name)
        self._capture_slot[1].set()
        self._capture_slot = None
        video = read_message(folder / "video.json")
        status = read_message(folder / "status.json")
        if status.get("state") == "low_space":
            self._end_video(status.get("detail", "Video stopped: disk space low"))
        stopped = self._stop_at is not None
        rollover, self._rollover = self._rollover, False
        self._folder.cleanup()
        self._folder = None
        if video.get("path"):
            LOGGER.info("Video saved: %s", video["path"])
            self.video_saved.emit(video["path"])
        if (not stopped or self._mode is not None) and not rollover:
            detail = status.get("detail") or "Camera process exited"
            if self._mode == "test_capture":
                self._mode = None
                self._set_status("error", detail)
            elif self._mode is not None and self.state != "retry":
                self._set_status("retry", detail)
        if self._mode is not None:
            self._retry_at = time.monotonic() + (0.0 if rollover else self.RETRY_DELAY)
        else:
            self._idle()

    def _idle(self):
        self._timer.stop()
        self._set_status("idle")
