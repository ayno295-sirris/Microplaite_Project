#!/usr/bin/env python3
"""Deploy a commit to the bench GUI, refusing while a run is active.

Without --go it only checks and prints the plan: nothing changes on the bench
(it does fetch from GitHub). It never flashes the ESP32.
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CHECKOUT = HOME / "dev" / "Microplaite_project"  # The service runs the GUI from here.
SERVICE = "microplaite-control.service"
LOG_DIR = HOME / "MicroplaiteData" / "logs"
APP_LOG = LOG_DIR / "microplaite.log"
HISTORY = LOG_DIR / "deployments.log"
# Every place where services/storage.py can find a USB key.
DATA_ROOTS = ("media/*/Microplaite", "media/*/*/Microplaite", "mnt/*/Microplaite", "run/media/*/*/Microplaite")
FRESH_S = 15
READY_TIMEOUT_S = 40
STABLE_S = 10  # Longer than a crash loop needs to show up (RestartSec=10).
NEEDS_ATTENTION = {
    "firmware/": "firmware changed: the ESP32 is NOT flashed by this deployment",
    "rpi5/raspberrypi5/pyproject.toml": "Python dependencies may have changed: check the .venv first",
    "rpi5/raspberrypi5/deploy/": "service files changed: run scripts/install_autostart.py after deploying",
}


def run(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise SystemExit(f"FAILED: {' '.join(args)}\n{result.stderr.strip()}")
    return result.stdout.strip()


def git(*args: str) -> str:
    return run("git", "-C", str(CHECKOUT), *args)


def service(prop: str) -> str:
    return run("systemctl", "--user", "show", SERVICE, "-p", prop, "--value")


def data_files(folder: str, pattern: str) -> list[Path]:
    roots = [path for root in DATA_ROOTS for path in Path("/").glob(root)] + [HOME / "Microplaite"]
    return [path for root in roots for path in (root / folder).glob(pattern)]


def last_row(path: Path) -> dict[str, str]:
    with path.open("rb") as file:
        header = file.readline().decode()
        file.seek(max(len(header), path.stat().st_size - 4096))
        lines = file.read().decode(errors="replace").splitlines()
    names = next(csv.reader([header]))
    # The last line of a live file may be partial.
    rows = [row for row in csv.reader(lines) if len(row) == len(names)]
    return dict(zip(names, rows[-1])) if rows else {}


def run_blockers() -> tuple[list[str], list[str]]:
    """(what is running, what cannot be decided from here)."""
    if service("ActiveState") != "active":
        return [], []
    blockers, unsure = [], []
    live = [path for path in data_files("logs", "microplaite_*.csv") if time.time() - path.stat().st_mtime < FRESH_S]
    if not live:
        unsure.append("CSV logging is off, so heater and pump cannot be checked from here")
    for path in live:
        row = last_row(path)
        if row.get("heater_mode") != "IDLE":
            blockers.append(f"heater in {row.get('heater_mode')} at {row.get('temp_c')} °C, "
                            f"target {row.get('heater_target_c')} °C")
        if row.get("pump_running") != "False":
            blockers.append(f"pump running at {row.get('pump_rpm')} rpm")
        unsure.append(f"CSV recording in progress: {path.name}")
    started = datetime.strptime(" ".join(service("ActiveEnterTimestamp").split()[1:3]), "%Y-%m-%d %H:%M:%S")
    for path in data_files("timelapse", "timelapse_*/metadata.json"):
        try:
            metadata = json.loads(path.read_text(encoding="utf-8"))
            running = metadata["end"] is None and datetime.fromisoformat(metadata["start"]) >= started
        except (OSError, ValueError, KeyError) as exc:
            if path.stat().st_mtime >= started.timestamp():
                unsure.append(f"timelapse state unreadable: {path} ({exc})")
            continue
        if running:
            blockers.append(f"timelapse running: {path.parent.name}, {metadata.get('frames_captured')} photos")
    return blockers, unsure


def esp32_ready(offset: int) -> bool:
    """True when the GUI started after this log offset has a live ESP32 session."""
    if not APP_LOG.exists():
        return False
    with APP_LOG.open("rb") as file:
        file.seek(offset if APP_LOG.stat().st_size >= offset else 0)  # The log may have rotated.
        text = file.read().decode(errors="replace").rpartition("Starting Microplaite Control")[2]
    return text.rfind("V2 session READY") > text.rfind("V2 session LOST")


def restart_and_verify() -> str:
    """Restart the GUI; return an empty string when it is healthy, else the problem."""
    offset = APP_LOG.stat().st_size if APP_LOG.exists() else 0
    result = subprocess.run(["systemctl", "--user", "restart", SERVICE], capture_output=True, text=True)
    if result.returncode:
        return f"restart failed: {result.stderr.strip()}"
    pid = service("MainPID")
    deadline = time.monotonic() + READY_TIMEOUT_S
    while not esp32_ready(offset):
        if time.monotonic() > deadline:
            return f"no 'V2 session READY' in {APP_LOG} within {READY_TIMEOUT_S} s (GUI or ESP32 link)"
        time.sleep(1)
    time.sleep(STABLE_S)
    if service("ActiveState") != "active" or service("MainPID") != pid:
        return "the GUI stopped or restarted right after the launch"
    if not esp32_ready(offset):
        return "the ESP32 session was lost right after the launch"
    return ""


def record(text: str) -> None:
    with HISTORY.open("a", encoding="utf-8") as file:
        file.write(f"{datetime.now().isoformat(timespec='seconds')} {text}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", nargs="?", default="origin/main", help="default: origin/main")
    parser.add_argument("--go", action="store_true", help="really deploy")
    parser.add_argument("--bench-is-idle", action="store_true",
                        help="the user confirmed that nothing is running; never overrides an active heater, pump or timelapse")
    args = parser.parse_args()

    git("fetch", "--quiet", "origin")
    old = git("rev-parse", "HEAD")
    new = git("rev-parse", "--verify", f"{args.commit}^{{commit}}")
    print(f"Deployed: {git('log', '-1', '--format=%h %cd %s', '--date=short', old)}")
    print(f"Target:   {git('log', '-1', '--format=%h %cd %s', '--date=short', new)}")
    if old == new:
        print("Already deployed, nothing to do.")
        return 0
    dirty = git("status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise SystemExit(f"REFUSED: uncommitted changes in {CHECKOUT}\n{dirty}")

    removed, added = git("rev-list", "--left-right", "--count", f"{old}...{new}").split()
    print(f"Commits: {added} added, {removed} removed")
    print(git("log", "--oneline", "--no-merges", "-20", f"{old}..{new}"))
    print(git("diff", "--stat", old, new))
    changed = git("diff", "--name-only", old, new).splitlines()
    for prefix, warning in NEEDS_ATTENTION.items():
        if any(name.startswith(prefix) for name in changed):
            print(f"! {warning}")
    if git("rev-list", "--count", f"origin/main..{new}") != "0":
        print("! this commit is not merged into origin/main")

    blockers, unsure = run_blockers()
    for reason in blockers + unsure:
        print(f"! {reason}")
    if blockers or (unsure and not args.bench_is_idle):
        print("REFUSED: the bench is in use. A restart would stop the run.")
        return 1
    if not args.go:
        print("Check passed. Nothing was changed; add --go to deploy.")
        return 0

    git("checkout", "--quiet", "--detach", new)
    problem = restart_and_verify()
    if not problem:
        record(f"OK {old[:7]} -> {new[:7]}")
        print(f"DEPLOYED {new[:7]}: GUI active, ESP32 session ready. Roll back with: {old[:7]}")
        return 0

    print(f"FAILED: {problem}\nRolling back to {old[:7]}", file=sys.stderr)
    git("checkout", "--quiet", "--detach", old)
    rollback = restart_and_verify()
    record(f"FAILED {old[:7]} -> {new[:7]} ({problem}); rollback {rollback or 'OK'}")
    print(f"Rollback: {rollback or 'OK, the previous version runs again'}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
