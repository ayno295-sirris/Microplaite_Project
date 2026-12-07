"""Own camera and encoder resources in a disposable process."""

import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QObject, QSaveFile, Qt, QTimer, QUrl
from PySide6.QtGui import QImage, QImageWriter
from PySide6.QtMultimedia import (
    QCamera,
    QCameraFormat,
    QMediaCaptureSession,
    QMediaDevices,
    QMediaFormat,
    QMediaRecorder,
    QVideoFrame,
    QVideoFrameInput,
    QVideoSink,
)
from PySide6.QtWidgets import QApplication

from microplaite_ui.services.camera_process import publish, read_message
from microplaite_ui.services.storage import (
    ensure_writable,
    format_bytes,
    free_bytes,
    min_free_bytes,
    unique_path,
)

WIDTH, HEIGHT = 640, 480
RECORD_INTERVAL = 0.1
PREVIEW_INTERVAL = 0.2
# 2 Mbit/s is ~0.9 GB per hour. Free space is checked here, in the worker process,
# so a stalled USB key never blocks the GUI. The headroom holds two 30 min segments.
SPACE_CHECK_INTERVAL = 10.0
VIDEO_HEADROOM_BYTES = 1024**3


class CameraWorker(QObject):
    def __init__(self, folder, mode, video, device):
        super().__init__()
        self.folder = folder
        self.mode = mode
        self.video = video
        self.device = device
        self.parent_pid = os.getppid()
        self.stopping = self.recording = self.video_error = False
        self.camera = self.picamera = self.recorder = None
        self.last_frame = self.next_status = self.next_preview = self.next_record = 0.0
        self.next_space_check = 0.0
        self.video_started = None
        self.photo_token = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(100)

    def open(self):
        devices = QMediaDevices.videoInputs()
        if self.device == "Picamera2" or (not devices and not self.device and not self.video):
            self.open_picamera()
            return
        device = next((item for item in devices if item.description() == self.device), None)
        if not self.device and devices:
            device = next((item for item in devices if "arducam" in item.description().lower()), devices[0])
        if device is None:
            raise RuntimeError("USB camera unavailable")
        self.device = device.description()
        self.camera = QCamera(device, self)
        formats = device.videoFormats()
        camera_format = _best_camera_format(formats, live=self.mode == "live")
        if self.mode == "live" and camera_format is None:
            raise RuntimeError("Camera has no supported live format up to 640 × 480")
        if camera_format is not None:
            self.camera.setCameraFormat(camera_format)
        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self.receive)
        self.session = QMediaCaptureSession(self)
        self.session.setCamera(self.camera)
        self.session.setVideoSink(self.sink)
        self.camera.errorOccurred.connect(lambda _, detail: self.fail(detail))
        if self.video:
            self.open_recorder()
        self.camera.start()

    def open_picamera(self):
        try:
            from picamera2 import Picamera2
        except ImportError as exc:
            raise RuntimeError("Camera unavailable") from exc
        self.device = "Picamera2"
        self.picamera = Picamera2()
        size, sensor = _picamera_capture_plan(self.picamera)
        main = {"format": "RGB888"}
        if self.mode == "live":
            main["size"] = WIDTH, HEIGHT
            config = self.picamera.create_preview_configuration(main=main, buffer_count=2)
        else:
            raw = {}
            if size:
                main["size"] = raw["size"] = size
            config = self.picamera.create_still_configuration(
                main=main, raw=raw, sensor=sensor, buffer_count=2,
            )
        self.picamera.configure(config)
        self.picamera.start()

    def open_recorder(self):
        ensure_writable(self.video.parent)
        if self.video_space_low():
            return
        self.video = unique_path(self.video.parent, self.video.stem, self.video.suffix)
        self.partial = unique_path(self.video.parent, self.video.stem + ".partial", ".mp4")
        media_format = QMediaFormat(QMediaFormat.FileFormat.MPEG4)
        media_format.setVideoCodec(QMediaFormat.VideoCodec.H264)
        if not media_format.isSupported(QMediaFormat.ConversionMode.Encode):
            raise RuntimeError("H.264 encoding unavailable")
        self.input = QVideoFrameInput(self)
        self.record_session = QMediaCaptureSession(self)
        self.record_session.setVideoFrameInput(self.input)
        self.recorder = QMediaRecorder(self)
        self.recorder.setMediaFormat(media_format)
        self.recorder.setVideoFrameRate(10)
        self.recorder.setEncodingMode(QMediaRecorder.EncodingMode.AverageBitRateEncoding)
        self.recorder.setVideoBitRate(2_000_000)
        self.recorder.setOutputLocation(QUrl.fromLocalFile(str(self.partial)))
        self.recorder.errorOccurred.connect(self.recording_failed)
        self.recorder.recorderStateChanged.connect(self.recorder_changed)
        self.record_session.setRecorder(self.recorder)
        self.recorder.record()

    def video_space_low(self):
        folder = self.video.parent
        reserve = min_free_bytes(folder) + VIDEO_HEADROOM_BYTES
        free = free_bytes(folder)
        if free >= reserve:
            return False
        # The supervisor restarts the preview without recording.
        self.status("low_space", f"Video stopped: {format_bytes(free)} free on {folder}, "
                                 f"{format_bytes(reserve)} required")
        QTimer.singleShot(0, self.stop)
        return True

    def recording_failed(self, _, detail):
        self.video_error = True
        self.fail(detail)

    def tick(self):
        if self.stopping:
            return
        if os.getppid() != self.parent_pid or (self.folder / "stop").exists():
            self.stop()
            return
        now = time.monotonic()
        if self.recorder and now >= self.next_space_check:
            self.next_space_check = now + SPACE_CHECK_INTERVAL
            if self.video_space_low():
                return
        if self.last_frame and now - self.last_frame >= 2.5:
            self.fail("USB camera stopped delivering frames")
            return
        if self.picamera is not None and now >= self.next_preview:
            # A native stall here is recovered by the supervisor.
            if self.mode == "live" or self.photo_request() or now >= self.next_status:
                try:
                    image = _qimage_from_rgb_array(self.picamera.capture_array("main"))
                    self.receive_image(image, now)
                except Exception as exc:
                    self.fail(str(exc))

    def photo_request(self):
        request = read_message(self.folder / "photo.json")
        if request.get("token") != self.photo_token and request.get("deadline", 0) > time.monotonic():
            return request
        return None

    def receive(self, frame):
        if self.stopping or not frame.isValid():
            return
        now = time.monotonic()
        self.last_frame = now
        self.report_frame(now)
        if self.mode != "live" and not self.photo_request():
            return
        if self.mode == "live" and now < self.next_preview and (not self.recorder or now < self.next_record):
            return
        self.receive_image(frame.toImage(), now)

    def receive_image(self, image, now):
        if image.isNull():
            return
        self.last_frame = now
        if self.mode == "live":
            image = image.scaled(WIDTH, HEIGHT, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
            if now >= self.next_preview:
                self.next_preview = now + PREVIEW_INTERVAL
                self.preview(image, "preview")
            if self.recorder and now >= self.next_record:
                self.next_record = now + RECORD_INTERVAL
                if self.video_started is None:
                    self.video_started = now
                timestamp = int((now - self.video_started) * 1_000_000)
                frame = QVideoFrame(image)
                frame.setStartTime(timestamp)
                frame.setEndTime(timestamp + 100_000)
                # Qt rejects a frame when the encoder cannot accept another one.
                self.recording |= self.input.sendVideoFrame(frame)
        elif request := self.photo_request():
            self.save_photo(image, request)
        self.report_frame(now)

    def report_frame(self, now):
        if now >= self.next_status:
            self.next_status = now + 0.35
            self.status("recording" if self.recording else "ready")

    def preview(self, image, name):
        pending = self.folder / (name + ".tmp")
        if image.save(str(pending), "JPG", 80):
            pending.replace(self.folder / (name + ".jpg"))

    def save_photo(self, image, request):
        self.photo_token = request["token"]
        reply = {"token": self.photo_token}
        destination = Path(request["path"])
        output = QSaveFile(str(destination))
        try:
            if not output.open(QSaveFile.OpenModeFlag.WriteOnly):
                raise OSError(output.errorString())
            writer = QImageWriter(output, b"JPG")
            if not writer.write(image):
                raise OSError(writer.errorString())
            if time.monotonic() > request["deadline"] or (self.folder / "stop").exists():
                raise RuntimeError("Camera capture interrupted")
            if not output.commit():
                raise OSError(output.errorString())
        except OSError as exc:
            reply.update(error=f"path={destination}; {exc}", storage_error=True)
        except RuntimeError as exc:
            reply["error"] = str(exc)
        else:
            try:
                self.preview(image.scaled(WIDTH, HEIGHT, Qt.AspectRatioMode.KeepAspectRatio), "photo-preview")
            except OSError as exc:
                reply["error"] = f"Photo saved, preview unavailable: {exc}"
        publish(self.folder / "photo-result.json", reply)

    def status(self, state, detail=""):
        publish(self.folder / "status.json", {"state": state, "detail": detail, "device": self.device})

    def fail(self, detail):
        self.status("error", detail or "Camera error")
        QTimer.singleShot(0, self.stop)

    def stop(self):
        if self.stopping:
            return
        self.stopping = True
        if self.camera is not None:
            self.camera.stop()
        if self.picamera is not None:
            self.picamera.close()
        if self.recorder and self.recorder.recorderState() != QMediaRecorder.RecorderState.StoppedState:
            self.recorder.stop()
        else:
            QApplication.quit()

    def recorder_changed(self, state):
        if self.stopping and state == QMediaRecorder.RecorderState.StoppedState:
            if self.recording and not self.video_error and self.partial.is_file():
                self.partial.replace(self.video)
                publish(self.folder / "video.json", {"path": str(self.video)})
            QApplication.quit()


def main():
    folder, mode, video, device = sys.argv[1:]
    folder = Path(folder)
    if sys.platform.startswith("linux"):
        os.nice(5)
    app = QApplication(["microplaite-camera", "-platform", "offscreen"])
    worker = CameraWorker(folder, mode, Path(video) if video else None, device)
    try:
        worker.open()
    except Exception as exc:
        worker.fail(str(exc))
    return app.exec()


def _picamera_capture_plan(picamera: object) -> tuple[tuple[int, int] | None, dict[str, object]]:
    size = _picamera_sensor_resolution(picamera)
    if size is None:
        size = _picamera_pixel_array_size(picamera)
    if size is None:
        size = _largest_picamera_mode_size(picamera)
    if size is None:
        return None, {}
    return size, {"output_size": size}


def _picamera_sensor_resolution(picamera: object) -> tuple[int, int] | None:
    return _valid_size(getattr(picamera, "sensor_resolution", None))


def _picamera_pixel_array_size(picamera: object) -> tuple[int, int] | None:
    properties = getattr(picamera, "camera_properties", {}) or {}
    if not isinstance(properties, dict):
        return None
    return _valid_size(properties.get("PixelArraySize"))


def _largest_picamera_mode_size(picamera: object) -> tuple[int, int] | None:
    sizes: list[tuple[int, int]] = []
    for mode in getattr(picamera, "sensor_modes", []) or []:
        if not isinstance(mode, dict):
            continue
        size = _valid_size(mode.get("size"))
        if size is not None:
            sizes.append(size)
    if not sizes:
        return None
    return max(sizes, key=lambda size: size[0] * size[1])


def _valid_size(value: object) -> tuple[int, int] | None:
    try:
        if not value or len(value) != 2:  # type: ignore[arg-type]
            return None
        width, height = int(value[0]), int(value[1])  # type: ignore[index]
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _qimage_from_rgb_array(array: object) -> QImage:
    shape = getattr(array, "shape", ())
    if len(shape) != 3:
        return QImage()
    height, width, channels = int(shape[0]), int(shape[1]), int(shape[2])
    if width <= 0 or height <= 0 or channels < 3:
        return QImage()
    rgb = array[:, :, :3].copy()
    stride = int(rgb.strides[0])
    return QImage(rgb.data, width, height, stride, QImage.Format.Format_RGB888).copy()


def _best_camera_format(formats: list[QCameraFormat], *, live=False) -> QCameraFormat | None:
    valid = [camera_format for camera_format in formats if not camera_format.isNull()]
    if live:
        valid = [item for item in valid if 0 < item.resolution().width() <= WIDTH
                 and 0 < item.resolution().height() <= HEIGHT]
    if not valid:
        return None
    four_three = [camera_format for camera_format in valid if _is_four_three(camera_format)]
    candidates = four_three or valid
    if live:
        return max(candidates, key=lambda item: (
            item.maxFrameRate() <= 30, _camera_format_score(item)[0], -item.maxFrameRate(),
        ))
    return max(candidates, key=_camera_format_score)


def _is_four_three(camera_format: QCameraFormat) -> bool:
    size = camera_format.resolution()
    height = size.height()
    if height <= 0:
        return False
    return abs((size.width() / height) - (4 / 3)) < 0.02


def _camera_format_score(camera_format: QCameraFormat) -> tuple[int, float]:
    size = camera_format.resolution()
    return (size.width() * size.height(), camera_format.maxFrameRate())


if __name__ == "__main__":
    raise SystemExit(main())
