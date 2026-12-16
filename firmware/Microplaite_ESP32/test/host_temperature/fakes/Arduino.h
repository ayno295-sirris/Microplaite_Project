// Just enough Arduino for the host test in ../test_main.cpp.
#pragma once

#include <cmath>
#include <cstdint>

using std::isnan;

constexpr uint8_t HIGH = 1;
constexpr uint8_t LOW = 0;
constexpr uint8_t OUTPUT = 1;

extern uint32_t fakeMillis;
extern uint8_t fakeHeaterPin;

inline uint32_t millis() { return fakeMillis; }
inline void delay(uint32_t ms) { fakeMillis += ms; }
inline void pinMode(uint8_t, uint8_t) {}
inline void digitalWrite(uint8_t, uint8_t level) { fakeHeaterPin = level; }

template <typename T>
T constrain(T value, T low, T high) { return value < low ? low : (value > high ? high : value); }

struct FakeSerial {
    void println(const char*) {}
};
inline FakeSerial Serial;
