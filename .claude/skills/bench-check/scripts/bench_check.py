#!/usr/bin/env python3
"""Read-only health report of one bench run (STATUS CSV, timelapse, logs, system).

Standard library only. It never opens the serial port, the camera or the GUI.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path.home()
# Every place where services/storage.py can find a USB key.
USB_ROOTS = ("/media/*", "/media/*/*", "/mnt/*", "/run/media/*/*")
CSV_DIRS = [root + "/Microplaite/logs" for root in USB_ROOTS]
TIMELAPSE_DIRS = [root + "/Microplaite/timelapse" for root in USB_ROOTS]
APP_LOG_DIR = HOME / "MicroplaiteData" / "logs"

GAP_MS = 1000  # STATUS rows normally arrive every ~200 ms.
HEARTBEAT_WARNING_MS = 1000  # SupervisionService::HEARTBEAT_WARNING_MS.
SETTLED_C = 0.5  # Warm-up ends when the target is first within this band.
SETTLE_MARGIN_S = 600  # Then skip the overshoot before computing statistics.
DEVIATION_C = 0.3  # Deviation events after warm-up (noise is about +/-0.2 C).
MEAN_ERROR_C = 0.1
LIVE_S = 15
USB_FAULT = re.compile(r"usb .*(error|disconnect|reset|not responding|unable)|uvcvideo.*(fail|error|-71)", re.IGNORECASE)


class Stats:
    def __init__(self) -> None:
        self.n, self.mean, self._m2 = 0, 0.0, 0.0
        self.low, self.high, self.output = math.inf, -math.inf, 0.0

    def add(self, value: float, output: float) -> None:
        self.n += 1
        delta = value - self.mean
        self.mean += delta / self.n
        self._m2 += delta * (value - self.mean)
        self.low, self.high = min(self.low, value), max(self.high, value)
        self.output += output

    def __str__(self) -> str:
        deviation = math.sqrt(self._m2 / self.n)
        return (f"{self.mean:6.2f} ± {deviation:.2f} °C  (min {self.low:.2f}, max {self.high:.2f}, "
                f"output {self.output / self.n:.1f} %, {self.n} rows)")


def number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def clock(when: datetime) -> str:
    return when.strftime("%m-%d %H:%M:%S")


def newest_csv() -> Path | None:
    files = [path for pattern in CSV_DIRS for path in Path("/").glob(pattern[1:] + "/microplaite_*.csv")]
    files += (HOME / "Microplaite" / "logs").glob("microplaite_*.csv")
    files += APP_LOG_DIR.glob("microplaite_*.csv")
    return max(files, key=lambda path: path.stat().st_mtime, default=None)


def command(*args: str) -> str | None:
    """Output of a read-only system command, None when it is missing or fails."""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def complete_jpeg(path: Path) -> bool:
    """True when the file ends with the JPEG end marker, or is still being written."""
    info = path.stat()
    if datetime.now().timestamp() - info.st_mtime < 10:
        return True
    if info.st_size < 4:
        return False
    with path.open("rb") as file:
        file.seek(-2, 2)
        return file.read() == b"\xff\xd9"


class Report:
    def __init__(self) -> None:
        self.issues: list[str] = []

    def section(self, title: str) -> None:
        print(f"\n## {title}")

    def line(self, text: str, issue: bool = False) -> None:
        print(f"{'!' if issue else '-'} {text}")
        if issue:
            self.issues.append(text)


def check_csv(path: Path, since: datetime | None, report: Report) -> tuple[datetime, datetime]:
    first = last = None
    previous: dict[str, str] = {}
    rows = malformed = heartbeat_late = 0
    heartbeat_max = 0.0
    gaps: list[tuple[datetime, float]] = []
    resets: list[datetime] = []
    bad: dict[str, list] = {}
    changes: list[str] = []
    pump: list[tuple[datetime, str]] = []
    regulation, hourly = Stats(), {}
    period_start = settled_at = None
    deviations: list[list] = []

    with path.open(newline="", encoding="utf-8", errors="replace") as file:
        reader = csv.DictReader(file)
        for row in reader:
            try:
                when = datetime.fromisoformat(row["timestamp_iso"]).replace(tzinfo=None)
                monotonic, uptime = int(row["rpi_monotonic_ms"]), number(row["esp32_uptime_ms"])
                heater, target = row["heater_mode"], number(row["heater_target_c"])
                temperature, output = number(row["temp_c"]), number(row["heater_output_percent"]) or 0.0
                heartbeat = number(row["heartbeat_age_ms"])
            except (KeyError, TypeError, ValueError):
                malformed += 1  # A live file may end with a partial row.
                continue
            if since and when < since:
                continue
            rows += 1
            first, last = first or when, when
            if previous:
                gap = monotonic - int(previous["rpi_monotonic_ms"])
                if gap > GAP_MS:
                    gaps.append((when, gap / 1000))
                before = number(previous["esp32_uptime_ms"])
                # millis() wraps after 49.7 days: that is not a reset.
                if uptime is not None and before is not None and uptime < before < 2**32 - 60_000:
                    resets.append(when)
            if heartbeat is not None:
                heartbeat_max = max(heartbeat_max, heartbeat)
                heartbeat_late += heartbeat > HEARTBEAT_WARNING_MS

            problems = {
                "temperature invalid": row["temperature_valid"] != "True",
                f"temperature fault {row['temperature_fault']}": row["temperature_fault"] not in ("0", ""),
                f"safety {row['safety']}": row["safety"] != "OK",
                f"last_error {row['last_error']}": row["last_error"] not in ("", "NONE"),
                "error latched": row["error_latched"] == "True",
                f"comm_state {row['comm_state']}": row["comm_state"] != "ACTIVE",
                "session inactive": row["session_active"] != "True",
            }
            for name in (name for name, active in problems.items() if active):
                bad.setdefault(name, [when, when, 0])
                bad[name][1], bad[name][2] = when, bad[name][2] + 1

            if not previous or row["pump_running"] != previous["pump_running"]:
                if previous or row["pump_running"] == "True":
                    pump.append((when, f"on {row['pump_rpm']} rpm" if row["pump_running"] == "True" else "off"))
            setting = (heater, row["heater_target_c"])
            if not previous or setting != (previous["heater_mode"], previous["heater_target_c"]):
                changes.append(f"{clock(when)} {heater} target {row['heater_target_c']} °C")
                period_start, settled_at = when, None
            previous = row

            if heater not in ("PID", "ONOFF") or temperature is None or target is None:
                continue
            error = temperature - target
            if settled_at is None:
                if abs(error) <= SETTLED_C:
                    settled_at = when
                    minutes = (when - period_start).total_seconds() / 60
                    changes.append(f"{clock(when)} within {SETTLED_C} °C of target after {minutes:.1f} min")
                continue
            if when - settled_at < timedelta(seconds=SETTLE_MARGIN_S):
                continue
            regulation.add(temperature, output)
            hourly.setdefault(when.strftime("%m-%d %Hh"), Stats()).add(error, output)
            if abs(error) > DEVIATION_C:
                if deviations and when - deviations[-1][1] < timedelta(seconds=60):
                    deviations[-1][1] = when
                    deviations[-1][2] = max(deviations[-1][2], error, key=abs)
                else:
                    deviations.append([when, when, error])

    if first is None or last is None:
        raise SystemExit(f"No usable row in {path}")

    report.section("Run")
    age = (datetime.now() - last).total_seconds()
    report.line(f"CSV: {path}")
    report.line(f"{clock(first)} -> {clock(last)} ({(last - first).total_seconds() / 3600:.1f} h, {rows} rows), "
                + ("LIVE" if age <= LIVE_S else f"finished {age / 3600:.1f} h ago"))
    start = first - timedelta(minutes=10)
    earlier = [other.name for other in path.parent.glob("microplaite_*.csv")
               if other != path and start < datetime.fromtimestamp(other.stat().st_mtime) <= first]
    if earlier and not since:
        report.line(f"another CSV ended less than 10 min before this one (restart?): {', '.join(earlier)}", True)
    print("Heater settings (last 12):")
    for change in changes[-12:]:
        print(f"    {change}")

    report.section("Regulation (from 10 min after reaching the target)")
    if regulation.n:
        report.line(f"measured {regulation}")
        error = sum(item.mean * item.n for item in hourly.values()) / regulation.n
        report.line(f"mean error to target {error:+.3f} °C", abs(error) > MEAN_ERROR_C)
        print("Hourly error to target:")
        for hour, item in hourly.items():
            print(f"    {hour}  {item}")
        for begin, end, worst in deviations[:10]:
            report.line(f"deviation {worst:+.2f} °C from {clock(begin)} to {clock(end)}", abs(worst) > SETTLED_C)
        if len(deviations) > 10:
            report.line(f"{len(deviations)} deviations beyond {DEVIATION_C} °C in total", True)
    else:
        report.line("no settled regulation in this period")

    report.section("Link, safety and pump")
    worst_gap = max((gap for _, gap in gaps), default=0)
    report.line(f"CSV gaps over 1 s: {len(gaps)}"
                + (f", worst {worst_gap:.1f} s, first at {clock(gaps[0][0])}" if gaps else ""), bool(gaps))
    report.line(f"ESP32 resets: {len(resets)} {[clock(when) for when in resets[:5]] or ''}", bool(resets))
    report.line(f"heartbeat age max {heartbeat_max:.0f} ms, {heartbeat_late} rows over 1 s", heartbeat_late > 0)
    if malformed > 1:
        report.line(f"{malformed} malformed CSV rows", True)
    for name, (begin, end, count) in bad.items():
        report.line(f"{name}: {count} rows, {clock(begin)} -> {clock(end)}", True)
    if not bad:
        report.line("temperature, safety, error and session flags clean throughout")
    report.line(f"pump: {len(pump)} on/off changes"
                + (": " + "; ".join(f"{clock(when)} {text}" for when, text in pump[-6:]) if pump else ", off throughout"))
    return first, last


def check_timelapse(first: datetime, last: datetime, report: Report) -> None:
    report.section("Timelapse")
    folders = [path for pattern in TIMELAPSE_DIRS for path in Path("/").glob(pattern[1:] + "/timelapse_*")]
    folders += (HOME / "Microplaite" / "timelapse").glob("timelapse_*")
    found = False
    for folder in sorted(folders):
        try:
            metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
            start = datetime.fromisoformat(metadata["start"])
            end = datetime.fromisoformat(metadata["end"]) if metadata["end"] else None
        except (OSError, ValueError, KeyError) as exc:
            stamp = datetime.fromtimestamp(folder.stat().st_mtime)
            if first <= stamp <= last + timedelta(minutes=10):
                report.line(f"{folder}: metadata unreadable ({exc})", True)
            continue
        if start > last or (end and end < first):
            continue
        photos = sorted(folder.rglob("img_*.jpg"), key=lambda path: path.name)
        newest = max((path.stat().st_mtime for path in photos), default=start.timestamp())
        if end is None and datetime.fromtimestamp(newest) < first:
            continue  # An older session that never recorded its end.
        found = True
        interval = float(metadata["interval_s"])
        report.line(f"{folder.name}: every {interval:g} s, {'running' if end is None else 'ended ' + clock(end)}")
        captured, skipped = metadata["frames_captured"], metadata["frames_skipped"]
        # A capture reported as skipped can still have left a complete file on disk.
        report.line(f"whole session: {captured} photos captured, {skipped} reported skipped, "
                    f"{len(photos)} files on disk", skipped > 0 or len(photos) < captured)
        broken = [path.name for path in photos if not complete_jpeg(path)]
        if broken:
            report.line(f"{len(broken)} incomplete photo files, first {broken[0]}", True)
        if metadata["errors"]:
            report.line(f"errors: {metadata['errors'][-3:]}", True)
        late = datetime.now().timestamp() - newest
        if end is None and (datetime.now() - last).total_seconds() <= LIVE_S:
            report.line(f"last photo {late:.0f} s ago", late > 2 * interval + 30)
    if not found:
        report.line("no timelapse during this run")


def check_app_log(first: datetime, last: datetime, report: Report) -> None:
    report.section("Application log")
    messages: Counter[str] = Counter()
    seen: dict[str, list[str]] = {}
    starts = 0
    # Rotated files are named microplaite.log.1, .2, ...
    for path in APP_LOG_DIR.glob("microplaite.log*"):
        for text in path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = text.split(" ", 4)
            try:
                when = datetime.strptime(" ".join(parts[:2]), "%Y-%m-%d %H:%M:%S,%f")
            except ValueError:
                continue
            if not first <= when <= last or len(parts) < 5:
                continue
            starts += "Starting Microplaite Control" in text
            if parts[2] in ("WARNING", "ERROR", "CRITICAL"):
                message = parts[4].split("] ", 1)[-1]
                key = parts[2] + " " + re.sub(r"\S*/\S+|\d+", "#", message)[:140]
                messages[key] += 1
                seen.setdefault(key, []).append(clock(when))
    report.line(f"application restarts during the run: {starts}", starts > 0)
    for key, count in messages.most_common(12):
        times = sorted(seen[key])
        report.line(f"{count} x {key} ({', '.join(times[:4])}{', ...' if count > 4 else ''})", True)
    if not messages:
        report.line("no warning or error")


def check_system(first: datetime, last: datetime, csv_path: Path, report: Report) -> None:
    report.section("Raspberry Pi")
    kernel = command("journalctl", "-k", "--no-pager", "-o", "short-iso", "--since", str(first), "--until", str(last))
    if kernel is None:
        report.line("kernel log not readable", True)
    else:
        faults = [text for text in kernel.splitlines() if USB_FAULT.search(text)]
        report.line(f"kernel USB faults: {len(faults)}" + (f", last: {faults[-1]}" if faults else ""), bool(faults))
    throttled = command("vcgencmd", "get_throttled")
    if throttled is not None:
        report.line(f"power and thermal: {throttled.strip()} (0x0 = no undervoltage since boot)", "0x0" not in throttled)
    for label, path in (("data disk", csv_path.parent), ("SD card", HOME)):
        free = shutil.disk_usage(path).free / 1024**3
        report.line(f"{label}: {free:.1f} GiB free", free < 5)
    service = command("systemctl", "--user", "show", "microplaite-control", "-p", "ActiveState", "-p", "NRestarts")
    if service is not None:
        report.line("GUI service: " + " ".join(service.split()), "ActiveState=active" not in service)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", nargs="?", type=Path, help="STATUS CSV; default: the most recently written one")
    parser.add_argument("--hours", type=float, help="only the last N hours of the CSV")
    args = parser.parse_args()
    path = args.csv or newest_csv()
    if path is None:
        raise SystemExit("No microplaite_*.csv found on a USB key or on the SD card.")
    since = None
    if args.hours:
        since = datetime.fromtimestamp(path.stat().st_mtime) - timedelta(hours=args.hours)

    report = Report()
    first, last = check_csv(path, since, report)
    check_timelapse(first, last, report)
    check_app_log(first, last, report)
    check_system(first, last, path, report)
    report.section(f"Summary: {len(report.issues)} point(s) to look at")
    for issue in report.issues:
        print(f"! {issue}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
