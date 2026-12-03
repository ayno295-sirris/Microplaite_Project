# Microplaite Raspberry HMI Redesign

Date: 2026-07-17  
Status: Approved visual design; awaiting written-spec review  
Scope: `rpi5/raspberrypi5/` only

## 1. Purpose

Redesign the Raspberry Pi 5 PySide6 interface as a coherent, touch-first laboratory instrument. The result must look modern and deliberate without resembling a consumer application. It must preserve the current operator functions, UART behavior, camera and timelapse capabilities, and ESP32 safety ownership.

The final interface language is English. The production target is exclusively the Raspberry Pi touchscreen at 1280 × 720. Windows remains a development and test platform.

## 2. Goals

- Give every page a shared visual and interaction model.
- Keep global system state, ESP32 connectivity, navigation, and STOP visible in fixed locations.
- Make the most important process values readable at a glance and under touch operation.
- Separate routine operator information from raw diagnostics.
- Reduce `MainWindow` responsibilities by extracting pages, shared components, theming, navigation, and camera work.
- Preserve existing behavior while making UI units independently testable.
- Prevent the GUI thread from blocking on UART, camera, timelapse, storage, or active wait loops.

## 3. Non-goals

- No ESP32 firmware change.
- No UART protocol or command change.
- No migration to QML, Qt Quick, a web UI, or another GUI framework.
- No database, web server, Flask, Streamlit, or Teleplot.
- No new pump or NeoPixel behavior beyond the capabilities already exposed by the current code and firmware.
- No calibration workflow or other new business feature.
- No responsive multi-resolution product UI; 1280 × 720 is the fixed production canvas.

## 4. Approved Design Direction

The approved direction is **Clinical Instrument**:

- Persistent compact dark navigation rail.
- Calm light workspace and cards.
- Strong information hierarchy with limited accent colors.
- Explicit operating states using color, text, and icon together.
- Technical data hidden from routine views and grouped under Diagnostics.
- Modern controls with restrained radii and no decorative effects that compete with process state.

The approved shell uses a compact rail and a large STOP button in the top-right header. The interface does not use page-level BACK buttons.

## 5. Design System

### 5.1 Color tokens

| Token | Value | Usage |
|---|---:|---|
| `background` | `#E9EFF6` | Application workspace |
| `surface` | `#F8FAFC` | Cards and header |
| `surface_subtle` | `#EEF3F8` | Fields and secondary metrics |
| `navigation` | `#0B1728` | Persistent navigation rail |
| `text_primary` | `#0B1728` | Titles and important values |
| `text_secondary` | `#64748B` | Captions and supporting information |
| `border` | `#D5E0EB` | Card and field outlines |
| `primary` | `#2563EB` | Selected route and primary action |
| `primary_soft` | `#DBEAFE` | Idle state and selected backgrounds |
| `success` | `#10B981` | Valid, ready, connected, and running |
| `success_text` | `#047857` | Success text on light backgrounds |
| `warning_soft` | `#FEF3C7` | Disconnection and operator warning banners |
| `warning_text` | `#92400E` | Warning text |
| `danger` | `#DC2626` | Global STOP and active faults only |
| `danger_soft` | `#FEE2E2` | Fault banner background |
| `disabled` | `#CBD5E1` | Unavailable controls |

Red is reserved for the global STOP control, active faults, and genuinely critical alerts. Subsystem stop actions such as `STOP PUMP`, `STOP LIVE`, and `STOP SESSION` use a neutral dark style.

### 5.2 Spacing and geometry

- Spacing scale: 4, 8, 12, 16, and 24 px.
- Card radius: 16 px.
- Control radius: 10–12 px.
- Compact element radius: 6–8 px.
- Minimum touch target: 48 × 48 px.
- Primary touch targets should be 56 px high where the layout permits.
- The compact navigation rail is approximately 86 px wide and contains an icon plus a short English label.
- The global header is persistent and approximately 66 px high within the content region.
- Arbitrary page-local dimensions are avoided; repeated dimensions come from tokens or shared components.

### 5.3 Typography

- Preferred family: Inter, installed on the Raspberry Pi and verified with `fc-match Inter`.
- Fallbacks: Segoe UI, Arial, sans-serif.
- Large process value: approximately 46–52 px, heavy weight.
- Page title: approximately 22–28 px, heavy weight.
- Section title: 16–18 px, bold.
- Control label: 12–14 px, bold.
- Caption: 11–13 px, regular or semibold.
- Raw diagnostics use a monospaced font.

Typography must remain readable at the native 1280 × 720 resolution without relying on display scaling.

### 5.4 Icons

`QtAwesome` is the icon source. Icons always accompany text for navigation and critical state; they do not replace essential operator wording. The icon vocabulary must remain consistent across navigation, status, camera, pump, timelapse, and diagnostics.

## 6. Global Application Shell

The shell is present on every route and owns:

- Compact navigation rail.
- Current page title and one-line description.
- ESP32 connection indicator.
- Global mode pill: `IDLE`, `RUNNING`, `FAULT`, or `DISCONNECTED`.
- Global STOP button.
- Route switching through a typed `Route` enum and a `QStackedWidget`.

Approved routes, in order:

1. Overview
2. Thermal
3. Pump
4. Timelapse
5. Camera
6. Diagnostics

The rail replaces all existing BACK buttons. Route selection never recreates hardware services or loses current state.

The visual label `FAULT` maps to the existing internal `ERROR` system status. This is a presentation mapping only; it does not change parser values, UART messages, or ESP32 behavior. The shell derives its display from `AppState` plus read-only local service status. `AppState` remains the process source of truth, while camera and timelapse services retain ownership of their local runtime state.

## 7. Page Designs

### 7.1 Overview

Overview is the routine operator dashboard.

- Left: thermal control card with current temperature, stability, setpoint, heater output, `START CONTROL`, and a compact five-minute trend.
- Center: large camera preview using the last capture or current preview state, timestamp, and an `Open camera` affordance.
- Right: compact Pump, Timelapse, and System Health cards.
- No raw UART logs, GPIO values, raw error text, or serial port path.
- `CLEAR ERROR` appears only in an active fault banner.

Priority order is temperature, camera, pump/timelapse summary, and health.

### 7.2 Thermal

The current Temperature Dashboard and Thermal Control pages are merged into one Thermal route.

- Top row: current temperature, setpoint with large minus/plus controls, and PID start/heater output.
- Main area: five-minute temperature chart with temperature and setpoint legend.
- Side panel: mode, PID limit, Kp, Ki, Kd, and heater output.
- Advanced controller values remain read-only and progressively disclosed.
- Bottom health row: thermocouple, sensor validity, fault state, and GPIO14 safety output.

The merge removes duplicate navigation and keeps monitoring and control in the same operator context.

### 7.3 Pump

- Main control area shows actual speed separately from target speed.
- Target RPM is adjustable through a touch slider, minus/plus controls, and a numeric display.
- Actions: `START PUMP`, neutral `STOP PUMP`, and neutral `PRIME`.
- Status panel shows target, direction, readback, tubing/calibration availability, and supported/unsupported state.
- No new calibration or flow-rate feature is introduced.

### 7.4 Timelapse

Timelapse uses two explicit modes:

- `SESSION SETUP`: interval, duration or infinite mode, storage, light intensity, light duration, free space, estimated frame count, session start/stop, and saved-file status.
- `CAMERA TEST`: live preview, live start/stop, test capture, NeoPixel test controls, optional recording, storage selection, and recording status.

The camera preview remains visible beside the active controls. Readiness information is shown before `START TIMELAPSE`. Session stop is neutral; the global STOP remains the only red stop control.

### 7.5 Camera

- Camera content uses the full available page area below the persistent shell.
- One stable toolbar contains start/stop live, record-video toggle, storage selection, zoom out, zoom level, and zoom in.
- Live/last-capture state and recording state remain visible.
- Pan and zoom remain available without moving the global shell.
- Camera failure produces a local camera message without hiding global connection or STOP state.

### 7.6 Diagnostics

Diagnostics groups information removed from operator pages:

- System health: thermocouple, sensor, fault, GPIO14, storage, and camera.
- UART connection: selected port, baud rate, connectivity, and last-message age.
- Maintenance actions: refresh status and clear error.
- Raw UART log in a bounded monospaced view.
- Camera backend and local service status when useful for troubleshooting.
- Application, PySide6, and optional service versions where useful.

Diagnostics must not become a second control dashboard. Routine process start/stop actions stay on their owning pages.

## 8. Global States and Error Handling

The shell geometry remains stable across all states.

### 8.1 Idle

- Blue `IDLE` pill.
- Connection shown as valid.
- Start actions available if their underlying service is ready.

### 8.2 Running

- Green `RUNNING` pill.
- Active subsystem cards show live values or progress.
- Global STOP remains red and enabled.

### 8.3 Fault

- Red `FAULT` pill.
- A fault banner appears directly below the header.
- The banner explains the fault in operator language and states the safe consequence, for example `Thermocouple fault · Heating stopped safely`.
- `CLEAR ERROR` appears in the banner when applicable.
- Unsafe start actions are disabled.
- Raw protocol text and history remain in Diagnostics.

### 8.4 Disconnected

- Neutral `DISCONNECTED` pill and offline connection indicator.
- An amber banner states that ESP32 process controls are unavailable and links to Diagnostics.
- ESP32-dependent actions are disabled.
- STOP remains visible in its fixed location but is visibly disabled because the application cannot transmit the UART command.
- Local-only capabilities may remain available only when their service is genuinely independent and their state is unambiguous.
- Local `STOP LIVE` and `STOP SESSION` actions remain available for active local operations even when UART is disconnected. They do not imply that an ESP32 STOP command was transmitted.

The GUI STOP is a software command to the ESP32 and is not a substitute for hardware safety. ESP32 safety ownership remains unchanged.

## 9. Application Architecture

### 9.1 Presentation

- `AppShell`: navigation, global header, STOP, route host, and global banners.
- `pages/`: one focused class per approved route.
- `components/`: shared cards, buttons, status elements, numeric controls, fields, and chart wrappers.
- `theme/`: tokens, icon mapping, and application QSS.

Pages expose intent signals and a focused `render(...)` API. They do not perform UART, filesystem, camera, storage, or sleep operations directly.

During migration, `ui/main_window.py` may remain as a compatibility module that exports or wraps `AppShell` under the existing `MainWindow` name. Existing imports are changed only after their replacement tests pass.

### 9.2 Application layer

- `AppController` remains the boundary between process UI and `Esp32Client`.
- `AppState` remains the source of process truth.
- A camera service/coordinator is extracted from `MainWindow` and exposes Qt signals for frames, readiness, recording, and errors.
- Existing timelapse, storage, and preference services remain isolated and injectable.

### 9.3 Adapters and hardware

- `SerialEsp32Client` and `FakeEsp32Client` remain interchangeable through the existing interface.
- The existing parser remains the UART interpretation boundary.
- Picamera2 and Qt Multimedia stay behind the camera service.
- ESP32 firmware remains read-only.

### 9.4 Data flow

1. A touch action causes a page to emit a typed intent.
2. `AppController` or an injected local service performs the operation.
3. The controller or service updates state or emits a Qt result signal.
4. The shell and relevant page render from the new state.

UART messages flow through `Esp32Client` and the parser before updating `AppState`. Camera frames and recording events flow through Qt signals. Active `processEvents` wait loops are not part of the target architecture.

## 10. Target File Structure

```text
src/microplaite_ui/
├── core/
│   ├── controller.py
│   ├── state.py
│   └── navigation.py
├── esp32/
├── services/
│   ├── camera.py
│   ├── preferences.py
│   ├── storage.py
│   └── timelapse.py
└── ui/
    ├── app_shell.py
    ├── pages/
    │   ├── overview_page.py
    │   ├── thermal_page.py
    │   ├── pump_page.py
    │   ├── timelapse_page.py
    │   ├── camera_page.py
    │   └── diagnostics_page.py
    ├── components/
    │   ├── buttons.py
    │   ├── cards.py
    │   ├── charts.py
    │   ├── fields.py
    │   └── status.py
    └── theme/
        ├── app.qss
        ├── icons.py
        └── tokens.py
```

This is a target boundary map, not a requirement to create a file for every trivial helper. Small related components may share a focused module.

## 11. Dependencies

New production dependency:

- `qtawesome>=1.4,<2`

Development dependencies:

- `pytest-qt>=4.5,<5`
- `pytest-cov`
- `mypy`
- `pre-commit`
- `types-pyserial`
- `Pillow` only if automated screenshot comparison needs tolerant image analysis

Existing production dependencies remain PySide6, pyqtgraph, and pyserial. No Fluent Widgets or global theme framework is required. Transitive dependencies brought by QtAwesome are accepted and must be captured by the validated environment.

The Raspberry Pi should provide the Inter font. Python dependencies must be recorded in `pyproject.toml`, installed in a project virtual environment, and constrained to versions validated on the Raspberry Pi and Windows development environment.

## 12. Testing Strategy

### 12.1 Unit and service tests

- Preserve existing controller, parser, preferences, storage, camera, and timelapse behavior tests.
- Test route definitions and state-derived presentation values.
- Test camera and timelapse services with fakes rather than hardware.

### 12.2 pytest-qt interaction tests

- Every rail destination opens the correct page.
- STOP is visible from every route.
- STOP emits the correct controller intent when connected.
- STOP is visibly unavailable when disconnected.
- Setpoint and RPM minus/plus controls update the intended value.
- Conditional fault and disconnection banners appear with the correct actions.
- Start/stop actions respect supported, connected, running, and fault states.
- Camera and timelapse signals update their pages without blocking the event loop.

### 12.3 Visual checks

- Capture reference screenshots at exactly 1280 × 720 for Idle, Running, Fault, and Disconnected.
- Pin the test font and Qt environment for automated comparisons.
- Use tolerant comparisons for anti-aliasing differences; do not depend on exact cross-platform pixel identity.
- Confirm that no text, control, chart, or banner is clipped.

### 12.4 Raspberry Pi smoke test

- Native touchscreen hit targets and navigation.
- ESP32 discovery and UART reconnect behavior.
- Global STOP from every route.
- Picamera2 live preview and Qt Multimedia fallback.
- Image capture, zoom/pan, optional recording, and clean camera shutdown.
- Timelapse start/stop, NeoPixel sequence, metadata, and internal/external storage.
- Application close without orphaned threads, camera resources, or active recording.

## 13. Acceptance Criteria

- The production window is exactly 1280 × 720 and renders without clipping.
- All six approved routes are reachable through the persistent rail.
- There are no page-level BACK buttons.
- Connection state, mode, and global STOP remain in fixed positions on every route.
- STOP is red when available and visible but disabled when UART transmission is unavailable.
- Local camera and timelapse stop controls remain available for active local operations during an ESP32 disconnection.
- Red is not used for normal subsystem stop buttons.
- Temperature Dashboard and Thermal Control are one Thermal route.
- Raw logs and serial details appear only in Diagnostics.
- All touch targets are at least 48 × 48 px.
- Existing UART commands and firmware behavior are unchanged.
- Automated tests do not require an ESP32, camera, or external disk.
- GUI operations do not block the Qt event loop.
- Existing operator capabilities and uncommitted camera, video, storage, preferences, and timelapse work are preserved during the refactor. Approved navigation, presentation, and disconnected-control mappings may replace their current widget placement.

## 14. Implementation Boundaries

Implementation must proceed incrementally:

1. Establish baseline behavior and screenshots.
2. Add dependencies, theme tokens, icons, and shared components.
3. Introduce the shell and typed navigation while preserving existing pages.
4. Implement Overview and merged Thermal.
5. Migrate Pump, Timelapse, Camera, and Diagnostics.
6. Extract camera work from `MainWindow` without changing behavior.
7. Remove obsolete page builders only after replacement tests pass.
8. Validate headlessly, on Windows development, and on the Raspberry Pi touchscreen.

The worktree already contains uncommitted Raspberry UI changes. They belong to the user and must not be overwritten, discarded, or reformatted broadly. Firmware paths remain untouched.
