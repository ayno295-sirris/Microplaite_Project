import sys

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QPushButton

from microplaite_ui.ui.screen_sleep import WAKE_GRACE_S, ScreenSleep


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _tap(button: QPushButton) -> None:
    for kind, buttons in (
        (QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
    ):
        point = QPointF(10.0, 10.0)
        event = QMouseEvent(
            kind, point, point, point, Qt.MouseButton.LeftButton, buttons,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(button, event)


def _setup(**kwargs):
    app = QApplication.instance() or QApplication(sys.argv)
    screen: list[bool] = []
    clock = FakeClock()
    sleep = ScreenSleep(set_screen=screen.append, clock=clock, **kwargs)
    app.installEventFilter(sleep)
    button = QPushButton("STOP")
    button.resize(120, 60)
    button.show()
    clicks: list[bool] = []
    button.clicked.connect(lambda: clicks.append(True))
    return app, sleep, screen, clock, button, clicks


def test_the_wake_tap_never_reaches_a_button() -> None:
    app, sleep, screen, clock, button, clicks = _setup()
    try:
        sleep.sleep()
        assert sleep.asleep and screen == [False]

        _tap(button)
        assert clicks == []
        assert not sleep.asleep and screen == [False, True]

        # A synthesized release or a second tap right after waking is ignored too.
        _tap(button)
        assert clicks == []

        clock.now += WAKE_GRACE_S + 0.1
        _tap(button)
        assert clicks == [True]
    finally:
        app.removeEventFilter(sleep)
        button.close()


def test_taps_while_awake_go_through() -> None:
    app, sleep, screen, clock, button, clicks = _setup()
    try:
        _tap(button)
        assert clicks == [True]
        assert screen == []
    finally:
        app.removeEventFilter(sleep)
        button.close()


def test_an_active_alarm_keeps_the_screen_on() -> None:
    app, sleep, screen, clock, button, clicks = _setup()
    try:
        sleep.keep_awake = True
        sleep.sleep()
        assert not sleep.asleep and screen == []
    finally:
        app.removeEventFilter(sleep)
        button.close()


def test_an_alarm_wakes_the_screen_without_a_tap() -> None:
    app, sleep, screen, clock, button, clicks = _setup()
    try:
        sleep.sleep()
        sleep.wake("ESP32 link lost")
        assert not sleep.asleep and screen == [False, True]
        # The screen is visible again: the next tap is a normal tap.
        _tap(button)
        assert clicks == [True]
    finally:
        app.removeEventFilter(sleep)
        button.close()


def test_a_screen_power_failure_is_logged(caplog) -> None:
    app = QApplication.instance() or QApplication(sys.argv)

    def broken(on: bool) -> None:
        raise FileNotFoundError("wlopm")

    sleep = ScreenSleep(set_screen=broken)
    sleep.sleep()
    assert sleep.asleep
    assert "Screen power off failed" in caplog.text
