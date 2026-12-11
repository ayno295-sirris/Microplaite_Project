import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from microplaite_ui.core.controller import AppController
from microplaite_ui.esp32.fake_client import FakeEsp32Client
from microplaite_ui.services import phone_alerts as phone_alerts_module
from microplaite_ui.services.phone_alerts import PhoneAlerts
from microplaite_ui.ui.main_window import MainWindow


class RecordingAlerts(PhoneAlerts):
    def __init__(self) -> None:
        super().__init__("https://ntfy.example/topic")
        self.sent: list[tuple[str, str, str]] = []

    def send(self, level: str, title: str, detail: str = ""):
        self.sent.append((level, title, detail))


def test_alerts_stay_off_without_a_valid_url_file(tmp_path: Path) -> None:
    assert PhoneAlerts.from_file(tmp_path / "missing") is None
    bad = tmp_path / "bad"
    bad.write_text("ntfy.sh/topic\n", encoding="utf-8")
    assert PhoneAlerts.from_file(bad) is None
    good = tmp_path / "good"
    good.write_text("https://ntfy.sh/secret-topic\n", encoding="utf-8")
    assert PhoneAlerts.from_file(good).url == "https://ntfy.sh/secret-topic"


def test_send_posts_in_the_background() -> None:
    posted = []
    alerts = PhoneAlerts("https://ntfy.sh/t", post=lambda *args: posted.append(args))
    alerts.send("Alarm", "ESP32 link lost", "No status received").join()
    assert posted == [
        ("https://ntfy.sh/t", "Microplaite alarm", "ESP32 link lost\nNo status received", "Alarm")
    ]


def test_a_failed_post_is_logged_not_raised(caplog) -> None:
    def offline(*args) -> None:
        raise OSError("network unreachable")

    PhoneAlerts("https://ntfy.sh/t", post=offline).send("Warning", "CSV logging stopped").join()
    assert "Phone alert not sent (CSV logging stopped): network unreachable" in caplog.text


def test_post_ntfy_sets_title_priority_and_tags(monkeypatch) -> None:
    captured = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(phone_alerts_module.urllib.request, "urlopen", fake_urlopen)
    phone_alerts_module.post_ntfy("https://ntfy.sh/t", "Microplaite alarm", "Temp 41 °C", "Alarm")
    request = captured["request"]
    assert request.full_url == "https://ntfy.sh/t"
    assert request.data == "Temp 41 °C".encode("utf-8")
    assert request.get_header("Title") == "Microplaite alarm"
    assert request.get_header("Priority") == "5"
    assert request.get_header("Tags") == "rotating_light"
    assert captured["timeout"] == phone_alerts_module.POST_TIMEOUT_S


def test_window_alerts_once_per_new_alarm() -> None:
    QApplication.instance() or QApplication(sys.argv)
    alerts = RecordingAlerts()
    controller = AppController(FakeEsp32Client())
    window = MainWindow(controller, phone_alerts=alerts)
    try:
        before = len(alerts.sent)
        controller.state.connected = False
        window._render()
        window._render()
        assert alerts.sent[before:] == [
            ("Alarm", "ESP32 not connected", alerts.sent[-1][2])
        ]
        assert "Check the USB cable" in alerts.sent[-1][2]
    finally:
        window.close()
