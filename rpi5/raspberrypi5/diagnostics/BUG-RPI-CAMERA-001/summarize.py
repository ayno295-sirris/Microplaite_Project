#!/usr/bin/env python3
"""Summarize incident telemetry, passive samples and optional MP4 metadata."""

import argparse
import csv
import json
import os
import re
import struct
from collections import Counter
from pathlib import Path
from statistics import median


def describe(series):
    values = sorted(series)
    if not values:
        return "n=0"
    p95 = values[int(0.95 * (len(values) - 1))]
    return f"n={len(values)} min={values[0]:.1f} médiane={median(values):.1f} p95={p95:.1f} max={values[-1]:.1f}"


def gaps(values):
    return [b - a for a, b in zip(values, values[1:])]


def telemetry(path):
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    print("Première et dernière ligne", rows[0], rows[-1], sep="\n")
    for key in ("comm_state", "system_state", "session_active", "safety", "heater_mode", "pump_running"):
        print(key, dict(Counter(row[key] for row in rows)))
    windows = {
        "CSV complet": rows,
        "vidéo avant retrait UVC": [row for row in rows if int(row["rpi_monotonic_ms"]) < 56124816],
        "retrait UVC ± 5 s": [row for row in rows if abs(int(row["rpi_monotonic_ms"]) - 56124816) <= 5000],
        "après fin des écritures MP4": [row for row in rows if int(row["rpi_monotonic_ms"]) > 56153000],
        "dernière minute": [row for row in rows if int(row["rpi_monotonic_ms"]) >=
                            int(rows[-1]["rpi_monotonic_ms"]) - 60000],
    }
    for name, window in windows.items():
        rpi = [int(row["rpi_monotonic_ms"]) for row in window]
        esp = [int(row["esp32_uptime_ms"]) for row in window]
        ages = [int(row["heartbeat_age_ms"]) for row in window]
        # The two firmware fields are emitted at slightly different millis().
        # Cluster samples within 50 ms, then use the newest point in each group.
        groups = []
        for last in sorted(set(uptime - age for uptime, age in zip(esp, ages))):
            if groups and last - groups[-1] <= 50:
                groups[-1] = last
            else:
                groups.append(last)
        print(name)
        print("  Intervalles STATUS reçus (ms)", describe(gaps(rpi)))
        print("  Âge mesuré du heartbeat (ms)", describe(ages))
        print("  Intervalle estimé de heartbeats ESP32 observés (ms)", describe(gaps(groups)))
        print("  Variation RPi − ESP32 (ms)", describe(r - e for r, e in zip(rpi, esp)))
    print("Décroissance ESP32 entre deux lignes (ms)",
          [(row["timestamp_iso"], delta) for row, delta in zip(rows[1:],
             gaps([int(row["esp32_uptime_ms"]) for row in rows])) if delta < 0])
    print("Derniers écarts RPi − ESP32 (ms)", [
        (row["timestamp_iso"], int(row["rpi_monotonic_ms"]) - int(row["esp32_uptime_ms"]))
        for row in rows[-14:]
    ])


def resources(path):
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    column = lambda key: [int(row[key]) for row in rows]
    duration = gaps([float(row["monotonic_s"]) for row in rows])
    cpu = [100 * ticks / (os.sysconf("SC_CLK_TCK") * elapsed)
           for ticks, elapsed in zip(gaps(column("cpu_ticks")), duration)]
    print("Échantillonnage", rows[0]["timestamp"], rows[-1]["timestamp"], len(rows))
    print("CPU (% d’un cœur)", describe(cpu))
    for name in ("rss_kib", "peak_rss_kib", "virtual_kib", "swap_kib", "available_kib",
                 "threads", "fds", "camera_fds", "serial_fds", "mp4_fds"):
        values = column(name)
        print(name, min(values), max(values))
    for name in ("major_faults", "read_bytes", "write_bytes", "swap_in_pages", "swap_out_pages"):
        values = column(name)
        print("delta " + name, values[-1] - values[0])


def video(path):
    print("Vidéo (lecture seule)", path.stat().st_size, "octets")
    with path.open("rb") as stream:
        end = os.fstat(stream.fileno()).st_size
        while stream.tell() + 8 <= end:
            offset = stream.tell()
            size, kind = struct.unpack("!I4s", stream.read(8))
            if size == 1:
                size = struct.unpack("!Q", stream.read(8))[0]
            if kind == b"mdat":
                break
            if size < 8:
                raise ValueError(f"En-tête MP4 inattendu à {offset}")
            stream.seek(offset + size)
        else:
            raise ValueError("Aucune boîte mdat")
        first_nal = stream.tell()
        limit = min(offset + size, end) if size else end
        prefix = stream.read(min(limit - first_nal, 64 * 1024))
        if b"x265 (build" not in prefix:
            raise ValueError("Aucune signature x265 dans le début du mdat")
        settings = prefix.split(b"x265 (build", 1)[1][:4096]
        for key in (b"input-res", b"fps", b"bitdepth", b"input-csp", b"frame-threads", b"bframes", b"rc-lookahead"):
            match = re.search(rb"\b" + key + rb"=([0-9x/]+)", settings)
            print(key.decode(), match[1].decode() if match else "?")
        stream.seek(first_nal)
        nal_types = Counter()
        frames = incomplete = 0
        while stream.tell() + 4 <= limit:
            start = stream.tell()
            nal_len = int.from_bytes(stream.read(4), "big")
            if nal_len < 3 or start + 4 + nal_len > limit:
                incomplete = limit - start
                break
            head = stream.read(3)
            nal_type = (head[0] >> 1) & 63
            nal_types[nal_type] += 1
            frames += nal_type < 32 and bool(head[2] & 0x80)
            stream.seek(start + 4 + nal_len)
        print("NAL HEVC complètes par type", dict(nal_types))
        print("Premières tranches de trames complètes", frames)
        print("Octets de la NAL incomplète en fin de fichier", incomplete)


def simulations(directory):
    labels = (
        "T01", "T02", "T03", "T04", "T05", "T06-T10-verified", "T07-spaced", "T07-burst",
        "T08-video-h264", "T09", "T11-stack", "T11-status-only", "T11-recovery", "T13-latched", "T14",
    )
    details = (
        "v2_exceptions", "page_changes", "zoom_updates", "photo_files", "timelapse_frames",
        "frames_and_mp4_bytes", "recorder_children_after_stop", "session_before_reconnect",
        "displayed_comm_state", "heartbeat_running", "start_stop_cycles",
    )
    print("Test | durée (s) | CPU (%1c) | RSS (Kio) début/fin | threads | FD | "
          "GUI p95/max (ms) | HB p95/max (ms) | trames | détails")
    for label in labels:
        content = (directory / f"sim-{label}.log").read_text()
        start = content.index('{\n  "case"')
        row, _ = json.JSONDecoder().raw_decode(content[start:])
        timing = [
            (row[name].get("p95"), row[name].get("max"))
            for name in ("gui_20ms_timer_gap_ms", "heartbeat_acknowledged_gap_ms")
        ]
        print(label, row["seconds"], row["cpu_percent_of_one_core"], row["rss_kib_before_and_after"],
              row["threads_before_and_after"], row["fds_before_and_after"], timing, row["frames"],
              {key: row[key] for key in details if key in row})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", type=Path)
    parser.add_argument("--process", type=Path)
    parser.add_argument("--video", type=Path)
    parser.add_argument("--simulations", type=Path)
    options = parser.parse_args()
    if options.status:
        telemetry(options.status)
    if options.process:
        resources(options.process)
    if options.video:
        video(options.video)
    if options.simulations:
        simulations(options.simulations)


if __name__ == "__main__":
    main()
