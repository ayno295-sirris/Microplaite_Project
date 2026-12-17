# Microplaite Raspberry GUI

Python/PySide6 interface for supervising the Microplaite ESP32 over UART. The normal application starts in real serial mode and tries to connect to the ESP32. The ESP32 firmware is read-only and keeps primary responsibility for safety, PID, heating, thermocouple reading, STOP, and fault handling.

## Architecture

- GUI: PySide6, fixed 1280 x 720 on Windows.
- Trend graph: minimal `pyqtgraph` temperature curve.
- Flow: UI -> AppController -> Esp32Client.
- `SerialEsp32Client`: UART client for `COM10` on Windows, auto-detected ESP32 USB serial on Raspberry Pi, or `/dev/serial0` fallback.
- `FakeEsp32Client`: kept only for unit tests and internal development checks.
- Raspberry/PC role: interface, supervision, recent logs, and operator actions.

The GUI never talks directly to the serial port.
Live updates use `LOG_ON 200` and one Qt timer that reads available serial lines without blocking. There is no worker thread or internal event bus. `REFRESH STATUS` remains a manual diagnostic button.

## Main Screen

- Header: title, serial port state, and global state (`DISCONNECTED`, `IDLE`, `RUNNING`, `ERROR`).
- Left panel: large current temperature and a five-minute live temperature graph fed by `LOG,time_ms,temp,target,heater,gpio14,mode,sensor,fault`.
- Center panel: target, mode, heater output, sensor state, fault state, last error, Pump preview,
  Timelapse preview, and Camera preview.
- Right panel: large touch actions for `START PID`, `STOP`, `CLEAR ERROR`, and `REFRESH STATUS`.
- Bottom strip: compact status summary and a short log area capped to fit the 1280 x 720 landscape screen.

The layout is optimized for Raspberry Pi Touch Display 2 in 1280 x 720 landscape mode. STOP stays large, red, and always visible.

Pump and Timelapse controls are usable from the UI:

- Pump RPM, START PUMP, STOP PUMP, and PRIME update `AppState.pump` and the Home card locally.
- Timelapse uses `AppController` to set NeoPixel brightness, turn the ring on just before capture,
  and turn it off in `finally` after every capture attempt.
- The Timelapse page provides storage selection, disk free space, interval, NeoPixel power,
  light duration, finite or infinite duration, Start/Stop, Test Capture, Live Video Start/Stop,
  optional live video recording, frame count, last saved file, and `metadata.json`.

The Camera page first tries Picamera2/libcamera full-frame RGB capture for raw 4:3 display.
Qt Multimedia remains the fallback camera path and is used for `video_YYYYMMDD_HHMMSS.mp4`
recording to the selected internal or external storage. It keeps the touchable BACK button and does not add OpenCV.

## Timelapse Manual Test

1. Start the UI on the Raspberry Pi with the camera, ESP32, and NeoPixel connected.
2. Open `Timelapse`, select `Internal Raspberry Pi`, and confirm the displayed path and disk free value.
3. Press `START LIVE VIDEO`, wait for a stable image, then press `TEST CAPTURE`.
4. Confirm the NeoPixel turns on only during the configured light duration and turns off after capture.
5. Confirm `Last file` points to `test_capture_YYYYMMDD_HHMMSS.jpg` and the image opens from that path.
6. Enable `Record video`, choose storage, press `START LIVE`, then `STOP LIVE`, and confirm the
   saved `video_*.mp4` exists in `~/Microplaite/video` or the external disk.
7. Set interval to `10 seconds`, light duration to `1.0 s`, duration to `1 min`, then press `START TIMELAPSE`.
8. Confirm the frame counter increments without UI freeze and the NeoPixel turns off after every frame.
9. Press `STOP` and verify the session folder contains `img_*.jpg` and `metadata.json`.
10. Repeat with `External disk` inserted, then remove or unmount it before start to confirm a clear storage error.

## Run

From `rpi5/raspberrypi5`:

```powershell
python -m pip install -e .
```

Recommended Windows run. This tries `COM10` by default:

```powershell
python scripts\run_microplaite_ui.py
```

Explicit Windows COM10 run:

```powershell
python scripts\run_microplaite_ui.py --port COM10
```

Raspberry Pi run. This auto-detects the ESP32 on `/dev/serial/by-id/*`, `/dev/ttyACM*`, or `/dev/ttyUSB*`, then falls back to `/dev/serial0`:

```bash
scripts/launch_microplaite_ui.sh
```

Manual full-screen Raspberry Pi run:

```bash
scripts/launch_microplaite_ui.sh --fullscreen
```

Manual Raspberry Pi port override:

```bash
python scripts/run_microplaite_ui.py --port /dev/ttyUSB0
MICROPLAITE_SERIAL_PORT=/dev/ttyUSB0 python scripts/run_microplaite_ui.py
```

Install a clickable Raspberry Pi desktop/menu shortcut:

```bash
python scripts/install_desktop_shortcut.py
```

If the ESP32 is not connected, the UI shows the selected port as disconnected and `ESP32 not connected`. It does not switch to fake data.

## Raspberry Pi graphical autostart

The Raspberry Pi Desktop labwc session runs XDG autostart entries. Install the
Microplaite entry for the current user with:

```bash
python scripts/install_autostart.py
systemctl --user daemon-reload
```

This installs the systemd user unit
`~/.config/systemd/user/microplaite-control.service` and
`~/.config/autostart/microplaite-control.desktop`. At the next graphical login
the desktop entry passes the Wayland display to the user manager and starts the
unit, which runs the production launcher with `--fullscreen`. The labwc session
never activates `graphical-session.target`, so the unit is not enabled there.

systemd restarts the GUI 10 s after a crash or a kill (`Restart=on-failure`). A
normal close, `systemctl --user stop microplaite-control` and a second instance
refused by the lock (exit code 2) are not restarted. The GUI keeps
`~/MicroplaiteData/logs/microplaite-running.json` while it runs and removes it on
a clean shutdown. Finding it at startup means the last run did not close
cleanly. A Pi reboot always leaves it, because the display closes before systemd
stops the GUI; the boot id stored in the file tells a Pi reboot or power loss
(`Raspberry Pi restarted`) from a GUI crash (`Application restarted after an
unexpected stop`). The status line shows that timestamped alarm until
`CLEAR ERROR` or a heater restart, and CSV logging resumes if it was active. The heater, the pump
and recipes are never restarted.

Autostart diagnostics are appended to
`~/MicroplaiteData/logs/autostart.log`. If the ESP32 is unavailable during
startup or the link is LOST, the application remains open and reopens the V2
session on its own after 5 s, 10 s, 30 s, then every 60 s (PING, STATUS, SYNC
only). The `RECONNECT` button does the same without that delay, but never less
than 4 s after the loss: the ESP32 stops its outputs 3 s after the last
heartbeat, and an earlier SYNC would keep them running. Neither restarts the
heater, the pump, the NeoPixel or a recipe. A `STOP` pressed during a reconnect,
or left without a reply, is sent again as soon as the ESP32 answers.

If a fault is latched in the ESP32, it refuses the session. The alarm bar then
shows `ESP32 fault` with its cause instead of a lost link, and the operator
presses `CLEAR ERROR` to clear it and reconnect. It is never cleared automatically.

The setpoint range is 20 to 60 °C, as in the ESP32 firmware. A saved setpoint
below 20 °C is raised to 20 °C, and a recipe that sets one is refused.

After a link loss, an active CSV log restarts in a new file, and a timestamped
link-loss alarm stays on the status line until the operator presses `CLEAR ERROR`
or restarts the heater.

The application uses a per-user lock. A second manual or automatic launch is
refused without disturbing the running instance. Closing the UI does not
restart it. To disable graphical autostart without removing logs or other
application data, rename the entry:

```bash
mv ~/.config/autostart/microplaite-control.desktop \
  ~/.config/autostart/microplaite-control.desktop.disabled
```

Restart or stop the running GUI with
`systemctl --user restart microplaite-control` or
`systemctl --user stop microplaite-control`.

Run `python scripts/install_autostart.py` again to re-enable it.

## Camera on a phone or PC

`http://<raspberry-address>:8080` shows the live video, or the last photo when
the live view is not running. The page is read-only and has no password: anyone
on the same network can see the image. Never expose this port to the Internet.

## UART

- Windows port: `COM10`
- Raspberry Pi USB port: auto-detected from `/dev/serial/by-id/*`, `/dev/ttyACM*`, or `/dev/ttyUSB*`
- Raspberry Pi fallback port: `/dev/serial0`
- Baudrate: `115200`
- Line ending: `\n`

Commands used by the GUI:

- `STATUS`
- `READ_TEMP`
- `CLEAR_ERROR`
- `SET_TARGET 37.50`
- `SET_PID 8 0.03 20`
- `SET_PID_LIMIT 15`
- `PID_ON`
- `PID_OFF`
- `STOP`
- `NEOPIXEL_ON`
- `NEOPIXEL_OFF`
- `NEOPIXEL_BRIGHTNESS <percent>`
- `LOG_ON 200`
- `LOG_OFF`

Pump and NeoPixel support depends on the connected firmware command set.

Reference ESP32 UART documents are copied in `docs/esp32_uart/`.

For a handoff summary of the current UI state and validation status, see
`docs/project_status.md`.

The ESP32 firmware remains the primary safety controller. Do not modify `firmware/Microplaite_ESP32` unless that is explicitly requested.
