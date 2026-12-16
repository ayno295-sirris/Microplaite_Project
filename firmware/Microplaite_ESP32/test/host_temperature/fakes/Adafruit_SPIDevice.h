// Simulated MAX31856 registers behind the Adafruit_SPIDevice calls used on the bench.
#pragma once

#include <Arduino.h>
#include <cstddef>

enum BusIOBitOrder { SPI_BITORDER_MSBFIRST };
constexpr uint8_t SPI_MODE1 = 1;

struct FakeChip {
    uint8_t registers[16];
    bool misoStuckLow;

    // Power-on values: MAX31856 datasheet 19-7534 Rev 0, Table 6.
    void powerOn()
    {
        const uint8_t defaults[16] = {0x00, 0x03, 0xFF, 0x7F, 0xC0, 0x7F, 0xFF, 0x80};
        for (int i = 0; i < 16; ++i) registers[i] = defaults[i];
    }

    // The chip only updates its result registers while automatic conversion (CR0 bit 7) is on.
    void convert(float temperatureC)
    {
        if (!(registers[0x00] & 0x80)) return;
        const int32_t raw = static_cast<int32_t>(temperatureC * 128.0f) * 32;
        registers[0x0C] = raw >> 16;
        registers[0x0D] = raw >> 8;
        registers[0x0E] = raw;
    }
};
extern FakeChip chip;

class Adafruit_SPIDevice {
public:
    Adafruit_SPIDevice(int8_t, int8_t, int8_t, int8_t, uint32_t, BusIOBitOrder, uint8_t) {}

    bool begin() { return true; }
    bool write(const uint8_t* data, size_t)
    {
        chip.registers[data[0] & 0x0F] = data[1];
        return true;
    }
    bool write_then_read(const uint8_t* address, size_t, uint8_t* data, size_t length)
    {
        for (size_t i = 0; i < length; ++i) {
            data[i] = chip.misoStuckLow ? 0 : chip.registers[(address[0] + i) & 0x0F];
        }
        return true;
    }
};
