"""Heartbeat ping to an outside watchdog (healthchecks.io).

The app pings a URL every PING_PERIOD_S. When the pings stop (Pi off, app
frozen or stopped, network down) the outside service sends the alert, which
the Pi itself cannot do. The URL, e.g. https://hc-ping.com/<uuid>, is read from
a local file that is never committed.
"""

from __future__ import annotations

import logging
import os
import threading
import urllib.request
from pathlib import Path
from typing import Callable

LOGGER = logging.getLogger(__name__)
URL_FILE_ENV = "MICROPLAITE_HEARTBEAT_FILE"
PING_PERIOD_S = 300
PING_TIMEOUT_S = 10.0


def default_url_file() -> Path:
    override = os.getenv(URL_FILE_ENV)
    if override:
        return Path(override)
    root = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "microplaite_control" / "heartbeat_url"


def get_url(url: str) -> None:
    with urllib.request.urlopen(url, timeout=PING_TIMEOUT_S) as response:
        if response.status != 200:
            raise OSError(f"heartbeat answered HTTP {response.status}")


class Heartbeat:
    def __init__(self, url: str, get: Callable[[str], None] = get_url) -> None:
        self.url = url
        self._get = get
        self._thread: threading.Thread | None = None
        self._failing = False

    @classmethod
    def from_file(cls, path: Path | None = None) -> Heartbeat | None:
        path = path or default_url_file()
        if not path.exists():
            LOGGER.info("Heartbeat off: no URL in %s", path)
            return None
        url = path.read_text(encoding="utf-8").strip()
        if not url.startswith("https://"):
            LOGGER.error("Heartbeat off: %s must hold one https:// URL", path)
            return None
        LOGGER.info("Heartbeat on every %d s (URL from %s)", PING_PERIOD_S, path)
        return cls(url)

    def ping(self) -> threading.Thread | None:
        """Called from the GUI thread timer: a frozen GUI stops the pings too."""
        if self._thread is not None and self._thread.is_alive():
            LOGGER.warning("Heartbeat skipped: previous ping still running")
            return None
        self._thread = threading.Thread(target=self._ping_now, name="heartbeat", daemon=True)
        self._thread.start()
        return self._thread

    def _ping_now(self) -> None:
        try:
            self._get(self.url)
        except OSError as exc:
            # Log the first failure and the recovery, not every 5 min.
            if not self._failing:
                LOGGER.error("Heartbeat ping failed: %s", exc)
            self._failing = True
            return
        if self._failing:
            LOGGER.info("Heartbeat ping works again")
        self._failing = False
