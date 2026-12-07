#!/usr/bin/env python3
"""Bound a diagnostic child. This script only signals the group it starts."""

import argparse
import os
import signal
import subprocess
import time
from pathlib import Path

from sample_process import kib, proc_fields


def available_kib():
    return kib(proc_fields(Path("/proc/meminfo")), "MemAvailable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rss-mib", type=int, default=384)
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--reserve-mib", type=int, default=720)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or min(args.rss_mib, args.seconds, args.reserve_mib) <= 0:
        parser.error("Provide a command and positive resource limits")
    if available_kib() < (args.rss_mib + args.reserve_mib) * 1024:
        print("guard: insufficient available memory for this trial", flush=True)
        return 2
    started = time.monotonic()
    child = subprocess.Popen(command, start_new_session=True)
    status_path = Path("/proc") / str(child.pid) / "status"
    peak = 0
    reason = "completed"
    try:
        while child.poll() is None:
            try:
                status = proc_fields(status_path)
                if "VmHWM" in status:
                    peak = max(peak, kib(status, "VmHWM"))
            except FileNotFoundError:
                break
            if peak >= args.rss_mib * 1024:
                reason = "RSS limit"
                break
            if available_kib() < args.reserve_mib * 1024:
                reason = "system memory reserve"
                break
            if time.monotonic() - started >= args.seconds:
                reason = "time limit"
                break
            time.sleep(0.025)
    finally:
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        code = child.wait()
        print(f"guard: {reason}, child exit={code}, peak sampled={peak} KiB, "
              f"elapsed={time.monotonic()-started:.3f}s", flush=True)
    return 124 if reason != "completed" else code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(main())
