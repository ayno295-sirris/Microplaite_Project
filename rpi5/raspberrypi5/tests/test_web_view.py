import urllib.request
from pathlib import Path

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from microplaite_ui.core.controller import AppController
from microplaite_ui.esp32.fake_client import FakeEsp32Client
from microplaite_ui.services.web_view import WebView
from microplaite_ui.ui.main_window import MainWindow


def picture() -> QImage:
    image = QImage(64, 48, QImage.Format.Format_RGB888)
    image.fill(0x336699)
    return image


def get(view: WebView, path: str):
    return urllib.request.urlopen(f"http://127.0.0.1:{view.server_port}{path}", timeout=5)


@pytest.fixture
def view():
    server = WebView(lambda: ("Live - 12:00:00", picture()), port=0)
    yield server
    server.shutdown()
    server.server_close()


def test_page_and_image_are_served(view) -> None:
    assert b"image.jpg" in get(view, "/").read()
    reply = get(view, "/image.jpg")
    assert reply.headers["X-Label"] == "Live - 12:00:00"
    assert QImage.fromData(reply.read()).width() == 64


def test_no_image_is_an_empty_answer(view) -> None:
    view.get_image = lambda: ("", QImage())
    assert get(view, "/image.jpg").status == 204


def test_view_stays_off_when_the_port_is_taken(view) -> None:
    assert WebView.start(view.get_image, port=view.server_port) is None


def test_window_gives_the_live_frame_else_the_last_photo(tmp_path: Path) -> None:
    QApplication.instance() or QApplication([])
    window = MainWindow(AppController(FakeEsp32Client()))
    try:
        photo = tmp_path / "img.jpg"
        picture().save(str(photo))
        window._last_picture_image, window._last_picture_path = picture(), str(photo)
        label, image = window.web_image()
        assert label.startswith("Last photo - 20") and image.width() == 64

        window._camera_mode = "live"
        assert window.web_image()[1].isNull()  # never an old photo shown as live
        window._receive_camera_preview(QImage(32, 24, QImage.Format.Format_RGB888))
        label, image = window.web_image()
        assert label.startswith("Live - ") and image.width() == 32
    finally:
        window._camera_mode = "idle"
        window.close()
