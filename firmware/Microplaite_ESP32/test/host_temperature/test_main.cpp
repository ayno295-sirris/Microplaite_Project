// Host test, compiled and run by test_boot_contract.py: no ESP32 needed. It drives the real
// temperature, safety and heater services in App::update() order against a simulated MAX31856.
#include <Arduino.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "services/HeaterService.h"
#include "services/SafetyService.h"
#include "services/TemperatureService.h"

uint32_t fakeMillis = 0;
uint8_t fakeHeaterPin = LOW;
FakeChip chip;

#define CHECK(condition) \
    do { \
        if (!(condition)) { \
            std::printf("%s:%d: %s failed\n", __func__, __LINE__, #condition); \
            std::exit(1); \
        } \
    } while (0)

namespace {
struct Bench {
    AppState state;
    TemperatureService temperature;
    SafetyService safety;
    HeaterService heater{14};

    Bench()
    {
        fakeMillis = 0;
        chip.powerOn();
        chip.misoStuckLow = false;
        heater.begin();
        temperature.begin();
        safety.begin();
        heater.setTargetC(41.1f);
        heater.enablePid();
        run(40.0f, 5000);
        CHECK(state.temperatureValid);
        CHECK(std::fabs(state.temperatureC - 40.0f) < 0.01f);
        CHECK(!state.errorLatched);
        CHECK(state.heaterOutputPercent > 0.0f);
    }

    void run(float plateC, uint32_t durationMs)
    {
        for (const uint32_t start = fakeMillis; fakeMillis - start < durationMs; fakeMillis += 10) {
            chip.convert(plateC);
            temperature.update();
            updateState();
            safety.update(state);
            heater.update(state.temperatureC, state.temperatureValid, state.safetyLevel);
            updateState();
        }
    }

    void updateState()
    {
        state.temperatureValid = temperature.ready();
        state.temperatureC = temperature.temperatureC();
        state.temperatureFault = temperature.fault();
        state.heaterEnabled = heater.enabled() || heater.pidEnabled();
        state.heaterOutputPercent = heater.outputPercent();
    }

    void checkStoppedOnSensorFault()
    {
        CHECK(!state.temperatureValid);
        CHECK(isnan(state.temperatureC));
        CHECK(state.errorLatched);
        CHECK(std::strcmp(state.lastError, "SENSOR_INVALID") == 0);
        CHECK(!state.heaterEnabled);
        CHECK(fakeHeaterPin == LOW);
    }
};

void test_chip_reset_stops_the_heater_and_stays_stopped()
{
    Bench bench;
    chip.powerOn();
    bench.run(40.0f, 250); // One read period (200 ms) is enough.
    bench.checkStoppedOnSensorFault();
    bench.run(40.0f, 60000);
    bench.checkStoppedOnSensorFault();
    CHECK(chip.registers[0x00] == 0x00); // Not reconfigured behind the user's back.
}

void test_miso_stuck_low_stops_the_heater()
{
    Bench bench;
    chip.misoStuckLow = true;
    bench.run(40.0f, 250);
    bench.checkStoppedOnSensorFault();
}

void test_conversion_stopped_on_a_non_zero_value_stops_the_heater()
{
    Bench bench;
    chip.registers[0x00] &= 0x7F; // Automatic conversion off: the last 40 C result stays.
    bench.run(45.0f, 250);
    bench.checkStoppedOnSensorFault();
}

void test_a_real_zero_degree_reading_stays_valid()
{
    Bench bench;
    bench.run(0.0f, 250);
    CHECK(bench.state.temperatureValid);
    CHECK(bench.state.temperatureC == 0.0f);
}
}

int main()
{
    test_chip_reset_stops_the_heater_and_stays_stopped();
    test_miso_stuck_low_stops_the_heater();
    test_conversion_stopped_on_a_non_zero_value_stops_the_heater();
    test_a_real_zero_degree_reading_stays_valid();
    std::puts("OK");
    return 0;
}
