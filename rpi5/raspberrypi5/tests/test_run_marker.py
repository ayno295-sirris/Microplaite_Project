from __future__ import annotations

from pathlib import Path

from microplaite_ui.services.run_marker import RunMarker


def test_marker_reports_a_previous_run_until_cleared(tmp_path: Path) -> None:
    marker = RunMarker(tmp_path / "logs" / "microplaite-running.json", boot_id="boot-a")

    assert marker.previous_run() is None
    marker.write(logging_wanted=True)
    assert marker.previous_run() == {"logging": True, "boot_id": "boot-a"}
    marker.write(logging_wanted=False)
    assert marker.previous_run() == {"logging": False, "boot_id": "boot-a"}
    marker.clear()
    assert marker.previous_run() is None


def test_corrupted_marker_still_counts_as_an_unclean_stop(tmp_path: Path) -> None:
    path = tmp_path / "microplaite-running.json"
    path.write_text("{trunc", encoding="utf-8")

    assert RunMarker(path).previous_run() == {}


def test_boot_id_tells_a_pi_reboot_from_an_application_crash(tmp_path: Path) -> None:
    path = tmp_path / "microplaite-running.json"
    RunMarker(path, boot_id="boot-a").write(logging_wanted=False)
    previous = RunMarker(path, boot_id="boot-a").previous_run()

    assert RunMarker(path, boot_id="boot-a").pi_rebooted_since(previous) is False
    assert RunMarker(path, boot_id="boot-b").pi_rebooted_since(previous) is True
    assert RunMarker(path, boot_id="boot-b").pi_rebooted_since({}) is False


def test_current_boot_id_is_read_from_the_kernel() -> None:
    marker = RunMarker(Path("unused.json"))

    assert len(marker.boot_id) == 36
