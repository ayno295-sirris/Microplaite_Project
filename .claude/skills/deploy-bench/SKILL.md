---
name: deploy-bench
description: Deploy a commit to the Microplaite bench GUI on the Raspberry Pi, with run protection, verification and automatic rollback.
argument-hint: "[commit, default origin/main]"
disable-model-invocation: true
---

# Deploy to the bench

Runs on the bench Raspberry Pi. It updates `~/dev/Microplaite_project` and restarts
`microplaite-control.service`. It never flashes the ESP32.

1. Check first, with the commit the user gave (default `origin/main`):

   ```bash
   python3 <skill folder>/scripts/deploy_bench.py [commit]
   ```

2. If it prints `REFUSED`, stop and tell the user what is running. Never work around it:
   do not stop the run, restart the service by hand or edit the script.
   `--bench-is-idle` is allowed only after the user has said, in this conversation, that
   nothing is running on the bench. It is meant for the cases the script cannot decide,
   such as CSV logging being off. It never overrides an active heater, pump or timelapse.

3. If it prints a `!` about dependencies or service files, or says the commit is not
   merged, tell the user and ask before going on. A `!` about firmware is information
   only: say that the ESP32 keeps its current firmware.

4. Otherwise deploy:

   ```bash
   python3 <skill folder>/scripts/deploy_bench.py [commit] --go
   ```

   It waits for the GUI and the ESP32 session, and rolls back by itself on failure.

5. Report the deployed commit, the previous one (the rollback target) and the result.
   After a success, ask the user to look at the screen: the script cannot see it.

To roll back later, run the same steps with the previous commit. The history is in
`~/MicroplaiteData/logs/deployments.log`.
