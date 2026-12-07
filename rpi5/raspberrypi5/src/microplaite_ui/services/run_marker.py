"""Detect that the previous GUI run ended without a clean shutdown."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

LOGGER = logging.getLogger(__name__)


class RunMarker:
    """A small file that exists while the GUI runs; a clean shutdown removes it.

    Finding it at startup means the last run crashed, was killed or lost power.
    It also remembers whether CSV logging was wanted, so the restart resumes it.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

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
            temporary.write_text(json.dumps({"logging": logging_wanted}), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            LOGGER.warning("Run marker not written (%s): %s", self.path, exc)

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.warning("Run marker not removed (%s): %s", self.path, exc)
