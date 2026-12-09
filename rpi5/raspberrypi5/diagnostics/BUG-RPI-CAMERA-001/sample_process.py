#!/usr/bin/env python3
"""Sample a local process via /proc without attaching or sending signals."""

import argparse
import csv
import os
import sys
import time
from datetime import datetime
from pathlib import Path


def proc_fields(path):
    return {
        key: value.strip()
        for key, _, value in (line.partition(":") for line in path.read_text().splitlines())
    }


def kib(fields, key):
    return int(fields[key].split()[0])


def sample(proc):
    status = proc_fields(proc / "status")
    stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    mem = proc_fields(Path("/proc/meminfo"))
    vm = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
    io = proc_fields(proc / "io")
    targets = []
    for fd in (proc / "fd").iterdir():
        try:
            targets.append(os.readlink(fd))
        except FileNotFoundError:
            continue
    with Path("/proc/stat").open() as handle:
        cpu = list(map(int, handle.readline().split()[1:9]))
    return {
        "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "monotonic_s": round(time.monotonic(), 3),
        "cpu_ticks": int(stat[11]) + int(stat[12]),
        "major_faults": int(stat[9]),
        "rss_kib": kib(status, "VmRSS"),
        "peak_rss_kib": kib(status, "VmHWM"),
        "virtual_kib": kib(status, "VmSize"),
        "swap_kib": kib(status, "VmSwap"),
        "threads": int(status["Threads"]),
        "fds": len(targets),
        "camera_fds": sum(target.startswith("/dev/video") for target in targets),
        "serial_fds": sum(target.startswith(("/dev/ttyUSB", "/dev/ttyACM")) for target in targets),
        "mp4_fds": sum(target.endswith(".mp4") for target in targets),
        "read_bytes": int(io["read_bytes"]),
        "write_bytes": int(io["write_bytes"]),
        "available_kib": kib(mem, "MemAvailable"),
        "swap_free_kib": kib(mem, "SwapFree"),
        "swap_in_pages": int(vm["pswpin"]),
        "swap_out_pages": int(vm["pswpout"]),
        "cpu_total_ticks": sum(cpu),
        "cpu_iowait_ticks": cpu[4],
        "main_wchan": (proc / "wchan").read_text().strip(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("--samples", type=int, default=120)
    parser.add_argument("--interval", type=float, default=1.0)
    options = parser.parse_args()
    if options.pid < 1 or options.samples < 1 or options.interval <= 0:
        parser.error("PID, samples and interval must be positive")
    proc = Path("/proc") / str(options.pid)
    base = time.monotonic()
    writer = None
    for i in range(options.samples):
        time.sleep(max(0.0, base + i * options.interval - time.monotonic()))
        row = sample(proc)
        if writer is None:
            writer = csv.DictWriter(sys.stdout, fieldnames=row)
            writer.writeheader()
        writer.writerow(row)
        sys.stdout.flush()


if __name__ == "__main__":
    main()
