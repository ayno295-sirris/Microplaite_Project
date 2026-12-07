"""Shared storage paths and writability checks."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MIN_FREE_BYTES = 50 * 1024 * 1024
# The SD card also holds the OS, logs and preferences: images and videos never
# take its last 5 GiB.
ROOTFS_RESERVE_BYTES = 5 * 1024**3
INTERNAL_TIMELAPSE_STORAGE = Path.home() / "Microplaite" / "timelapse"
INTERNAL_VIDEO_STORAGE = Path.home() / "Microplaite" / "video"
INTERNAL_CSV_STORAGE = Path.home() / "Microplaite" / "logs"
USB_MOUNT_ROOTS = (Path("/media"), Path("/mnt"), Path("/run/media"))
MOUNT_INFO = Path("/proc/self/mountinfo")


class StorageError(RuntimeError):
    def __init__(self, message: str, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


@dataclass(frozen=True, slots=True)
class StorageMount:
    path: Path
    mount_id: str
    device: Path
    read_only: bool

    def check(self) -> None:
        expected = f"mount={self.path}, device={self.device}, mount_id={self.mount_id}"
        try:
            current = storage_mounts().get(self.path)
            attached = self.device.is_block_device()
        except OSError as exc:
            raise StorageError("USB storage could not be checked", f"{expected}; {exc}") from exc
        if current is None:
            raise StorageError("USB storage disconnected", f"{expected}; mount disappeared")
        if (current.mount_id, current.device) != (self.mount_id, self.device):
            raise StorageError("USB storage changed", f"{expected}; now {current.device} (mount {current.mount_id})")
        if not attached:
            raise StorageError("USB storage disconnected", f"{expected}; block device disappeared")
        if current.read_only:
            raise StorageError("USB storage is read-only", f"{expected}; mounted read-only")


def storage_mounts() -> dict[Path, StorageMount]:
    """Read mount identities without accessing the mounted filesystem."""
    try:
        entries = MOUNT_INFO.read_text(errors="surrogateescape").splitlines()
    except FileNotFoundError:
        return {}
    mounts = {}
    for entry in entries:
        left, _, right = entry.partition(" - ")
        fields, filesystem = left.split(), right.split()
        if len(fields) < 6 or len(filesystem) < 3:
            continue
        path = _mount_path(fields[4])
        if any(root in path.parents for root in USB_MOUNT_ROOTS):
            read_only = "ro" in fields[5].split(",") or "ro" in filesystem[2].split(",")
            mounts[path] = StorageMount(path, fields[0], _mount_path(filesystem[1]), read_only)
    return mounts


def mounted_external_storage() -> StorageMount | None:
    user_media = Path("/media") / os.environ.get("USER", "")
    writable = (
        mount for mount in storage_mounts().values()
        if not mount.read_only and mount.device.is_block_device() and os.access(mount.path, os.W_OK)
    )
    return min(writable, key=lambda mount: (user_media not in mount.path.parents, mount.path), default=None)


def _mount_path(value: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def resolve_storage_path(kind: str, mode: str) -> Path:
    if mode == "external":
        external = external_storage_path()
        if external is None:
            return Path("/media")
        return external / "Microplaite" / kind
    if kind == "video":
        return INTERNAL_VIDEO_STORAGE
    return INTERNAL_TIMELAPSE_STORAGE


def external_storage_path() -> Path | None:
    candidates: list[Path] = []
    for root in (Path("/media") / os.environ.get("USER", ""), Path("/media"), Path("/mnt")):
        if not root.exists():
            continue
        try:
            for child in root.iterdir():
                if child.is_dir() and os.access(child, os.W_OK):
                    candidates.append(child)
        except OSError:
            continue
    return candidates[0] if candidates else None


def usb_storage_path() -> Path | None:
    try:
        result = subprocess.run(
            ["lsblk", "--json", "--output", "NAME,TRAN,MOUNTPOINTS"],
            check=True, capture_output=True, text=True, timeout=2,
        )
        devices = json.loads(result.stdout)["blockdevices"]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise OSError("Détection des clés USB indisponible.") from exc

    mounts = (
        path for path in _usb_mountpoints(devices)
        if any(root in path.parents for root in USB_MOUNT_ROOTS) and path.is_mount()
    )
    return min(mounts, key=lambda path: (not os.access(path, os.W_OK), path), default=None)


def _usb_mountpoints(devices: list[dict], on_usb: bool = False) -> Iterator[Path]:
    for device in devices:
        is_usb = on_usb or device.get("tran") == "usb"
        if is_usb:
            for mountpoint in device.get("mountpoints") or ():
                if mountpoint:
                    yield Path(mountpoint)
        yield from _usb_mountpoints(device.get("children", []), is_usb)


def free_bytes(path: Path) -> int:
    try:
        target = path if path.exists() else path.parent
        while not target.exists() and target != target.parent:
            target = target.parent
        return shutil.disk_usage(target).free
    except OSError:
        return 0


def min_free_bytes(path: Path) -> int:
    """Free space that recordings must leave on the disk holding path."""
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        on_root = target.stat().st_dev == Path("/").stat().st_dev
    except OSError:
        return MIN_FREE_BYTES
    return ROOTFS_RESERVE_BYTES if on_root else MIN_FREE_BYTES


def ensure_writable(path: Path) -> None:
    if str(path) == "/media":
        raise RuntimeError("External disk absent or not writable")
    path.mkdir(parents=True, exist_ok=True)
    if free_bytes(path) < min_free_bytes(path):
        raise RuntimeError(f"disk space too low (keeps {format_bytes(min_free_bytes(path))} free)")
    probe = path / ".microplaite_write_test"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink(missing_ok=True)


def format_bytes(value: int) -> str:
    return f"{value / 1024**3:.1f} GiB" if value >= 1024**3 else f"{value // 1024**2} MiB"


def unique_path(base: Path, stem: str, suffix: str) -> Path:
    candidate = base / f"{stem}{suffix}"
    index = 2
    while candidate.exists():
        candidate = base / f"{stem}_{index}{suffix}"
        index += 1
    return candidate


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")
