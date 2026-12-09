#!/usr/bin/env python3
"""Exercise the actual window and V2 client with synthetic images and a local PTY."""

import argparse
import faulthandler
import json
import os
import pty
import resource
import select
import sys
import tempfile
import threading
import time
from pathlib import Path

from sample_process import sample

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import numpy as np
from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import (
    QMediaCaptureSession, QMediaFormat, QMediaRecorder, QVideoFrame, QVideoFrameInput,
)
from PySide6.QtWidgets import QApplication

from microplaite_ui.core.controller import AppController
from microplaite_ui.esp32.v2_client import V2Client
from microplaite_ui.esp32.v2_serial_transport import SerialV2Transport
from microplaite_ui.esp32.v2_session import V2Session
from microplaite_ui.esp32.v2_ui_client import V2UiClient
from microplaite_ui.services.preferences import PreferencesStore
from microplaite_ui.services.recipes import RecipeStore
from microplaite_ui.services.status_csv_logger import StatusCsvLogger
from microplaite_ui.services.timelapse import TimelapseSettings
from microplaite_ui.ui.main_window import MainWindow


class Wire:
    def __init__(self, pid_mode, response_ms):
        self.master, self.slave = pty.openpty()
        self.port = os.ttyname(self.slave)
        assert self.port.startswith("/dev/pts/")
        self.pid_mode = pid_mode
        self.response_s = response_ms / 1000
        self.events = []
        self.drop = False
        self.drop_one_status = False
        self.started = self.last_heartbeat = time.monotonic()
        self.active = False
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve, name="DiagnosticPTY", daemon=True)
        self.thread.start()

    def serve(self):
        pending = bytearray()
        while not self.stop.is_set():
            if not select.select([self.master], [], [], 0.05)[0]:
                continue
            pending.extend(os.read(self.master, 4096))
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                request = json.loads(line)
                now = time.monotonic()
                command = request["cmd"]
                drop = self.drop or (self.drop_one_status and command == "STATUS")
                if self.drop_one_status and command == "STATUS":
                    self.drop_one_status = False
                self.events.append((now, command, request["id"], drop))
                if drop:
                    continue
                if command in {"SYNC", "HEARTBEAT"}:
                    self.last_heartbeat = now
                    self.active = True
                reply = {"v": 2, "id": request["id"], "type": "OK", "cmd": command}
                if command == "STATUS":
                    reply.update(
                        type="STATUS",
                        uptime_ms=int((now - self.started) * 1000),
                        temp_c=24.0,
                        temperature_valid=True,
                        heater_mode="PID" if self.pid_mode else "IDLE",
                        heater_gpio_on=False,
                        safety="OK",
                        system_state="RUNNING" if self.pid_mode else "READY",
                        comm_state="ACTIVE" if self.active else "NO_SESSION",
                        session_active=self.active,
                        heartbeat_age_ms=int((now - self.last_heartbeat) * 1000),
                    )
                if not self.stop.wait(self.response_s):
                    os.write(self.master, (json.dumps(reply) + "\n").encode())

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1)
        os.close(self.master)
        os.close(self.slave)


class TracedClient(V2Client):
    def __init__(self, port):
        super().__init__(SerialV2Transport(port))
        self.failures = []
        self.acknowledged_heartbeat_ids = set()

    def _exchange(self, command, fields, expected_type, **kwargs):
        try:
            response = super()._exchange(command, fields, expected_type, **kwargs)
        except Exception as exc:
            self.failures.append((time.monotonic(), command, type(exc).__name__, str(exc)))
            raise
        if command == "HEARTBEAT":
            self.acknowledged_heartbeat_ids.add(response.request_id)
        return response


class Camera:
    """Provide one constant RGB array or a single bounded wait without a device."""
    def __init__(self, delay_s=0.0):
        self.delay_s = delay_s
        self.array = np.full((120, 160, 3), 127, dtype=np.uint8)
        self.closed = False

    def capture_array(self, name):
        assert name == "main" and not self.closed
        if self.delay_s:
            time.sleep(self.delay_s)
            self.delay_s = 0.0
        return self.array

    def stop(self):
        self.closed = True

    def close(self):
        self.closed = True


class Window(MainWindow):
    def __init__(self, controller, root):
        self.root = root
        self.frames = []
        self.camera_delay = 0.0
        self.open_cameras = []
        self.video_codec = None
        super().__init__(controller, PreferencesStore(root / "prefs.json"), RecipeStore(root / "recipes"))
        self.timelapse_service.resolve_storage_path = lambda mode: root / "images"
        self.timelapse_service.external_storage_path = lambda: None

    def _load_latest_picture_preview(self):
        pass

    def _start_usb_camera(self, mode, require_qt_recorder=False):
        assert not require_qt_recorder
        camera = Camera(self.camera_delay)
        self.open_cameras.append(camera)
        self._picamera = camera
        self._camera_backend = "picamera2"
        self._camera_mode = mode
        self._picamera_timer.start(250)
        self._capture_picamera_frame()
        return True

    def _capture_picamera_frame(self):
        if self._picamera is not None:
            super()._capture_picamera_frame()
            self.frames.append(time.monotonic())

    def _timelapse_settings(self):
        return TimelapseSettings(interval_s=1.0, light_duration_s=0.04, total_duration_s=3.0)

    def _create_video_recorder(self, destination):
        recorder = super()._create_video_recorder(destination)
        if self.video_codec is not None:
            media_format = recorder.mediaFormat()
            media_format.setVideoCodec(self.video_codec)
            recorder.setMediaFormat(media_format)
            recorder.setVideoFrameRate(10)
        return recorder


def spin(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def stats(values):
    if not values:
        return {}
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "min": round(ordered[0], 2),
        "median": round(ordered[len(ordered) // 2], 2),
        "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 2),
        "max": round(ordered[-1], 2),
    }


def delta_ms(timestamps):
    return [(after - before) * 1000 for before, after in zip(timestamps, timestamps[1:])]


def video_trial(window, size, seconds):
    image = QImage(*size, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.gray)
    frame = QVideoFrame(image)
    source = QVideoFrameInput()
    session = QMediaCaptureSession()
    session.setVideoFrameInput(source)
    window._camera_session = session
    counts = []
    writer_states = []
    for i in range(3):
        accepted = 0
        target = window.root / f"synthetic-{i}.mp4"
        assert window._start_video_recording(target)
        recorder = window._video_recorder
        assert recorder is not None
        timer = QTimer()

        def send():
            nonlocal accepted
            image_frame = QVideoFrame(frame)
            image_frame.setStartTime(accepted * 100_000)
            image_frame.setEndTime((accepted + 1) * 100_000)
            if source.sendVideoFrame(image_frame):
                accepted += 1
                window.frames.append(time.monotonic())

        timer.timeout.connect(send)
        timer.start(100)
        spin(seconds * 1000)
        timer.stop()
        spin(500)
        writer_states.append(recorder.recorderState().name)
        window._stop_video_recording()
        spin(400)
        counts.append([accepted, target.stat().st_size if target.exists() else 0])
    return {
        "video_input_pixels": list(size),
        "frames_and_mp4_bytes": counts,
        "states_after_frame_silence": writer_states,
        "recorder_children_after_stop": len(window.findChildren(QMediaRecorder)),
    }


def exercise(case, window, wire, seconds):
    if case == "baseline":
        spin(seconds * 1000)
        return {}
    if case == "latched":
        window._camera_mode = "live"
        window.timelapse_service.set_live_running(True)
        image = QImage(4032, 3040, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.gray)
        window._show_camera_frame(QVideoFrame(image))
        window.frames.append(time.monotonic())
        spin(seconds * 1000)
        return {"stale_image_pixels": [4032, 3040]}
    if case in {"video", "video-small", "video-h264"}:
        if case == "video-h264":
            window.video_codec = QMediaFormat.VideoCodec.H264
        size = (320, 240) if case == "video-small" else (640, 480)
        return video_trial(window, size, seconds)
    if case in {"photos", "photo-burst"}:
        for i in range(10):
            window._test_capture()
            if case == "photos" and i < 9:
                spin(1100)
        files = list((window.root / "images").glob("*.jpg"))
        saves = sum(line.startswith("capture saved:") for line in window.controller.logs)
        return {"photos_attempted": 10, "photo_files": len(files), "recent_save_messages": saves,
                "cameras_closed": sum(c.closed for c in window.open_cameras)}
    if case == "timelapse":
        window._start_timelapse()
        spin(3600)
        result = window.timelapse_service.snapshot()
        assert result.frames_captured == 3 and not result.running, result
        return {"timelapse_frames": result.frames_captured, "error": result.error}
    if case == "cycles":
        for _ in range(100):
            window._start_live_video()
            window._stop_live_video()
            spin(5)
        assert all(camera.closed for camera in window.open_cameras)
        return {"start_stop_cycles": len(window.open_cameras)}
    if case == "stall":
        window.camera_delay = 2.2
        faulthandler.dump_traceback_later(1.0)
        QTimer.singleShot(500, window._start_live_video)
        try:
            spin(4000)
        finally:
            faulthandler.cancel_dump_traceback_later()
        return {"capture_array_delay_s": window.camera_delay}

    window._start_live_video()
    if case == "pages":
        page_changes = []
        window.pages.currentChanged.connect(page_changes.append)
        for i in range(100):
            window.pages.setCurrentIndex((i + 1) % window.pages.count())
            window._set_camera_zoom(1.0 + ((i + 1) % 5) * 0.25)
            spin(25)
        assert len(page_changes) == 100
        return {"page_changes": len(page_changes), "zoom_updates": 100}
    if case == "status-only":
        spin(1000)
        wire.drop_one_status = True
        spin(2600)
        controller = window.controller
        assert controller.client.session_state == "READY" and controller.client.session.heartbeat_running
        assert controller.state.comm_state == "LOST" and not controller.state.connected
        return {"displayed_comm_state": controller.state.comm_state,
                "heartbeat_running": controller.client.session.heartbeat_running}
    if case == "lost":
        assert window.controller.start_logging() is not None
        spin(1200)
        wire.drop = True
        spin(3200)
        state = window.controller.client.session_state
        assert state == "LOST" and not window.controller.client.session.heartbeat_running
        assert not window.controller.logging_active
        wire.drop = False
        spin(700)
        assert window.controller.client.session_state == "LOST"
        window.controller.reconnect()
        assert window.controller.client.session_state == "READY"
        spin(600)
        return {"session_before_reconnect": state, "session_after_reconnect": "READY"}
    spin(seconds * 1000)
    return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=(
        "baseline", "preview", "latched", "cycles", "pages", "photos", "photo-burst",
        "video", "video-small", "video-h264", "timelapse", "stall", "lost", "status-only",
    ))
    parser.add_argument("--seconds", type=int, default=6)
    parser.add_argument("--pid-status", action="store_true")
    parser.add_argument("--response-ms", type=int, default=15)
    args = parser.parse_args()
    faulthandler.enable()

    with tempfile.TemporaryDirectory(prefix="microplaite-camera-diag-") as scratch:
        root = Path(scratch)
        os.environ["XDG_RUNTIME_DIR"] = scratch
        app = QApplication([])
        wire = Wire(args.pid_status, args.response_ms)
        client = TracedClient(wire.port)
        session = V2Session(client)
        controller = AppController(V2UiClient(session), StatusCsvLogger(root / "status"))
        controller.open_connection()
        assert session.state.value == "READY"
        window = Window(controller, root)
        window.show()
        spin(350)

        ticks = []
        timer = QTimer()
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.timeout.connect(lambda: ticks.append(time.monotonic()))
        timer.start(20)
        proc = Path("/proc/self")
        before = sample(proc)
        started = time.monotonic()
        try:
            detail = exercise(args.case, window, wire, args.seconds)
            ended = time.monotonic()
            after = sample(proc)
            usage = resource.getrusage(resource.RUSAGE_SELF)
            events = [event for event in wire.events if started <= event[0] <= ended]
            failures = [item[1:] for item in client.failures]
            heartbeats = [now for now, cmd, request_id, _ in events if cmd == "HEARTBEAT" and
                          request_id in client.acknowledged_heartbeat_ids]
            result = {
                "case": args.case,
                "pid_status_simulated": args.pid_status,
                "seconds": round(ended - started, 3),
                "cpu_percent_of_one_core": round((after["cpu_ticks"] - before["cpu_ticks"]) /
                                                 os.sysconf("SC_CLK_TCK") * 100 / (ended - started), 2),
                "rss_kib_before_and_after": [before["rss_kib"], after["rss_kib"]],
                "peak_rss_kib": max(usage.ru_maxrss, after["peak_rss_kib"]),
                "threads_before_and_after": [before["threads"], after["threads"]],
                "fds_before_and_after": [before["fds"], after["fds"]],
                "gui_20ms_timer_gap_ms": stats(delta_ms([started, *ticks, ended])),
                "heartbeat_acknowledged_gap_ms": stats(delta_ms(heartbeats)),
                "heartbeats_received": len(heartbeats),
                "status_requests": sum(event[1] == "STATUS" for event in events),
                "dropped_replies": [event[1:3] for event in events if event[3]],
                "v2_exceptions": failures,
                "frames": len(window.frames),
                "frame_gap_ms": stats(delta_ms(window.frames)),
                "session": session.state.value,
                **detail,
            }
            print(json.dumps(result, indent=2), flush=True)
            if args.case == "photos":
                assert detail["photo_files"] == 10, detail
            assert args.case in {"lost", "status-only"} or (session.state.value == "READY" and not failures)
        finally:
            timer.stop()
            window.close()
            wire.close()
        app.quit()


if __name__ == "__main__":
    main()
