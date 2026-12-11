"""Screen sleep for the bench touchscreen.

The screen goes off after SLEEP_AFTER_S without a touch. The tap that wakes it
is swallowed so it never presses a button the operator could not see.
"""

from __future__ import annotations

import logging
import subprocess
import time
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QTimer

LOGGER = logging.getLogger(__name__)
SLEEP_AFTER_S = 600
# Qt can deliver a synthesized mouse release just after the touch end: ignore input
# for a short moment after waking so no part of the wake tap reaches a widget.
WAKE_GRACE_S = 0.5
WLOPM_TIMEOUT_S = 2.0

POINTER_EVENTS = {
    QEvent.Type.TouchBegin,
    QEvent.Type.TouchUpdate,
    QEvent.Type.TouchEnd,
    QEvent.Type.TouchCancel,
    QEvent.Type.MouseButtonPress,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick,
    QEvent.Type.MouseMove,
    QEvent.Type.Wheel,
}
TAP_END_EVENTS = {QEvent.Type.TouchEnd, QEvent.Type.TouchCancel, QEvent.Type.MouseButtonRelease}


def run_wlopm(on: bool) -> None:
    """Switch every output on or off through the labwc output power protocol."""
    command = ["wlopm", "--on" if on else "--off", "*"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=WLOPM_TIMEOUT_S)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command)} failed: {result.stderr.strip()}")


class ScreenSleep(QObject):
    """Application-wide event filter: install with app.installEventFilter()."""

    def __init__(
        self,
        sleep_after_s: float = SLEEP_AFTER_S,
        set_screen: Callable[[bool], None] = run_wlopm,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._set_screen = set_screen
        self._clock = clock
        self.asleep = False
        self._wake_tap_open = False
        self._ignore_until = 0.0
        # An active alarm keeps the screen on.
        self.keep_awake = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(int(sleep_after_s * 1000))
        self._timer.timeout.connect(self.sleep)
        self._timer.start()

    def sleep(self) -> None:
        if self.asleep:
            return
        if self.keep_awake:
            self._timer.start()
            return
        LOGGER.info("Screen off after %d s without touch", self._timer.interval() // 1000)
        self.asleep = True
        self._switch(False)

    def wake(self, reason: str) -> None:
        """Screen on without waiting for a tap (alarm)."""
        if self.asleep:
            LOGGER.info("Screen on: %s", reason)
            self.asleep = False
            self._switch(True)
        self._timer.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind not in POINTER_EVENTS:
            return False
        if self.asleep:
            if not self._wake_tap_open:
                self._wake_tap_open = True
                LOGGER.info("Screen on: touch (this tap is ignored)")
                self._switch(True)
            if kind in TAP_END_EVENTS:
                self.asleep = False
                self._wake_tap_open = False
                self._ignore_until = self._clock() + WAKE_GRACE_S
                self._timer.start()
            return True
        self._timer.start()
        return self._clock() < self._ignore_until

    def _switch(self, on: bool) -> None:
        try:
            self._set_screen(on)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            LOGGER.error("Screen power %s failed: %s", "on" if on else "off", exc)
