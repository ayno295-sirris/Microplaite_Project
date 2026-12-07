from __future__ import annotations

from pathlib import Path

from microplaite_ui.services.run_marker import RunMarker


def test_marker_reports_a_previous_run_until_cleared(tmp_path: Path) -> None:
    marker = RunMarker(tmp_path / "logs" / "microplaite-running.json")

    assert marker.previous_run() is None
    marker.write(logging_wanted=True)
    assert marker.previous_run() == {"logging": True}
    marker.write(logging_wanted=False)
    assert marker.previous_run() == {"logging": False}
    marker.clear()
    assert marker.previous_run() is None


def test_corrupted_marker_still_counts_as_an_unclean_stop(tmp_path: Path) -> None:
    path = tmp_path / "microplaite-running.json"
    path.write_text("{trunc", encoding="utf-8")

    assert RunMarker(path).previous_run() == {}
