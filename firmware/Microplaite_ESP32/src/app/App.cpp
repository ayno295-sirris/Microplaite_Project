#include "app/App.h"

#include <Arduino.h>
#include <esp_task_wdt.h>

#include "configSafety.h"
#include "configSerial.h"
#include "pins.h"

App::App()
    : _neopixel(NEOPIXEL_COUNT, PIN_NEOPIXEL_DATA, NEO_GRBW + NEO_KHZ800),
      _neopixelService(_state, _neopixel),
      _heater(PIN_HEATER_PWM),
      _supervision(_state, _heater, _pump, _neopixelService),
      _dispatcher(_state, _heater, _temperature, _pump, _neopixelService, _supervision),
      _serialCommands(_dispatcher)
{
}

void App::begin()
{
    _heater.begin(); // GPIO OFF, all heating modes and manual timer reset first.
    _neopixelService.begin();
    _pump.begin();
    _pump.stop(_state); // Bounded existing WJ/RJ sequence; readback qualifies STOP.
    // Without a TX buffer, print() blocks until the 128-byte UART FIFO drains: a STATUS
    // reply held loop() ~60 ms at 115200 baud and stretched the heater pulses.
    Serial.setTxBufferSize(SERIAL_TX_BUFFER_BYTES);
    Serial.begin(SERIAL_BAUD);
    if (THERMAL_TEST_MODE) {
        Serial.print("WARNING THERMAL_TEST_MODE MAX_TARGET ");
        Serial.print(SAFETY_MAX_TARGET_TEMP_C, 2);
        Serial.print("C WARNING_TEMP ");
        Serial.print(SAFETY_WARNING_TEMP_C, 2);
        Serial.print("C EMERGENCY_CUTOFF ");
        Serial.print(SAFETY_ERROR_TEMP_C, 2);
        Serial.println("C");
    }
    _temperature.begin();
    _safety.begin();
    _serialCommands.begin(Serial);
    updateState();
    _supervision.begin(_state.temperatureAvailable);
    startLoopWatchdog();
}

void App::startLoopWatchdog()
{
    // Armed last, so the bounded boot sequence above never counts against it.
    // The Arduino loop task resets the watchdog after every loop() pass.
    esp_task_wdt_init(LOOP_WATCHDOG_TIMEOUT_S, true);
    enableLoopWDT();
    if (esp_task_wdt_status(nullptr) != ESP_OK) {
        Serial.println("ERROR LOOP_WATCHDOG_NOT_ARMED");
    }
}

void App::update()
{
    _temperature.update();
    updateState();
    _safety.update(_state);
    _heater.update(_state.temperatureC, _state.temperatureValid, _state.safetyLevel);
    updateState();
    _supervision.update(millis());
    _neopixelService.update(millis());
    _serialCommands.update();
    updateState();
    _supervision.update(millis());
    writeLogIfDue();
}

void App::updateState()
{
    _state.temperatureAvailable = _temperature.available();
    _state.temperatureValid = _temperature.ready();
    _state.temperatureC = _temperature.temperatureC();
    _state.temperatureFault = _temperature.fault();
    _state.heaterEnabled = _heater.enabled() || _heater.pidEnabled();
    _state.heaterTargetC = _heater.targetC();
    _state.heaterOutputPercent = _heater.outputPercent();
    _state.uptimeMs = millis();
}

void App::writeLogIfDue()
{
    if (!_state.logActive) {
        return;
    }

    const uint32_t now = millis();
    const uint32_t temperatureReadMs = _temperature.lastReadMs();
    if (temperatureReadMs == 0 || temperatureReadMs == _lastLoggedTemperatureReadMs) {
        return;
    }

    if (now - _lastLogMs < _state.logPeriodMs) {
        return;
    }
    _lastLogMs = now;
    _lastLoggedTemperatureReadMs = temperatureReadMs;

    Serial.print("LOG,");
    Serial.print(now);
    Serial.print(",");
    if (_state.temperatureValid) {
        Serial.print(_state.temperatureC, 2);
    } else {
        Serial.print("nan");
    }
    Serial.print(",");
    Serial.print(_state.heaterTargetC, 2);
    Serial.print(",");
    Serial.print(_state.heaterOutputPercent, 1);
    Serial.print(",");
    Serial.print(_heater.outputActive() ? "ON" : "OFF");
    Serial.print(",");
    Serial.print(modeText());
    Serial.print(",");
    Serial.print(_state.temperatureValid ? 1 : 0);
    Serial.print(",");
    Serial.println(_state.temperatureFault);
}

const char* App::modeText() const
{
    if (_state.safetyLevel == SafetyLevel::ERROR) {
        return "ERROR";
    }

    if (_heater.manualTestActive()) {
        return "MANUAL";
    }

    if (_heater.pidEnabled()) {
        return "PID";
    }

    if (_heater.enabled()) {
        return "ONOFF";
    }

    return "IDLE";
}
