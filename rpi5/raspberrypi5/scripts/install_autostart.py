from __future__ import annotations

import os
import tempfile
from pathlib import Path

DESKTOP_FILE_NAME = "microplaite-control.desktop"
SERVICE_NAME = "microplaite-control.service"
PROJECT_DIR = Path(__file__).resolve().parents[1]
LAUNCHER = PROJECT_DIR / "scripts" / "launch_microplaite_ui.sh"
DESKTOP_TEMPLATE = PROJECT_DIR / "deploy" / "microplaite-control-autostart.desktop.in"
SERVICE_TEMPLATE = PROJECT_DIR / "deploy" / "microplaite-control.service.in"


def _template(path: Path) -> str:
    if not LAUNCHER.is_file():
        raise FileNotFoundError(f"Missing launcher: {LAUNCHER}")
    if not path.is_file():
        raise FileNotFoundError(f"Missing template: {path}")
    return path.read_text(encoding="utf-8")


def render_entry() -> str:
    return _template(DESKTOP_TEMPLATE).replace("@SERVICE@", SERVICE_NAME)


def render_service() -> str:
    # systemd ExecStart does not split on spaces inside one quoted word.
    return _template(SERVICE_TEMPLATE).replace("@LAUNCHER@", f'"{LAUNCHER}"')


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as temporary:
            temporary.write(content)
            temporary_path = Path(temporary.name)
        temporary_path.chmod(0o644)
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return path


def install(home: Path | None = None) -> tuple[Path, Path]:
    home = home or Path.home()
    service = _write(home / ".config" / "systemd" / "user" / SERVICE_NAME, render_service())
    entry = _write(home / ".config" / "autostart" / DESKTOP_FILE_NAME, render_entry())
    return entry, service


def main() -> int:
    entry, service = install()
    print(f"Autostart entry: {entry}")
    print(f"systemd user unit: {service}")
    print("Run: systemctl --user daemon-reload")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
