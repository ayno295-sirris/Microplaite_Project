"""Phone alerts through ntfy (https://ntfy.sh).

The ntfy URL, e.g. https://ntfy.sh/<secret topic>, is read from a local file that
is never committed: anyone who knows the topic can read the alerts.
Each alert is one HTTP POST in a background thread, so the GUI never waits on the network.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Callable

LOGGER = logging.getLogger(__name__)
URL_FILE_ENV = "MICROPLAITE_PHONE_ALERTS_FILE"
POST_TIMEOUT_S = 10.0
# ntfy priorities: 5 = urgent (sound and banner even in do-not-disturb on most phones), 4 = high.
PRIORITIES = {"Alarm": "5", "Warning": "4", "Info": "3"}
TAGS = {"Alarm": "rotating_light", "Warning": "warning", "Info": "information_source"}


def default_url_file() -> Path:
    override = os.getenv(URL_FILE_ENV)
    if override:
        return Path(override)
    root = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "microplaite_control" / "phone_alerts_url"


def post_ntfy(url: str, title: str, message: str, level: str) -> None:
    request = urllib.request.Request(
        url,
        data=message.encode("utf-8"),
        method="POST",
        headers={
            # HTTP headers are latin-1: replace anything else rather than fail the alert.
            "Title": title.encode("latin-1", "replace").decode("latin-1"),
            "Priority": PRIORITIES[level],
            "Tags": TAGS[level],
        },
    )
    with urllib.request.urlopen(request, timeout=POST_TIMEOUT_S) as response:
        if response.status != 200:
            raise OSError(f"ntfy answered HTTP {response.status}")


class PhoneAlerts:
    def __init__(self, url: str, post: Callable[[str, str, str, str], None] = post_ntfy) -> None:
        self.url = url
        self._post = post

    @classmethod
    def from_file(cls, path: Path | None = None) -> PhoneAlerts | None:
        path = path or default_url_file()
        if not path.exists():
            LOGGER.info("Phone alerts off: no ntfy URL in %s", path)
            return None
        url = path.read_text(encoding="utf-8").strip()
        if not url.startswith("https://"):
            LOGGER.error("Phone alerts off: %s must hold one https:// ntfy URL", path)
            return None
        LOGGER.info("Phone alerts on (URL from %s)", path)
        return cls(url)

    def send(self, level: str, title: str, detail: str = "") -> threading.Thread:
        message = f"{title}\n{detail}".strip()
        heading = f"Microplaite {level.lower()}"
        thread = threading.Thread(
            target=self._send_now, args=(heading, message, level), name="phone-alert", daemon=True
        )
        thread.start()
        return thread

    def _send_now(self, heading: str, message: str, level: str) -> None:
        try:
            self._post(self.url, heading, message, level)
        except OSError as exc:
            LOGGER.error("Phone alert not sent (%s): %s", message.splitlines()[0], exc)
            return
        LOGGER.info("Phone alert sent: %s", message.splitlines()[0])


def main() -> int:
    """Send a test alert: python -m microplaite_ui.services.phone_alerts"""
    logging.basicConfig(level=logging.INFO)
    alerts = PhoneAlerts.from_file()
    if alerts is None:
        print(f"Write the ntfy URL in {default_url_file()} first.", file=sys.stderr)
        return 1
    post_ntfy(alerts.url, "Microplaite info", "Test alert from the Microplaite bench", "Info")
    print("Test alert sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
