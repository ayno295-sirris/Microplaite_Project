---
name: bench-check
description: Health report of a Microplaite bench run, live or finished - temperature regulation, CSV gaps, ESP32 resets, safety flags, pump, timelapse photos, app log warnings and USB faults. Use when the user asks how the run, the bench or the endurance test is going, or wants a run checked.
argument-hint: "[csv path] [--hours N]"
---

# Bench check

Read-only. Never stop, restart or click anything on the bench while checking it.

1. Run the script from this skill's folder, with the user's arguments if any:

   ```bash
   nice -n 10 python3 <skill folder>/scripts/bench_check.py [csv] [--hours N]
   ```

   Without a CSV it takes the most recently written one (USB key, then SD card).
   `--hours N` limits the check to the end of a long run.

2. Lines starting with `!` are points to look at, not verdicts. Judge each one:
   - A `Global STOP requested` or a setpoint change is someone using the screen.
   - A skipped photo with a camera recovery a few seconds later is minor. Many of
     them, or kernel USB faults, point to the camera cable or port.
   - An ESP32 reset, a latched error, an inactive session, an app restart or a
     heartbeat age over 1 s is serious: read `~/MicroplaiteData/logs/microplaite.log`
     around that time before explaining it.
   - A short temperature deviation that recovers is a disturbance. A drift in the
     hourly table is a regulation problem.

3. Answer in the user's language: the verdict first, then temperature (mean ± standard
   deviation against the target), link and safety, photos, and anything to act on, with
   times. Say what the data cannot show; do not guess a cause.

Reference: the verified firmware holds 41.10 °C within ± 0.06 °C (standard deviation) at
about 3 % heater output.
