import json
import threading
import time
from pathlib import Path

import pytest

from microplaite_ui.services import storage as storage_module
from microplaite_ui.services import timelapse as timelapse_module
from microplaite_ui.services.timelapse import TimelapseService, TimelapseSettings


class FakeHardware:
    def __init__(self) -> None:
        self.events: list[str] = []

    def capture(self, destination: Path) -> Path:
        destination.write_bytes(b"fake-jpeg")
        self.events.append(f"capture:{destination.name}")
        return destination

    def on(self) -> None:
        self.events.append("on")

    def off(self) -> None:
        self.events.append("off")

    def brightness(self, percent: int) -> None:
        self.events.append(f"brightness:{percent}")


def service_for(fake: FakeHardware, logs: list[str]) -> TimelapseService:
    return TimelapseService(fake.capture, fake.on, fake.off, fake.brightness, logs.append)


def test_timelapse_default_stabilization_is_2500_ms() -> None:
    assert TimelapseSettings().light_duration_s == 2.5


def test_test_capture_turns_neopixel_off_and_saves_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    logs: list[str] = []
    service = service_for(fake, logs)

    ok = service.test_capture(
        TimelapseSettings(interval_s=1, brightness_percent=35, light_duration_s=0)
    )

    assert ok is True
    assert fake.events[:3] == ["brightness:35", "on", "capture:" + next(tmp_path.glob("test_capture_*.jpg")).name]
    assert fake.events[-1] == "off"
    assert service.snapshot().last_file.endswith(".jpg")
    assert any("capture saved" in line for line in logs)


def test_test_capture_turns_neopixel_off_after_camera_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()

    def broken_capture(destination: Path) -> Path:
        raise RuntimeError("camera failed")

    service = TimelapseService(broken_capture, fake.on, fake.off, fake.brightness)

    ok = service.test_capture(TimelapseSettings(light_duration_s=0))

    assert ok is False
    assert fake.events[-1] == "off"
    assert service.snapshot().status == "error"
    assert not service.snapshot().storage_error
    assert "camera failed" in service.snapshot().error


def test_timelapse_session_writes_metadata(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    service = service_for(fake, [])

    ok = service.start(TimelapseSettings(interval_s=1, total_duration_s=2, light_duration_s=0))
    assert ok is True
    time.sleep(1.25)
    service.stop()

    sessions = list(tmp_path.glob("timelapse_*"))
    assert len(sessions) == 1
    metadata = json.loads((sessions[0] / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["frames_captured"] >= 1
    assert metadata["interval_s"] == 1.0
    assert metadata["end"] is not None
    images = list(sessions[0].glob("*h/img_*.jpg"))
    assert images
    assert all(image.parent.name == image.name[11:22] + "h" for image in images)


def test_timelapse_start_refuses_when_live_video_is_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    logs: list[str] = []
    service = service_for(fake, logs)

    assert service.set_live_running(True) is True
    ok = service.start(TimelapseSettings(interval_s=1, light_duration_s=0))

    assert ok is False
    snap = service.snapshot()
    assert snap.running is False
    assert snap.live_running is True
    assert "Stop live video before starting timelapse" in snap.error
    assert logs[-1] == "Stop live video before starting timelapse"
    assert not list(tmp_path.glob("timelapse_*"))


def test_timelapse_rejects_interval_not_longer_than_stabilization(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    service = service_for(fake, [])

    ok = service.start(TimelapseSettings(interval_s=2.5, light_duration_s=2.5))

    assert ok is False
    assert "stabilization" in service.snapshot().error.lower()
    assert not list(tmp_path.glob("timelapse_*"))


def test_timelapse_uses_nominal_capture_deadlines_without_cumulative_drift(
    tmp_path,
) -> None:
    now = [0.0]
    events: list[tuple[str, float]] = []

    def clock() -> float:
        return now[0]

    def capture(destination: Path) -> Path:
        destination.write_bytes(b"fake-jpeg")
        events.append(("capture", clock()))
        if len([event for event, _at in events if event == "capture"]) == 3:
            service._stop_event.set()
        return destination

    service = TimelapseService(
        capture,
        lambda: events.append(("on", clock())),
        lambda: events.append(("off", clock())),
        lambda _percent: None,
        clock=clock,
    )

    def wait_until(deadline: float, _check_mount=None) -> bool:
        now[0] = deadline
        return not service._stop_event.is_set()

    service._wait_until = wait_until
    service._set_snapshot(running=True)
    service._run_timelapse(
        TimelapseSettings(interval_s=10.0, light_duration_s=2.5, infinite=True),
        tmp_path,
    )

    assert [at for event, at in events if event == "on"] == [7.5, 17.5, 27.5]
    assert [at for event, at in events if event == "capture"] == [10.0, 20.0, 30.0]


def test_timelapse_cancellation_during_stabilization_does_not_capture_and_turns_off(
    tmp_path,
) -> None:
    fake = FakeHardware()
    service = service_for(fake, [])

    def cancel_wait(_deadline: float, _check_mount=None) -> bool:
        service._stop_event.set()
        return False

    service._wait_until = cancel_wait
    saved = service._capture_once(
        TimelapseSettings(light_duration_s=2.5),
        tmp_path / "cancelled.jpg",
        for_test=False,
        capture_deadline=10.0,
    )

    assert saved is None
    assert not (tmp_path / "cancelled.jpg").exists()
    assert fake.events[-1] == "off"


def test_timelapse_skips_missed_slot_instead_of_starting_concurrent_capture(
    tmp_path,
) -> None:
    now = [0.0]
    captures: list[float] = []
    logs: list[str] = []

    def clock() -> float:
        return now[0]

    def capture(destination: Path) -> Path:
        destination.write_bytes(b"fake-jpeg")
        captures.append(clock())
        if len(captures) == 1:
            now[0] = 19.0
        else:
            service._stop_event.set()
        return destination

    service = TimelapseService(
        capture,
        lambda: None,
        lambda: None,
        lambda _percent: None,
        logs.append,
        clock=clock,
    )

    def wait_until(deadline: float, _check_mount=None) -> bool:
        now[0] = deadline
        return not service._stop_event.is_set()

    service._wait_until = wait_until
    service._set_snapshot(running=True)
    service._run_timelapse(
        TimelapseSettings(interval_s=10.0, light_duration_s=2.5, infinite=True),
        tmp_path,
    )

    assert captures == [10.0, 30.0]
    assert logs.count("capture skipped because previous capture is still running") == 1


@pytest.mark.parametrize(
    ("started", "interval_s", "total_s", "photos"),
    [
        (250.1, 60.0, 60.0, 1),  # (250.1 + 60) - 250.1 is slightly above 60.
        (84002.2, 180.0, 86400.0, 480),
        (250.1, 60.0, 119.0, 1),
    ],
)
def test_timelapse_takes_its_last_photo_whatever_the_uptime(
    tmp_path, started, interval_s, total_s, photos,
) -> None:
    now = [started]
    captures: list[float] = []

    def capture(destination: Path) -> Path:
        captures.append(now[0])
        return destination

    service = TimelapseService(
        capture, lambda: None, lambda: None, lambda _percent: None, clock=lambda: now[0],
    )

    def wait_until(deadline: float, _check_mount=None) -> bool:
        now[0] = deadline
        return True

    service._wait_until = wait_until
    service._set_snapshot(running=True)
    service._run_timelapse(
        TimelapseSettings(interval_s=interval_s, total_duration_s=total_s, light_duration_s=0),
        tmp_path,
    )

    assert len(captures) == photos


def test_live_video_refuses_when_timelapse_is_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    logs: list[str] = []
    service = service_for(fake, logs)

    assert service.start(TimelapseSettings(interval_s=60, total_duration_s=60, light_duration_s=0)) is True
    try:
        ok = service.set_live_running(True)

        assert ok is False
        snap = service.snapshot()
        assert snap.running is True
        assert snap.live_running is False
        assert snap.status == "timelapse running"
        assert "Stop timelapse before starting live video" in logs
    finally:
        service.stop()


def test_test_capture_refuses_when_timelapse_is_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    logs: list[str] = []
    service = service_for(fake, logs)

    assert service.start(TimelapseSettings(interval_s=60, total_duration_s=60, light_duration_s=0)) is True
    try:
        ok = service.test_capture(TimelapseSettings(light_duration_s=0))

        assert ok is False
        assert any("test capture refused because timelapse is running" in line for line in logs)
        assert not list(tmp_path.glob("test_capture_*.jpg"))
    finally:
        service.stop()


def test_test_capture_refuses_when_live_video_is_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    logs: list[str] = []
    service = service_for(fake, logs)

    assert service.set_live_running(True) is True
    ok = service.test_capture(TimelapseSettings(light_duration_s=0))

    assert ok is False
    assert any("test capture refused because live video is running" in line for line in logs)
    assert fake.events == []
    assert not list(tmp_path.glob("test_capture_*.jpg"))


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("unmounted", "USB storage disconnected"),
        ("device removed", "USB storage disconnected"),
        ("replacement", "USB storage changed"),
        ("read-only", "USB storage is read-only"),
        ("during stabilization", "USB storage disconnected"),
    ],
)
def test_timelapse_stops_while_waiting_if_original_usb_storage_is_lost(
    tmp_path, monkeypatch, caplog, failure, expected,
) -> None:
    mount = tmp_path / "USB key"
    mount.mkdir()
    mount_info = tmp_path / "mountinfo"
    device = Path("/dev/test-usb1")
    attached = {device}
    entry = rf"101 1 8:1 / {tmp_path}/USB\040key rw - vfat {device} rw" + "\n"
    def publish_mount_info(text: str) -> None:
        temporary = mount_info.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(mount_info)

    publish_mount_info(entry)
    monkeypatch.setattr(storage_module, "MOUNT_INFO", mount_info)
    monkeypatch.setattr(storage_module, "USB_MOUNT_ROOTS", (tmp_path,))
    monkeypatch.setattr(Path, "is_block_device", lambda path: path in attached)
    fake = FakeHardware()
    logs: list[str] = []
    service = service_for(fake, logs)
    settings = TimelapseSettings(storage_mode="external", interval_s=60, infinite=True)
    if failure == "during stabilization":
        def disconnect_on_light() -> None:
            fake.on()
            attached.clear()

        service._neopixel_on = disconnect_on_light
        settings.interval_s = 1
        settings.light_duration_s = 0.75

    assert service.start(settings)
    session = Path(service.snapshot().session_dir)
    try:
        assert session.is_relative_to(mount)
        if failure == "unmounted":
            publish_mount_info("")
        elif failure == "device removed":
            attached.clear()
        elif failure == "replacement":
            publish_mount_info(entry.replace("101 ", "102 ", 1))
        elif failure == "read-only":
            publish_mount_info(entry.replace(" rw ", " ro ", 1))

        deadline = time.monotonic() + 2.5
        while service.snapshot().running and time.monotonic() < deadline:
            time.sleep(0.02)
        snapshot = service.snapshot()
        assert snapshot.status == "error"
        assert snapshot.storage_error
        assert snapshot.error == f"{expected}. Timelapse stopped."
        assert session.is_dir()
        assert snapshot.frames_captured == 0
        if failure == "during stabilization":
            assert "on" in fake.events and fake.events[-1] == "off"
        else:
            assert "on" not in fake.events
        assert not list(session.glob("*.jpg"))
        assert any(str(session) in line and str(device) in line for line in logs)
        assert snapshot.error in caplog.text
        assert "photo 1" in caplog.text
    finally:
        service.stop()


def test_gui_stop_returns_while_a_capture_is_still_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    fake = FakeHardware()
    capture_started = threading.Event()
    release_capture = threading.Event()

    def slow_capture(destination: Path) -> Path:
        capture_started.set()
        release_capture.wait(5)
        return fake.capture(destination)

    service = TimelapseService(slow_capture, fake.on, fake.off, fake.brightness)
    assert service.start(TimelapseSettings(interval_s=1, infinite=True, light_duration_s=0))
    assert capture_started.wait(5)

    started = time.monotonic()
    service.stop(wait=False)

    assert time.monotonic() - started < 0.2
    assert service.snapshot().status == "stopping"
    release_capture.set()
    deadline = time.monotonic() + 5
    while service.snapshot().running and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.snapshot().running is False
    assert fake.events[-1] == "off"


def test_storage_info_is_read_in_background_and_cached(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "INTERNAL_STORAGE", tmp_path)
    service = service_for(FakeHardware(), [])
    calls: list[str] = []
    gui_thread = threading.current_thread()

    def resolve(mode: str) -> Path:
        assert threading.current_thread() is not gui_thread
        calls.append(mode)
        return tmp_path

    service.resolve_storage_path = resolve
    settings = TimelapseSettings(storage_mode="internal")

    service.snapshot(settings)
    deadline = time.monotonic() + 5
    while service.snapshot(settings).storage_path != str(tmp_path) and time.monotonic() < deadline:
        time.sleep(0.01)

    assert service.snapshot(settings).disk_free_bytes > 0
    assert calls == ["internal"]


def _clocked_service(capture, logs: list[str]) -> tuple[TimelapseService, list[float]]:
    now = [0.0]
    service = TimelapseService(
        capture, lambda: None, lambda: None, lambda _percent: None, logs.append, clock=lambda: now[0],
    )

    def wait_until(deadline: float, _check_mount=None) -> bool:
        now[0] = deadline
        return not service._stop_event.is_set()

    service._wait_until = wait_until
    return service, now


def test_failed_capture_skips_one_image_and_the_timelapse_continues(tmp_path) -> None:
    attempts: list[str] = []
    logs: list[str] = []

    def capture(destination: Path) -> Path:
        attempts.append(destination.name)
        if len(attempts) == 2:
            raise RuntimeError("Camera unavailable")
        if len(attempts) == 4:
            service._stop_event.set()
        destination.write_bytes(b"fake-jpeg")
        return destination

    service, _now = _clocked_service(capture, logs)
    service._metadata = timelapse_module._Metadata(
        "start", None, 10.0, None, True, 50, 2.5, 0, str(tmp_path), 0,
    )
    service._set_snapshot(running=True)
    service._run_timelapse(TimelapseSettings(interval_s=10.0, light_duration_s=2.5, infinite=True), tmp_path)

    snap = service.snapshot()
    assert [name[:10] for name in attempts] == ["img_000001", "img_000002", "img_000003", "img_000004"]
    assert snap.frames_captured == 3
    assert snap.status == "stopped"
    assert snap.error == "1 image(s) skipped after capture failures; last: Camera unavailable"
    assert any("photo 2 skipped, timelapse continues" in line for line in logs)
    assert json.loads((tmp_path / "metadata.json").read_text())["frames_skipped"] == 1


def test_timelapse_ends_after_too_many_consecutive_capture_failures(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(timelapse_module, "MAX_CONSECUTIVE_CAPTURE_FAILURES", 3)
    attempts: list[int] = []

    def capture(destination: Path) -> Path:
        attempts.append(1)
        if len(attempts) == 1:
            destination.write_bytes(b"fake-jpeg")
            return destination
        raise RuntimeError("Camera unavailable")

    service, _now = _clocked_service(capture, [])
    service._set_snapshot(running=True)
    service._run_timelapse(TimelapseSettings(interval_s=10.0, light_duration_s=2.5, infinite=True), tmp_path)

    snap = service.snapshot()
    assert len(attempts) == 4
    assert snap.running is False
    assert snap.status == "error"
    assert snap.error == "3 consecutive capture failures, last: Camera unavailable"


def test_storage_error_during_capture_still_stops_the_timelapse_at_once(tmp_path) -> None:
    attempts: list[int] = []

    def capture(destination: Path) -> Path:
        attempts.append(1)
        raise storage_module.StorageError("Timelapse storage folder unavailable", "write failed")

    service, _now = _clocked_service(capture, [])
    service._set_snapshot(running=True)
    service._run_timelapse(TimelapseSettings(interval_s=10.0, light_duration_s=2.5, infinite=True), tmp_path)

    snap = service.snapshot()
    assert attempts == [1]
    assert snap.status == "error"
    assert snap.storage_error is True


def test_each_hour_gets_its_own_image_folder(tmp_path, monkeypatch) -> None:
    stamps = iter(["20261207_235950", "20261208_000000", "20261208_000010"])
    monkeypatch.setattr(timelapse_module, "_stamp", lambda: next(stamps))
    saved: list[Path] = []

    def capture(destination: Path) -> Path:
        destination.write_bytes(b"fake-jpeg")
        saved.append(destination)
        if len(saved) == 3:
            service._stop_event.set()
        return destination

    service, _now = _clocked_service(capture, [])
    service._set_snapshot(running=True)
    service._run_timelapse(TimelapseSettings(interval_s=10.0, light_duration_s=2.5, infinite=True), tmp_path)

    assert [path.relative_to(tmp_path).as_posix() for path in saved] == [
        "20261207_23h/img_000001_20261207_235950.jpg",
        "20261208_00h/img_000002_20261208_000000.jpg",
        "20261208_00h/img_000003_20261208_000010.jpg",
    ]
