// The Adafruit library calls used by TemperatureService, with the same register writes as 1.2.8.
#pragma once

#include <Adafruit_SPIDevice.h>

#define MAX31856_CR0_REG 0x00
#define MAX31856_CR0_AUTOCONVERT 0x80
#define MAX31856_CR0_OCFAULT0 0x10

enum max31856_thermocoupletype_t { MAX31856_TCTYPE_K = 3 };
enum max31856_conversion_mode_t { MAX31856_CONTINUOUS };

class Adafruit_MAX31856 {
public:
    Adafruit_MAX31856(int8_t cs, int8_t mosi, int8_t miso, int8_t sck)
        : _spi(cs, sck, miso, mosi, 1000000, SPI_BITORDER_MSBFIRST, SPI_MODE1) {}

    bool begin()
    {
        write(0x02, 0x00);
        write(MAX31856_CR0_REG, MAX31856_CR0_OCFAULT0);
        return true;
    }
    void setThermocoupleType(max31856_thermocoupletype_t type) { write(0x01, type); }
    void setConversionMode(max31856_conversion_mode_t)
    {
        write(MAX31856_CR0_REG, read(MAX31856_CR0_REG) | MAX31856_CR0_AUTOCONVERT);
    }
    uint8_t readFault() { return read(0x0F); }
    float readThermocoupleTemperature()
    {
        const int32_t raw = (read(0x0C) << 16) | (read(0x0D) << 8) | read(0x0E);
        return (raw >> 5) * 0.0078125f;
    }

private:
    Adafruit_SPIDevice _spi;

    uint8_t read(uint8_t address)
    {
        uint8_t value = 0;
        _spi.write_then_read(&address, 1, &value, 1);
        return value;
    }
    void write(uint8_t address, uint8_t value)
    {
        const uint8_t data[2] = {static_cast<uint8_t>(address | 0x80), value};
        _spi.write(data, 2);
    }
};
