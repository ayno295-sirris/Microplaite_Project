import os
import shutil
import subprocess
import threading
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication


def spin(milliseconds):
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()


def wait_for(predicate, milliseconds=5000):
    for _ in range(milliseconds // 20):
        if predicate():
            return
        spin(20)
    assert predicate()


def test_worker_restarts_after_a_stall_and_stop_cancels_retry(monkeypatch, tmp_path):
    from microplaite_ui.services.camera_process import CameraProcess

    app = QApplication.instance() or QApplication([])
    worker = tmp_path / "fake_worker.py"
    worker.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "folder = Path(sys.argv[1])\n"
        "if sys.argv[2] == 'second':\n"
        "    while not (folder / 'stop').exists():\n"
        "        time.sleep(0.03)\n"
        "        pending = folder / 'status.tmp'\n"
        "        pending.write_text(json.dumps({'state':'ready','device':'Arducam'}))\n"
        "        pending.replace(folder / 'status.json')\n"
        "else:\n"
        "    time.sleep(30)\n"
    )
    camera = CameraProcess()
    attempts = []
    states = []
    monkeypatch.setattr(camera, "START_TIMEOUT", 0.4)
    monkeypatch.setattr(camera, "STOP_TIMEOUT", 0.2)
    monkeypatch.setattr(camera, "RETRY_DELAY", 0.15)

    def command(folder):
        attempts.append(folder)
        return [str(worker), str(folder), "first" if len(attempts) == 1 else "second"]

    monkeypatch.setattr(camera, "_worker_args", command)
    camera.status_changed.connect(lambda state, detail: states.append(state))
    try:
        assert camera.start("live")
        wait_for(lambda: "ready" in states)
        assert "retry" in states and len(attempts) == 2
        assert attempts[0] != attempts[1]
    finally:
        camera.stop()
        wait_for(lambda: not camera.busy)
    assert states[-1] == "idle"
    spin(300)
    assert len(attempts) == 2 and app is not None


def synthetic_worker(tmp_path):
    worker = tmp_path / "synthetic_camera.py"
    worker.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from PySide6.QtCore import QTimer\n"
        "from PySide6.QtGui import QImage\n"
        "from PySide6.QtMultimedia import QVideoFrame\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from microplaite_ui.services.camera_worker import CameraWorker\n"
        "folder, mode, video, unplug = sys.argv[1:]\n"
        "app = QApplication([])\n"
        "worker = CameraWorker(Path(folder), mode, Path(video) if video else None, 'Arducam')\n"
        "if video: worker.open_recorder()\n"
        "image = QImage(800, 600, QImage.Format.Format_RGB32)\n"
        "image.fill(0x33CC77)\n"
        "source = QTimer()\n"
        "source.timeout.connect(lambda: worker.receive(QVideoFrame(image)))\n"
        "source.start(15)\n"
        "if unplug == 'yes': QTimer.singleShot(1300, source.stop)\n"
        "sys.exit(app.exec())\n"
    )
    return worker


def test_native_recorder_finalizes_and_resumes_in_a_new_segment(monkeypatch, tmp_path):
    import json
    import pytest
    from microplaite_ui.services.camera_process import CameraProcess

    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required to verify the final MP4")
    app = QApplication.instance() or QApplication([])
    worker = synthetic_worker(tmp_path)
    camera = CameraProcess()
    real_args = camera._worker_args
    saved = []
    frames = []
    states = []
    camera.status_changed.connect(lambda state, _: states.append(state))
    camera.video_saved.connect(saved.append)
    camera.frame_ready.connect(lambda image: frames.append((image.width(), image.height())))
    monkeypatch.setattr(camera, "RETRY_DELAY", 0.1)
    monkeypatch.setattr(camera, "_worker_args", lambda folder: [
        str(worker), str(folder), "live", real_args(folder)[-2], "yes" if camera._attempt == 1 else "no",
    ])
    try:
        assert camera.start("live", tmp_path / "clip.mp4")
        wait_for(lambda: len(saved) == 1 and states.count("recording") == 2, milliseconds=10000)
        spin(900)
    finally:
        camera.stop()
        wait_for(lambda: not camera.busy)
    assert "retry" in states and states[-1] == "idle"
    assert frames and set(frames) == {(640, 480)}
    assert [os.path.basename(name) for name in saved] == ["clip.mp4", "clip_part02.mp4"]
    for path in saved:
        stream = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=codec_name,width,height,avg_frame_rate", "-of", "json", path,
        ]))["streams"][0]
        assert (stream["codec_name"], stream["width"], stream["height"]) == ("h264", 640, 480)
        numerator, denominator = map(int, stream["avg_frame_rate"].split("/"))
        assert numerator / denominator <= 10.1
    assert not list(tmp_path.glob("*.partial.mp4")) and app is not None


def test_photo_written_in_worker_preserves_resolution(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    import pytest
    from PySide6.QtGui import QImage
    from microplaite_ui.services.camera_process import CameraProcess
    from microplaite_ui.services.storage import StorageError

    app = QApplication.instance() or QApplication([])
    worker = synthetic_worker(tmp_path)
    camera = CameraProcess()
    monkeypatch.setattr(camera, "_worker_args", lambda folder: [
        str(worker), str(folder), "test_capture", "", "no",
    ])
    output = tmp_path / "photo.jpg"
    previews = []
    try:
        assert camera.start("test_capture")
        wait_for(lambda: camera.state == "ready")
        thread = threading.Thread(target=lambda: previews.append(camera.capture(output)))
        thread.start()
        wait_for(lambda: not thread.is_alive())
        assert (QImage(str(output)).width(), QImage(str(output)).height()) == (800, 600)
        assert len(previews) == 1
        assert (previews[0].width(), previews[0].height()) == (640, 480)
        unavailable = tmp_path / "missing-usb" / "photo.jpg"
        with ThreadPoolExecutor(max_workers=1) as pool:
            failed_capture = pool.submit(camera.capture, unavailable)
            wait_for(failed_capture.done)
            with pytest.raises(StorageError, match="Could not write photo to storage") as storage_error:
                failed_capture.result()
        assert str(unavailable) in storage_error.value.detail
        assert camera.state == "ready"
    finally:
        camera.stop()
        wait_for(lambda: not camera.busy)
    assert app is not None


def recording_worker(tmp_path):
    """Synthetic camera that records; with 'fill' the disk looks full after 1 s."""
    worker = tmp_path / "recording_camera.py"
    worker.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from PySide6.QtCore import QTimer\n"
        "from PySide6.QtGui import QImage\n"
        "from PySide6.QtMultimedia import QVideoFrame\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from microplaite_ui.services import camera_worker\n"
        "folder, mode, video, disk = sys.argv[1:]\n"
        "camera_worker.SPACE_CHECK_INTERVAL = 0.2\n"
        "app = QApplication([])\n"
        "worker = camera_worker.CameraWorker(Path(folder), mode, Path(video) if video else None, 'Arducam')\n"
        "if video: worker.open_recorder()\n"
        "if disk == 'fill':\n"
        "    QTimer.singleShot(1000, lambda: setattr(camera_worker, 'VIDEO_HEADROOM_BYTES', 10**18))\n"
        "image = QImage(800, 600, QImage.Format.Format_RGB32)\n"
        "image.fill(0x33CC77)\n"
        "source = QTimer()\n"
        "source.timeout.connect(lambda: worker.receive(QVideoFrame(image)))\n"
        "source.start(15)\n"
        "sys.exit(app.exec())\n"
    )
    return worker


def _start_recording(monkeypatch, tmp_path, disk):
    from microplaite_ui.services.camera_process import CameraProcess

    worker = recording_worker(tmp_path)
    camera = CameraProcess()
    real_args = camera._worker_args
    monkeypatch.setattr(camera, "_worker_args", lambda folder: [
        str(worker), str(folder), "live", real_args(folder)[-2], disk,
    ])
    events = []
    camera.status_changed.connect(lambda state, _: events.append(state))
    camera.video_saved.connect(lambda path: events.append(("saved", os.path.basename(path))))
    camera.video_stopped.connect(lambda detail: events.append(("stopped", detail)))
    assert camera.start("live", tmp_path / "clip.mp4")
    return camera, events


def _assert_playable(path):
    import json

    stream = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=codec_name,width,height", "-of", "json", str(path),
    ]))["streams"][0]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("h264", 640, 480)


def test_recording_is_cut_into_parts_without_a_camera_retry(monkeypatch, tmp_path):
    import pytest
    from microplaite_ui.services.camera_process import CameraProcess

    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required to verify the MP4 parts")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(CameraProcess, "VIDEO_SEGMENT_S", 1.5)
    camera, events = _start_recording(monkeypatch, tmp_path, "keep")
    try:
        wait_for(lambda: events.count(("saved", "clip_part02.mp4")) == 1, milliseconds=15000)
        wait_for(lambda: events[-1] == "recording", milliseconds=5000)
    finally:
        camera.stop()
        wait_for(lambda: not camera.busy)
    assert "retry" not in events and events[-1] == "idle"
    saved = [event[1] for event in events if isinstance(event, tuple) and event[0] == "saved"]
    assert saved[:2] == ["clip.mp4", "clip_part02.mp4"]
    for name in saved:
        _assert_playable(tmp_path / name)
    assert not list(tmp_path.glob("*.partial.mp4")) and app is not None


def test_low_disk_space_finalizes_the_video_and_keeps_the_preview(monkeypatch, tmp_path):
    import pytest

    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required to verify the final MP4")
    app = QApplication.instance() or QApplication([])
    camera, events = _start_recording(monkeypatch, tmp_path, "fill")
    try:
        wait_for(lambda: ("saved", "clip.mp4") in events, milliseconds=10000)
        wait_for(lambda: events[-1] == "ready", milliseconds=5000)
    finally:
        camera.stop()
        wait_for(lambda: not camera.busy)
    stopped = [event[1] for event in events if isinstance(event, tuple) and event[0] == "stopped"]
    assert len(stopped) == 1 and stopped[0].startswith("Video stopped: ")
    assert "retry" not in events
    assert events.index("recording") < events.index(("stopped", stopped[0])) < len(events) - 1
    _assert_playable(tmp_path / "clip.mp4")
    assert not list(tmp_path.glob("clip_part*.mp4")) and app is not None
