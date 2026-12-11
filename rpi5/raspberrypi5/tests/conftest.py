from pathlib import Path
import sys

import pytest


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


@pytest.fixture(autouse=True)
def isolate_preferences(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MICROPLAITE_PREFERENCES_PATH", str(tmp_path / "preferences.json"))
    monkeypatch.setenv("MICROPLAITE_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MICROPLAITE_PHONE_ALERTS_FILE", str(tmp_path / "phone_alerts_url"))
    monkeypatch.setenv("MICROPLAITE_HEARTBEAT_FILE", str(tmp_path / "heartbeat_url"))
