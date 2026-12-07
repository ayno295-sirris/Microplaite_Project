"""Detect that the previous GUI run ended without a clean shutdown."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

LOGGER = logging.getLogger(__name__)
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def current_boot_id() -> str:
    """Linux boot identifier: it changes at every reboot or power cycle of the Pi."""
    try:
        return BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    except OSError as exc:
        LOGGER.warning("Boot id unavailable (%s): %s", BOOT_ID_PATH, exc)
        return ""


class RunMarker:
    """A small file that exists while the GUI runs; a clean shutdown removes it.

    Finding it at startup means the last run crashed, was killed, or the Pi
    rebooted or lost power: on reboot the display closes before systemd stops the
    GUI, so even a clean reboot leaves it. The stored boot id tells which one.
    It also remembers whether CSV logging was wanted, so the restart resumes it.
    """

    def __init__(self, path: Path, boot_id: str | None = None) -> None:
        self.path = path
        self.boot_id = current_boot_id() if boot_id is None else boot_id

    def pi_rebooted_since(self, previous: dict) -> bool:
        previous_boot_id = previous.get("boot_id")
        return bool(previous_boot_id and self.boot_id and previous_boot_id != self.boot_id)

    def previous_run(self) -> dict | None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            LOGGER.warning("Run marker unreadable (%s): %s", self.path, exc)
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            LOGGER.warning("Run marker corrupted (%s)", self.path)
            return {}
        return data if isinstance(data, dict) else {}

    def write(self, *, logging_wanted: bool) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            content = {"logging": logging_wanted, "boot_id": self.boot_id}
            temporary.write_text(json.dumps(content), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            LOGGER.warning("Run marker not written (%s): %s", self.path, exc)

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.warning("Run marker not removed (%s): %s", self.path, exc)
