"""Source wiring checks, plus a host test of the MAX31856 fault detection (needs g++).

No firmware build, serial port or hardware access. Run with Python; the existing test_supervision Unity suite covers runtime state
transitions separately. These checks do not establish physical actuator states.
"""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


def body(text, signature):
    start = text.index("{", text.index(signature))
    depth = 1
    for end in range(start + 1, len(text)):
        depth += (text[end] == "{") - (text[end] == "}")
        if depth == 0:
            return text[start + 1:end]
    raise AssertionError("Unclosed function: " + signature)


class BootContract(unittest.TestCase):
    def setUp(self):
        self.app = source("src/app/App.cpp")
        self.boot = body(self.app, "void App::begin()")
        self.state = source("src/app/AppState.h")
        self.supervision = source("src/services/SupervisionService.cpp")

    def test_heater_off_before_any_other_initialization(self):
        self.assertTrue(self.boot.lstrip().startswith("_heater.begin();"))
        heater = body(source("src/services/HeaterService.cpp"), "void HeaterService::begin()")
        for reset in ("outputOff();", "_mode = Mode::Idle;", "_manualTestEndMs = 0;"):
            self.assertIn(reset, heater)

    def test_pump_stop_once_after_uart_init_before_command_service(self):
        self.assertEqual(1, self.boot.count("_pump.stop(_state);"))
        stop = self.boot.index("_pump.stop(_state);")
        self.assertLess(self.boot.index("_heater.begin();"), stop)
        self.assertLess(self.boot.index("_pump.begin();"), stop)
        self.assertLess(stop, self.boot.index("_serialCommands.begin(Serial);"))
        self.assertLess(stop, self.boot.index("_supervision.begin("))
        self.assertNotRegex(self.boot, r"\b(?:while|for)\s*\(")

    def test_loop_watchdog_armed_last_and_before_heartbeat_timeout(self):
        self.assertTrue(self.boot.rstrip().endswith("startLoopWatchdog();"))
        arm = body(self.app, "void App::startLoopWatchdog()")
        self.assertIn("esp_task_wdt_init(LOOP_WATCHDOG_TIMEOUT_S, true);", arm)
        self.assertIn("enableLoopWDT();", arm)
        self.assertIn("esp_task_wdt_status(nullptr)", arm)
        timeout = int(re.search(r"LOOP_WATCHDOG_TIMEOUT_S = (\d+);", source("include/configSafety.h")).group(1))
        heartbeat = int(re.search(r"HEARTBEAT_TIMEOUT_MS = (\d+);", source("src/services/SupervisionService.h")).group(1))
        self.assertLessEqual(timeout * 1000, heartbeat)

    def test_neopixel_boot_clears_pixels_and_brightness(self):
        self.assertIn("bool neopixelEnabled = false;", self.state)
        self.assertIn("bool neopixelKeepOn = false;", self.state)
        self.assertIn("uint8_t neopixelBrightnessPercent = 0;", self.state)
        self.assertIn("_neopixelService.begin();", self.boot)
        pixels = source("src/services/NeoPixelService.cpp")
        begin = body(pixels, "void NeoPixelService::begin()")
        self.assertIn("_state.neopixelBrightnessPercent = 0;", begin)
        self.assertIn("stop();", begin)
        stop = body(pixels, "void NeoPixelService::stop()")
        self.assertIn("_state.neopixelEnabled = false;", stop)
        self.assertIn("_state.neopixelKeepOn = false;", stop)
        self.assertIn("apply();", stop)
        apply = body(pixels, "void NeoPixelService::apply()")
        self.assertLess(apply.index("_pixels.clear();"), apply.index("_pixels.show();"))

    def test_no_session_or_auto_activation_at_boot(self):
        begin = body(self.supervision, "void SupervisionService::begin(")
        self.assertIn("_state.commState = CommState::NO_SESSION;", begin)
        self.assertIn("refreshState();", begin)
        self.assertIn("bool pumpReadbackValid = false;", self.state)
        for text in (self.boot, begin):
            self.assertNotRegex(text, r"\.(?:start|prime|enable|enablePid|startManualTest|sync)\s*\(")
        refresh = body(self.supervision, "void SupervisionService::refreshState()")
        self.assertIn("sessionActive() ? SystemState::READY : SystemState::IDLE", refresh)

    def test_neopixel_v2_activation_requires_session_before_state_change(self):
        command = body(source("src/comm/CommandDispatcher.cpp"), 'if (strcmp(cmd, "NEOPIXEL_SET") == 0)')
        self.assertIn("if (!error && enabled) error = _supervision.activationError(millis());", command)
        self.assertLess(command.index("activationError("), command.index("if (error)"))
        self.assertIn("_neopixel.set(", command)
        self.assertLess(command.index("if (error)"), command.index("_neopixel.set("))

    def test_neopixel_timer_is_polled_before_commands(self):
        update = body(self.app, "void App::update()")
        self.assertIn("_neopixelService.update(millis());", update)
        self.assertLess(update.index("_neopixelService.update("), update.index("_serialCommands.update();"))
        self.assertNotIn("delay(", update)

    def test_neopixel_safety_stop_runs_before_pump_wait(self):
        stop = body(self.supervision, "bool SupervisionService::stop()")
        self.assertIn("_neopixel.stop();", stop)
        self.assertLess(stop.index("_heater.stop();"), stop.index("_neopixel.stop();"))
        self.assertLess(stop.index("_neopixel.stop();"), stop.index("_pump.stop(_state);"))
        update = body(self.supervision, "void SupervisionService::update(")
        self.assertIn("else _neopixel.stop();", update)

    def test_existing_heartbeat_timeout_and_heater_first_stop_wiring(self):
        header = source("src/services/SupervisionService.h")
        self.assertIn("HEARTBEAT_TIMEOUT_MS = 3000;", header)
        update = body(self.supervision, "void SupervisionService::update(")
        self.assertIn("sessionActive() && heartbeatAgeMs(now) > HEARTBEAT_TIMEOUT_MS", update)
        self.assertLess(update.index("CommState::LOST"), update.index("if (actuatorsActive()) stop();"))
        stop = body(self.supervision, "bool SupervisionService::stop()")
        self.assertLess(stop.index("_heater.stop();"), stop.index("_pump.stop(_state);"))
        heartbeat = body(self.supervision, "const char* SupervisionService::heartbeat(")
        self.assertLess(heartbeat.index('if (!sessionActive()) return "NO_SESSION";'),
                        heartbeat.index("_lastHeartbeatMs = now;"))

    def test_thermocouple_reads_do_not_block_the_heater_loop(self):
        begin = body(source("src/services/TemperatureService.cpp"), "void TemperatureService::begin()")
        mode = begin.index("_thermocouple.setConversionMode(MAX31856_CONTINUOUS);")
        self.assertLess(mode, begin.index("delay(MAX31856_FIRST_CONVERSION_MS);"))
        self.assertLess(begin.index("delay(MAX31856_FIRST_CONVERSION_MS);"), begin.index("_available = true;"))
        self.assertLess(self.boot.index("_temperature.begin();"), self.boot.index("startLoopWatchdog();"))
        self.assertLess(self.boot.index("Serial.setTxBufferSize(SERIAL_TX_BUFFER_BYTES);"),
                        self.boot.index("Serial.begin(SERIAL_BAUD);"))

    @unittest.skipUnless(shutil.which("g++"), "g++ not installed")
    def test_sensor_that_stopped_converting_stops_the_heater(self):
        host = ROOT / "test/host_temperature"
        services = [ROOT / "src/services" / (name + ".cpp")
                    for name in ("TemperatureService", "SafetyService", "HeaterService")]
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / "host_temperature"
            for command in (["g++", "-std=c++17", "-Wall", "-I", host / "fakes", "-I", ROOT / "include",
                             "-I", ROOT / "src", host / "test_main.cpp", *services, "-o", program], [program]):
                result = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_pid_keeps_its_integral_above_the_target(self):
        pid = body(source("src/services/HeaterService.cpp"), "void HeaterService::updatePid(float temperatureC)")
        self.assertNotIn("_pidIntegral = 0.0f;", pid)
        self.assertIn("constrain(proportional + _pidIntegral + derivative, HEATER_OUTPUT_MIN_PERCENT, _pidOutputLimitPercent)", pid)


if __name__ == "__main__":
    unittest.main()
