"""Bundled Inter font (SIL Open Font License, see fonts/Inter-LICENSE.txt)."""

from __future__ import annotations

import logging
from functools import cache
from pathlib import Path

from PySide6.QtGui import QFontDatabase

LOGGER = logging.getLogger(__name__)
FONT_DIR = Path(__file__).with_name("fonts")
# The weights the style sheet uses: 400, 600, 700 and 800.
FONT_FILES = ("Inter-Regular.ttf", "Inter-SemiBold.ttf", "Inter-Bold.ttf", "Inter-ExtraBold.ttf")


@cache
def load_fonts() -> bool:
    """Register Inter with Qt; the style sheet falls back to the system font if this fails."""
    loaded = True
    for name in FONT_FILES:
        if QFontDatabase.addApplicationFont(str(FONT_DIR / name)) < 0:
            LOGGER.error("Font not loaded: %s", FONT_DIR / name)
            loaded = False
    return loaded
