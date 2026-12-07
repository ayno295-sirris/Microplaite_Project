import os
from pathlib import Path

import pytest

from microplaite_ui.services import storage


def test_sd_card_keeps_a_5_gib_reserve_and_other_disks_50_mib(tmp_path, monkeypatch) -> None:
    root_device = Path("/").stat().st_dev
    assert storage.min_free_bytes(Path("/does-not-exist/video")) == storage.ROOTFS_RESERVE_BYTES

    real_stat = Path.stat

    def other_device(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path == tmp_path:
            return os.stat_result((*result[:2], root_device + 1, *result[3:]))
        return result

    monkeypatch.setattr(Path, "stat", other_device)
    assert storage.min_free_bytes(tmp_path) == storage.MIN_FREE_BYTES


def test_ensure_writable_refuses_below_the_reserve(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(storage, "min_free_bytes", lambda _path: 5 * 1024**3)
    monkeypatch.setattr(storage, "free_bytes", lambda _path: 4 * 1024**3)

    with pytest.raises(RuntimeError, match=r"disk space too low \(keeps 5.0 GiB free\)"):
        storage.ensure_writable(tmp_path / "video")
